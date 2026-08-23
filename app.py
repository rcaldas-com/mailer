import os
import json
import smtplib
import socket
import redis
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
from jinja2 import Environment, FileSystemLoader, ChoiceLoader

# Configurações do SMTP
SMTP_HOST = os.environ.get("SMTP_HOST") or os.environ.get("MAIL_HOST") or os.environ.get("MAIL_SERVER")
SMTP_PORT = int(os.environ.get("SMTP_PORT") or os.environ.get("MAIL_PORT") or 587)
SMTP_USER = os.environ.get("SMTP_USER") or os.environ.get("MAIL_USERNAME") or os.environ.get("MAIL_USER")
SMTP_PASS = os.environ.get("SMTP_PASS") or os.environ.get("MAIL_PASSWORD") or os.environ.get("MAIL_PASS")
SMTP_USE_SSL = (os.environ.get("SMTP_SSL") or os.environ.get("MAIL_USE_SSL") or "false").lower() in ("1", "true", "yes")
SMTP_USE_TLS = (os.environ.get("SMTP_TLS") or os.environ.get("MAIL_USE_TLS") or "true").lower() in ("1", "true", "yes")
SMTP_FROM = os.environ.get("SMTP_FROM") or os.environ.get("MAIL_FROM") or SMTP_USER
SMTP_TIMEOUT = int(os.environ.get("SMTP_TIMEOUT", 30))
EMAIL_DEBUG = os.environ.get("EMAIL_DEBUG", "false").lower() in ("1", "true", "yes")

# Configuração do Redis
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis")
QUEUE_NAME = "email:send"
ERROR_QUEUE = "email:error"

# Fila de processamento POR WORKER. Era uma só, compartilhada, e isso
# impedia rodar mais de uma réplica: ao subir, cada worker chama
# recover_processing_queue() e devolve pra fila principal tudo que estiver
# lá — inclusive o que OUTRO worker está enviando naquele instante, que
# então seria enviado duas vezes. Com o nome por worker, cada um só recupera
# o que era dele.
WORKER_ID = os.environ.get("HOSTNAME") or socket.gethostname()
PROCESSING_QUEUE = f"email:processing:{WORKER_ID}"
# Nome antigo, drenado uma vez no start pra não abandonar mensagem que
# tenha ficado presa nele antes desta mudança.
LEGACY_PROCESSING_QUEUE = "email:processing"

TEMPLATE_ALIASES = {
    "verification": "verify-email",
}

# ─── Identidade por aplicação ────────────────────────────────────────────
# Nome, URL e conjunto de templates variam por app (rcaldas, car, ...) e
# vinham do ambiente DO WORKER — o que obrigava um container por app, cada
# um com sua fila, só pra trocar três strings.
#
# Agora vêm no payload, em `brand`. Quem publica a mensagem é o app, e o app
# sabe quem ele é: é a fonte mais confiável dessa informação e a que não
# exige processo separado. O ambiente continua valendo como fallback, pra
# mensagem antiga que já esteja na fila e pra qualquer produtor que ainda
# não mande `brand`.
ENV_BRAND = {
    "name": os.environ.get("TITLE", "Emailer"),
    "appUrl": (
        os.environ.get("AUTH_TRUST_HOST") or
        os.environ.get("NEXTAUTH_URL") or
        os.environ.get("APP_URL") or
        ""
    ).rstrip("/"),
    "templatePrefix": os.environ.get("TEMPLATE_PREFIX", ""),
}

# Um Environment do Jinja por prefixo de template, criado sob demanda e
# reaproveitado: o ChoiceLoader precisa ser montado com o prefixo, e montar
# um a cada email jogaria fora o cache de template compilado.
_envs = {}

def get_env(template_prefix):
    if template_prefix not in _envs:
        loaders = [FileSystemLoader("./templates")]
        if template_prefix:
            loaders.insert(0, FileSystemLoader(f"./templates/{template_prefix}"))
        jenv = Environment(loader=ChoiceLoader(loaders))
        jenv.globals['now'] = datetime.now
        _envs[template_prefix] = jenv
    return _envs[template_prefix]

def resolve_brand(payload):
    """Identidade do app desta mensagem, com fallback pro ambiente."""
    brand = payload.get("brand") or {}
    app_url = (brand.get("appUrl") or ENV_BRAND["appUrl"] or "").rstrip("/")
    return {
        "name": brand.get("name") or ENV_BRAND["name"],
        # Logo via URL pública do Next.js (public/logo.png) — funciona em
        # todos os clientes, inclusive Gmail.
        "logo_url": f"{app_url}/logo.png" if app_url else None,
        "template_prefix": brand.get("templatePrefix") or ENV_BRAND["templatePrefix"],
    }

def mask(value):
    if not value:
        return "(vazio)"
    if len(value) <= 4:
        return "****"
    return f"{value[:2]}***{value[-2:]}"

def log_config():
    mode = "SMTP" if SMTP_HOST else "DRY-RUN"
    print(f"Email worker {WORKER_ID} iniciado em modo {mode}")
    print(f"Marca padrão (fallback): {ENV_BRAND['name']} · {ENV_BRAND['appUrl'] or '(sem appUrl -- emails sem logo)'}")
    print(f"SMTP host: {SMTP_HOST or '(nao configurado)'}")
    print(f"SMTP port: {SMTP_PORT}")
    print(f"SMTP TLS: {SMTP_USE_TLS} | SSL: {SMTP_USE_SSL}")
    print(f"SMTP user: {mask(SMTP_USER)}")
    print(f"SMTP from: {SMTP_FROM or '(nao configurado)'}")
    if not SMTP_HOST:
        print("⚠️  SMTP_HOST/MAIL_HOST/MAIL_SERVER nao configurado: emails serao apenas impressos no log.")
    if SMTP_HOST and (not SMTP_USER or not SMTP_PASS):
        print("⚠️  SMTP configurado sem usuario/senha. Login sera ignorado.")

# Conexão SMTP reaproveitada entre mensagens. Antes cada email abria e
# fechava a sua: TCP + EHLO + STARTTLS + LOGIN por mensagem, e esse handshake
# — não o envio — era o custo dominante. Reaproveitar é o que separa "algumas
# mensagens por segundo" de "uma por segundo".
_smtp = None

def _smtp_drop():
    global _smtp
    if _smtp is not None:
        try:
            _smtp.quit()
        except Exception:
            try:
                _smtp.close()
            except Exception:
                pass
        _smtp = None

def _smtp_session():
    """Conexão viva, reconectando se o servidor tiver derrubado a anterior."""
    global _smtp
    if _smtp is not None:
        try:
            # NOOP é o jeito barato de descobrir que o outro lado fechou:
            # sem isso, o primeiro sinal seria uma mensagem perdida.
            if _smtp.noop()[0] == 250:
                return _smtp
        except Exception:
            pass
        _smtp_drop()

    smtp_class = smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
    server = smtp_class(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT)
    if EMAIL_DEBUG:
        server.set_debuglevel(1)
    server.ehlo()
    if SMTP_USE_TLS and not SMTP_USE_SSL:
        server.starttls()
        server.ehlo()
    if SMTP_USER and SMTP_PASS:
        server.login(SMTP_USER, SMTP_PASS)
    _smtp = server
    return _smtp

def send_email(to, subject, html, sender_name):
    """Envia email via SMTP ou imprime no console quando SMTP nao estiver configurado."""
    from_addr = SMTP_FROM or "no-reply@localhost"
    domain = from_addr.split("@")[-1] if "@" in from_addr else "localhost"

    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((sender_name, from_addr))
    msg["To"] = to
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Date"] = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")

    if not SMTP_HOST:
        print(f"[DRY-RUN EMAIL] To: {to}\nSubject: {subject}\nFrom: {msg['From']}\n\n{html}")
        return "dry-run"

    # Duas tentativas: uma conexão ociosa pode ter sido fechada pelo servidor
    # entre o NOOP e o sendmail. A segunda sempre parte de conexão nova, então
    # a falha que sobrar é real e vira erro de verdade.
    last_error = None
    for attempt in (1, 2):
        try:
            server = _smtp_session()
            refused = server.sendmail(SMTP_FROM or SMTP_USER, [to], msg.as_string())
            if refused:
                # Destinatário recusado é erro da mensagem, não da conexão --
                # reconectar e repetir só produziria a mesma recusa.
                raise RuntimeError(f"SMTP recusou destinatarios: {refused}")
            return "smtp"
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as e:
            last_error = e
            _smtp_drop()
            if attempt == 2:
                raise
            print(f"🔌 Conexão SMTP caiu ({e}); reconectando e tentando de novo.")
    raise last_error

def retry_count_of(raw):
    """Quantas vezes esta mensagem já foi reenviada (viaja no próprio payload)."""
    try:
        return int(json.loads(raw).get("_retryCount", 0))
    except Exception:
        return 0

def process_email(r, email_data):
    """Processa um email individual com tratamento de erro"""
    try:
        payload = json.loads(email_data)
        to = payload["to"]
        subject = payload["subject"]
        template_name = TEMPLATE_ALIASES.get(payload["template"], payload["template"])
        variables = payload.get("variables", {})
        if "verificationUrl" in variables and "verifyUrl" not in variables:
            variables["verifyUrl"] = variables["verificationUrl"]
        if "verifyUrl" in variables and "verificationUrl" not in variables:
            variables["verificationUrl"] = variables["verifyUrl"]

        brand = resolve_brand(payload)

        # Renderiza o template com a identidade DESTA mensagem. logo_url vai
        # como variável de render e não como global do Environment: global é
        # do processo inteiro, e o processo agora atende vários apps.
        template = get_env(brand["template_prefix"]).get_template(f"{template_name}.html")
        html = template.render(logo_url=brand["logo_url"], **variables)

        # Envia o email
        delivery_mode = send_email(to, subject, html, brand["name"])
        if delivery_mode == "smtp":
            print(f"✅ SMTP aceitou email para {to} ({subject})")
        else:
            print(f"🧪 Email para {to} ({subject}) ficou em dry-run; nada foi enviado.")
        return True
        
    except Exception as e:
        print(f"❌ Erro ao processar email: {e}")
        # Move para fila de erro com timestamp
        raw = email_data.decode() if isinstance(email_data, bytes) else email_data
        error_payload = {
            "original_data": raw,
            "error": str(e),
            "timestamp": datetime.now().isoformat(),
            # Lido do próprio payload, não fixado em 0 -- é o que faz
            # max_retries significar alguma coisa entre uma falha e a próxima.
            "retry_count": retry_count_of(raw),
        }
        r.lpush(ERROR_QUEUE, json.dumps(error_payload))
        return False

def recover_processing_queue(r):
    """Recupera emails que ESTE worker estava processando quando reiniciou.

    Só a própria fila (email:processing:<worker>) mais a fila antiga sem
    sufixo, drenada uma vez pra não abandonar nada de antes da mudança. Não
    tocar na fila de outro worker é o que permite rodar réplicas sem enviar
    a mesma mensagem duas vezes.
    """
    recovered_count = 0
    for queue in (PROCESSING_QUEUE, LEGACY_PROCESSING_QUEUE):
        while True:
            email_data = r.rpop(queue)
            if not email_data:
                break
            r.lpush(QUEUE_NAME, email_data)
            recovered_count += 1

    if recovered_count > 0:
        print(f"🔄 Recuperados {recovered_count} emails da fila de processamento")

def show_queue_status(r):
    """Mostra o status das filas.

    'Processando' conta só a fila deste worker -- com réplicas, cada uma
    reporta a sua. A fila pendente e a de erro são compartilhadas.
    """
    pending = r.llen(QUEUE_NAME)
    processing = r.llen(PROCESSING_QUEUE)
    errors = r.llen(ERROR_QUEUE)

    print(f"📊 Status das filas (worker {WORKER_ID}):")
    print(f"   📥 Pendentes: {pending}")
    print(f"   ⚡ Processando (deste worker): {processing}")
    print(f"   ❌ Erros: {errors}")

    return {"pending": pending, "processing": processing, "errors": errors}

def retry_failed_emails(r, max_retries=3):
    """Reprocessa emails que falharam.

    Duas correções em relação à versão anterior, ambas só apareciam quando
    havia falha de verdade -- por isso passaram tanto tempo:

    1. O laço era `while True` até a fila esvaziar, mas o email já esgotado
       era devolvido À MESMA fila que estava sendo drenada. Ele voltava a ser
       lido, devolvido de novo, e o worker girava pra sempre no start, sem
       nunca começar a consumir. Agora o número de itens é fotografado antes
       e o laço percorre só isso.

    2. O contador de tentativas era incrementado num dicionário local e
       jogado fora -- só `original_data` voltava pra fila. Na falha seguinte
       a contagem recomeçava do zero e `max_retries` nunca era atingido. O
       contador agora viaja dentro do próprio payload (`_retryCount`), que é
       o que sobrevive ao ciclo.
    """
    retried_count = 0
    exhausted_count = 0

    for _ in range(r.llen(ERROR_QUEUE)):
        error_data = r.rpop(ERROR_QUEUE)
        if not error_data:
            break

        try:
            error_payload = json.loads(error_data)
            retry_count = error_payload.get("retry_count", 0)

            if retry_count < max_retries:
                original = json.loads(error_payload["original_data"])
                original["_retryCount"] = retry_count + 1
                r.lpush(QUEUE_NAME, json.dumps(original))
                retried_count += 1
                print(f"🔄 Reenviando email (tentativa {retry_count + 1}/{max_retries})")
            else:
                # Esgotado: fica na fila de erro pra inspeção manual, e não
                # volta a ser lido nesta passagem por causa do range() acima.
                r.lpush(ERROR_QUEUE, error_data)
                exhausted_count += 1

        except Exception as e:
            print(f"Erro ao processar email da fila de erro: {e}")
            r.lpush(ERROR_QUEUE, error_data)

    if retried_count > 0:
        print(f"🔄 {retried_count} emails reenviados para processamento")
    if exhausted_count > 0:
        print(f"⚠️  {exhausted_count} emails mantidos na fila de erro após {max_retries} tentativas")

def main():
    r = redis.Redis.from_url(REDIS_URL, socket_timeout=None, socket_connect_timeout=30, socket_keepalive=True)
    log_config()
    print("Aguardando mensagens...")
    
    # Recupera emails que estavam sendo processados
    recover_processing_queue(r)
    
    # Mostra status inicial das filas
    show_queue_status(r)
    
    # Tenta reprocessar emails com erro (máximo 3 tentativas)
    retry_failed_emails(r, max_retries=3)
    
    while True:
        try:
            # Move email da fila principal para fila de processamento (atomico)
            # blmove substitui brpoplpush removido no Redis 7+
            email_data = r.blmove(QUEUE_NAME, PROCESSING_QUEUE, 0, 'RIGHT', 'LEFT')
            print(f"📧 Processando email: {email_data}")
            
            # Processa o email
            success = process_email(r, email_data)
            
            if success:
                # Remove da fila de processamento apenas se enviado com sucesso
                r.lrem(PROCESSING_QUEUE, 1, email_data)
                print("✅ Email removido da fila de processamento")
            else:
                # Remove da fila de processamento (já foi movido para error_queue)
                r.lrem(PROCESSING_QUEUE, 1, email_data)
                print("❌ Email movido para fila de erro")
                
        except KeyboardInterrupt:
            print("\n🛑 Worker interrompido pelo usuário")
            break
        except Exception as e:
            print(f"💥 Erro crítico no worker: {e}")
            time.sleep(5)  # Aguarda antes de tentar novamente

if __name__ == "__main__":
    main()