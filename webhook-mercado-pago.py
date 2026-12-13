"""
Entrega automática do e-book Pernas Leves via webhook do Mercado Pago.

Como funciona:
1. A cliente paga na própria página: Pix QR/copia-cola ou cartão até 3x
   tokenizado pelo SDK/Brick do Mercado Pago (sem redirect).
2. O Mercado Pago avisa este servidor com um webhook (notificação de pagamento).
3. Este script confere o pagamento na API do Mercado Pago (não confia só no
   aviso que chegou) e, se o status for "approved", envia o e-book em PDF
   por e-mail para a cliente.

IMPORTANTE — segurança:
- NENHUMA credencial está escrita neste arquivo. Tudo vem de variáveis de
  ambiente (ver .env.example). Nunca cole access token, senha de e-mail ou
  chave aqui, nem no chat.
- Este script roda no Render e serve TAMBÉM a página (index.html em /
  e obrigado.html em /obrigado.html), sem depender de créditos do
  Netlify. A cópia no Netlify continua funcionando como reserva,
  chamando esta mesma API. Ver PUBLICACAO-V8-RENDER.md.
- O PDF do e-book NÃO fica público na presell. Ele só é enviado por e-mail
  depois do pagamento aprovado, ou liberado na página de obrigado
  (obrigado.html) — que não deve ser divulgada publicamente.

Para rodar:
    pip install -r requirements.txt
    cp .env.example .env   # preencher com os dados reais, sem compartilhar
    python webhook-mercado-pago.py
"""

import hashlib
import re
import hmac
import json
import os
import secrets
import smtplib
import ssl
import threading
from urllib.parse import urlparse
import uuid
from datetime import datetime, timedelta, timezone
import time
from email.message import EmailMessage
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

# IDs de pagamentos já entregues, para não enviar o e-book 2 vezes.
SENT_FILE = Path(os.environ.get("SENT_FILE", "/tmp/pernas-leves-enviados.json"))
_enviados = set()
try:
    if SENT_FILE.exists():
        _enviados = set(json.loads(SENT_FILE.read_text()))
except Exception:
    _enviados = set()


def _marcar_enviado(payment_id):
    _enviados.add(str(payment_id))
    try:
        SENT_FILE.write_text(json.dumps(sorted(_enviados)))
    except Exception:
        pass

PENDING_FILE = Path(os.environ.get("PENDING_ORDERS_FILE", "/tmp/pernas-leves-pedidos-pendentes.json"))
_pending_lock = threading.Lock()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

def email_valido(email):
    return bool(email and len(email) <= 254 and EMAIL_RE.match(email.strip()))

def _ler_pendentes():
    try:
        dados = json.loads(PENDING_FILE.read_text()) if PENDING_FILE.exists() else []
        return dados if isinstance(dados, list) else []
    except Exception:
        return []

def _salvar_pendentes(pedidos):
    PENDING_FILE.write_text(json.dumps(pedidos))

def _parse_data(valor):
    try:
        return datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except Exception:
        return None

def registrar_pedido_pendente(nome, email, pedido_id=None, preco=None, **extras):
    agora = datetime.now(timezone.utc)
    pedido = {"id": pedido_id or str(uuid.uuid4()), "nome": nome, "email": email, "criado_em": agora.isoformat(), "status": "pendente", "preco_brl": preco}
    pedido.update(extras)
    with _pending_lock:
        pedidos = [x for x in _ler_pendentes() if (_parse_data(x.get("criado_em")) or agora) > agora - timedelta(days=2)]
        pedidos.append(pedido)
        _salvar_pendentes(pedidos)
    return pedido

def buscar_pedido(pedido_id):
    for pedido in _ler_pendentes():
        if pedido.get("id") == str(pedido_id or ""):
            return dict(pedido)
    return None

def buscar_pedido_por_cliente(client_request_id):
    if not client_request_id:
        return None
    for pedido in _ler_pendentes():
        if pedido.get("client_request_id") == str(client_request_id):
            return dict(pedido)
    return None

def atualizar_pedido(pedido_id, **campos):
    with _pending_lock:
        pedidos = _ler_pendentes()
        atualizado = None
        for pedido in pedidos:
            if pedido.get("id") == str(pedido_id or ""):
                pedido.update(campos)
                atualizado = dict(pedido)
        if atualizado:
            _salvar_pendentes(pedidos)
        return atualizado

def _hash_token(token):
    return hashlib.sha256(str(token or "").encode()).hexdigest()

def _token_status_valido(pedido, token):
    esperado = str((pedido or {}).get("status_token_hash") or "")
    return bool(esperado and token and hmac.compare_digest(esperado, _hash_token(token)))

def cpf_valido(cpf):
    digitos = re.sub(r"\D", "", str(cpf or ""))
    if len(digitos) != 11 or len(set(digitos)) == 1:
        return False
    for tamanho in (9, 10):
        soma = sum(int(digitos[i]) * (tamanho + 1 - i) for i in range(tamanho))
        verificador = (soma * 10) % 11
        if verificador == 10:
            verificador = 0
        if verificador != int(digitos[tamanho]):
            return False
    return True

def _origem_permitida():
    origem = request.headers.get("Origin", "").rstrip("/")
    if not origem:
        return False
    extras = {x.strip().rstrip("/") for x in os.environ.get("ALLOWED_ORIGINS", "").split(",") if x.strip()}
    if origem in extras:
        return True
    u = urlparse(origem)
    host = (u.hostname or "").lower()
    if host in ("localhost", "127.0.0.1"):
        return True
    if u.scheme != "https":
        return False
    # Página servida pelo próprio Render (mesma origem) ou reserva Netlify.
    mesmo_host = host == (request.host or "").split(":")[0].lower()
    return mesmo_host or host.endswith(".netlify.app")

_criacao_pagamento = {}
def _limite_criacao_ok():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
    agora = time.time()
    recentes = [t for t in _criacao_pagamento.get(ip, []) if agora - t < 600]
    if len(recentes) >= 10:
        _criacao_pagamento[ip] = recentes
        return False
    recentes.append(agora)
    _criacao_pagamento[ip] = recentes
    return True

def reivindicar_pedido_pendente(pagamento):
    """Casa sem ambiguidade: um único pedido pendente criado antes do pagamento
    (tolerância de 5 min) e nas últimas 24h. Se houver 2+, não adivinha."""
    criado = _parse_data(pagamento.get("date_created")) or datetime.now(timezone.utc)
    if criado.tzinfo is None:
        criado = criado.replace(tzinfo=timezone.utc)
    with _pending_lock:
        pedidos = _ler_pendentes()
        referencia = str(pagamento.get("external_reference") or "")
        if referencia:
            for pedido in pedidos:
                if pedido.get("id") == referencia and pedido.get("status") == "pendente" and email_valido(pedido.get("email", "")):
                    pedido["status"] = "reivindicado"
                    pedido["payment_id"] = str(pagamento.get("id") or "")
                    _salvar_pendentes(pedidos)
                    return dict(pedido)
            app.logger.error("external_reference sem pedido pendente correspondente")
            return None
        candidatos = []
        for pedido in pedidos:
            if pedido.get("status") != "pendente" or not email_valido(pedido.get("email", "")):
                continue
            quando = _parse_data(pedido.get("criado_em"))
            if quando and criado - timedelta(hours=24) <= quando <= criado + timedelta(minutes=5):
                candidatos.append(pedido)
        if len(candidatos) != 1:
            if candidatos:
                app.logger.error("Casamento ambíguo: %s pedidos pendentes para pagamento %s; envio retido", len(candidatos), pagamento.get("id"))
            return None
        candidatos[0]["status"] = "reivindicado"
        candidatos[0]["payment_id"] = str(pagamento.get("id") or "")
        _salvar_pendentes(pedidos)
        return dict(candidatos[0])

def concluir_pedido_pendente(payment_id, sucesso):
    with _pending_lock:
        pedidos = _ler_pendentes()
        for pedido in pedidos:
            if pedido.get("payment_id") == str(payment_id) and pedido.get("status") == "reivindicado":
                pedido["status"] = "entregue" if sucesso else "pendente"
                if not sucesso:
                    pedido.pop("payment_id", None)
        _salvar_pendentes(pedidos)

app = Flask(__name__)
# Render termina TLS no proxy: sem isto request.host_url sai http:// e o
# Mercado Pago rejeita back_urls/notification_url/auto_return.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# --- Configuração: tudo por variável de ambiente, nada fixo no código ---
MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN", "")  # Access Token do Mercado Pago (Robson)
MP_WEBHOOK_SECRET = os.environ.get("MP_WEBHOOK_SECRET", "")  # Chave secreta do webhook, se configurada
EBOOK_PATH = os.environ.get(
    "EBOOK_PATH",
    str(Path(__file__).parent / "pernas-leves-ebook.pdf"),
)
EBOOK_PRICE_BRL = float(os.environ.get("EBOOK_PRICE_BRL", "27"))
# v7: preço REAL mora no servidor. EBOOK_PRICE_BRL é o valor inicial/base;
# o admin pode alterá-lo sem novo deploy da página (ver /admin/preco).
# A alteração fica em PRICE_FILE; num restart do Render sem disco
# persistente ela volta ao EBOOK_PRICE_BRL — por isso, ao fixar o preço
# definitivo, igualar também a variável no Render (não gasta crédito Netlify).
PRICE_FILE = Path(os.environ.get("PRICE_FILE", "/tmp/pernas-leves-preco.json"))
_price_lock = threading.Lock()
PRECO_MIN_BRL, PRECO_MAX_BRL = 1.00, 999.99

def _preco_valido(valor):
    try:
        v = round(float(str(valor).replace(",", ".")), 2)
    except Exception:
        return None
    return v if PRECO_MIN_BRL <= v <= PRECO_MAX_BRL else None

def preco_atual():
    try:
        v = _preco_valido(json.loads(PRICE_FILE.read_text()).get("price_brl"))
        if v is not None:
            return v
    except Exception:
        pass
    return _preco_valido(EBOOK_PRICE_BRL) or 27.00

def definir_preco(valor):
    v = _preco_valido(valor)
    if v is None:
        return None
    with _price_lock:
        PRICE_FILE.write_text(json.dumps({"price_brl": v, "atualizado_em": datetime.now(timezone.utc).isoformat()}))
    return v

# --- v7 config remota: página carrega daqui; admin muda sem deploy ---
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "/tmp/pernas-leves-config.json"))
CONFIG_PADRAO = {
    "headline": "Pernas pesadas e inchadas no fim do dia? Comece por dentro.",
    "subhead": "Um guia prático, em PDF, com rotina, exercícios, alimentação e cuidado com a pele — para cuidar das pernas todos os dias, em casa.",
    "cta_text": "QUERO O E-BOOK PERNAS LEVES",
    "whatsapp_url": os.environ.get("WHATSAPP_URL", "https://wa.me/5555962277942"),
    # Rota antiga /siteoficial respondeu 404 em 13/12/2026. Não inventar
    # substituta: admin informa o link de afiliado confirmado pelo produtor.
    "upsell_url": os.environ.get("UPSELL_URL", ""),
    "checkout_url": "",  # legado; checkout transparente Pix/cartão é o padrão
    # Public Key do Mercado Pago (não é segredo): necessária ao Brick de
    # cartão para tokenizar no navegador. Access Token nunca sai do servidor.
    "mp_public_key": os.environ.get("MP_PUBLIC_KEY", ""),
    "kit3_brl": 399, "kit6_brl": 599, "kit9_brl": 799,  # só exibição (Venaliv)
}
_HOSTS = {
    "whatsapp_url": ("wa.me", "api.whatsapp.com"),
    "upsell_url": ("venaliv.com.br",),
    "checkout_url": ("mpago.la", "mercadopago.com.br", "mercadopago.com"),
}
_TEXTOS = {"headline": 140, "subhead": 280, "cta_text": 80}

def _url_valida(campo, valor):
    valor = str(valor or "").strip()
    if not valor:
        return ""
    u = urlparse(valor)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not any(host == h or host.endswith("." + h) for h in _HOSTS[campo]):
        return None
    return valor[:500]

def _validar_config(dados, parcial=True):
    """Valida tudo ou nada. Devolve dict limpo ou (None, erro)."""
    if not isinstance(dados, dict) or not dados:
        return None, "Nada para salvar."
    limpo = {}
    for campo, valor in dados.items():
        if campo == "price_brl":
            v = _preco_valido(valor)
            if v is None: return None, "Preço do e-book inválido."
            limpo[campo] = v
        elif campo in _TEXTOS:
            texto = " ".join(str(valor or "").split())
            if not texto or len(texto) > _TEXTOS[campo] or "<" in texto or ">" in texto:
                return None, f"Texto inválido: {campo}."
            limpo[campo] = texto
        elif campo in _HOSTS:
            v = _url_valida(campo, valor)
            if v is None: return None, f"Link inválido ou fora do domínio permitido: {campo}."
            limpo[campo] = v
        elif campo == "mp_public_key":
            chave = str(valor or "").strip()
            if chave and not re.fullmatch(r"(APP_USR|TEST)-[A-Za-z0-9-]{20,120}", chave):
                return None, "Public Key do Mercado Pago inválida."
            limpo[campo] = chave
        elif campo in ("kit3_brl", "kit6_brl", "kit9_brl"):
            try: v = round(float(str(valor).replace(",", ".")), 2)
            except Exception: return None, f"Valor inválido: {campo}."
            if not 1 <= v <= 9999: return None, f"Valor inválido: {campo}."
            limpo[campo] = v
        else:
            return None, f"Campo desconhecido: {campo}."
    return limpo, None

def config_atual():
    cfg = dict(CONFIG_PADRAO)
    try:
        salvo = json.loads(CONFIG_FILE.read_text())
        if isinstance(salvo, dict):
            limpo, erro = _validar_config({k: v for k, v in salvo.items() if k != "price_brl"}) if salvo else ({}, None)
            if not erro and limpo: cfg.update(limpo)
    except Exception:
        pass
    cfg["price_brl"] = preco_atual()
    return cfg

def salvar_config(dados):
    limpo, erro = _validar_config(dados)
    if erro:
        return None, erro
    with _price_lock:
        atual = {}
        try: atual = json.loads(CONFIG_FILE.read_text())
        except Exception: atual = {}
        if not isinstance(atual, dict): atual = {}
        preco = limpo.pop("price_brl", None)
        atual.update(limpo)
        CONFIG_FILE.write_text(json.dumps(atual, ensure_ascii=False))
        if preco is not None:
            PRICE_FILE.write_text(json.dumps({"price_brl": preco, "atualizado_em": datetime.now(timezone.utc).isoformat()}))
    return config_atual(), None

def _cors(resp):
    origem = request.headers.get("Origin", "").rstrip("/")
    host = (urlparse(origem).hostname or "").lower() if origem else ""
    mesmo_host = bool(host) and host == (request.host or "").split(":")[0].lower()
    if mesmo_host or host.endswith(".netlify.app"):
        resp.headers["Access-Control-Allow-Origin"] = origem
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Order-Token"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

_admin_falhas = {}
def _admin_autorizado():
    """Token admin só em variável de ambiente do Render (ADMIN_TOKEN).
    Nunca vai para a página/código. Comparação em tempo constante +
    trava simples contra tentativas repetidas por IP."""
    esperado = os.environ.get("ADMIN_TOKEN", "")
    if not esperado:
        return None  # não configurado
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
    agora = time.time()
    falhas = [t for t in _admin_falhas.get(ip, []) if agora - t < 600]
    _admin_falhas[ip] = falhas
    if len(falhas) >= 10:
        return False
    enviado = request.headers.get("Authorization", "")
    token = enviado[7:].strip() if enviado.lower().startswith("bearer ") else ""
    ok = bool(token) and hmac.compare_digest(token, esperado)
    if not ok:
        falhas.append(agora); _admin_falhas[ip] = falhas
    return ok

def _preco_do_pedido(pagamento):
    """Preço combinado no checkout (snapshot), para mudança de preço
    entre checkout e pagamento não barrar entrega já paga."""
    ref = str(pagamento.get("external_reference") or "")
    if ref:
        for pedido in _ler_pendentes():
            if pedido.get("id") == ref:
                v = _preco_valido(pedido.get("preco_brl"))
                if v is not None:
                    return v
    return preco_atual()

SMTP_HOST = os.environ.get("SMTP_HOST", "")  # ex.: smtp.gmail.com
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")  # e-mail que envia o e-book
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")  # senha de app, nunca a senha normal
FROM_EMAIL = os.environ.get("FROM_EMAIL", SMTP_USER)
FROM_NAME = os.environ.get("FROM_NAME", "Beleza da Aurora — Pernas Leves")


def verificar_assinatura(raw_body: bytes, signature_header: str) -> bool:
    """Valida a assinatura x-signature do Mercado Pago, quando há segredo.

    Sem segredo configurado, devolve True mas regista o aviso — e a
    confirmação real continua a ser feita na API (verificar_pagamento),
    por isso um aviso falso sozinho nunca liberta o e-book.
    """
    if not MP_WEBHOOK_SECRET:
        app.logger.warning("MP_WEBHOOK_SECRET vazio: assinatura não validada.")
        return True
    if not signature_header:
        # Aviso antigo do Mercado Pago pode vir sem assinatura; a
        # confirmação real é feita na API, então não bloqueia.
        app.logger.warning("Sem x-signature: prosseguindo com verificação na API.")
        return True
    # Formato: ts=...,v1=<hmac>
    parts = dict(p.split("=", 1) for p in signature_header.split(",") if "=" in p)
    ts, v1 = parts.get("ts", ""), parts.get("v1", "")
    manifest = f"id:{request.args.get('data.id', '')};request-id:{request.headers.get('x-request-id', '')};ts:{ts};"
    esperado = hmac.new(
        MP_WEBHOOK_SECRET.encode(), manifest.encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(esperado, v1)


def verificar_pagamento(payment_id: str):
    """Confere o pagamento na API do Mercado Pago. Devolve o dict ou None."""
    if not MP_ACCESS_TOKEN:
        app.logger.error("MP_ACCESS_TOKEN vazio: não é possível confirmar o pagamento.")
        return None
    r = requests.get(
        f"https://api.mercadopago.com/v1/payments/{payment_id}",
        headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
        timeout=20,
    )
    if r.status_code != 200:
        app.logger.error("Mercado Pago devolveu %s para o pagamento %s", r.status_code, payment_id)
        return None
    return r.json()


def enviar_ebook_via_sendgrid(destinatario: str, nome: str = "") -> bool:
    """Envia o PDF via API do SendGrid (HTTPS), que o Render aceita."""
    import base64

    if not email_valido(destinatario):
        app.logger.error("E-mail inválido; SendGrid não chamado")
        return False
    api_key = os.environ.get("SENDGRID_API_KEY", "")
    pdf = Path(EBOOK_PATH)
    if not api_key or not pdf.exists():
        return False
    saudacao = f"Olá, {nome}! " if nome else "Olá! "
    corpo = (
        f"{saudacao}Obrigada pela sua compra!\n\n"
        "Seu e-book Pernas Leves — Guia prático para pernas pesadas, inchadas e varizes está em anexo, em PDF.\n\n"
        "Comece pela rotina de 7 dias, na página 19, e siga no seu ritmo.\n\n"
        "Dúvidas? Fale no WhatsApp da Beleza da Aurora.\n\n"
        "Beleza da Aurora — Pernas bonitas, cuidado com a pele, dicas.\n\n"
        "Aviso: este é um material educativo. Não substitui consulta médica.\n"
    )
    payload = {
        "personalizations": [{"to": [{"email": destinatario}]}],
        "from": {"email": FROM_EMAIL, "name": FROM_NAME},
        "subject": "Seu e-book Pernas Leves — Beleza da Aurora",
        "content": [{"type": "text/plain", "value": corpo}],
        "attachments": [
            {
                "content": base64.b64encode(pdf.read_bytes()).decode(),
                "filename": "pernas-leves-ebook.pdf",
                "type": "application/pdf",
                "disposition": "attachment",
            }
        ],
    }
    r = requests.post(
        "https://api.sendgrid.com/v3/mail/send",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if r.status_code not in (200, 202):
        app.logger.error("SendGrid devolveu %s: %s", r.status_code, r.text[:300])
        return False
    return True


def enviar_ebook(destinatario: str, nome: str = "") -> bool:
    """Envia o PDF do e-book por e-mail. Devolve True se enviou."""
    if not email_valido(destinatario):
        app.logger.error("E-mail inválido; envio não tentado")
        return False
    if os.environ.get("SENDGRID_API_KEY"):
        return enviar_ebook_via_sendgrid(destinatario, nome)
    pdf = Path(EBOOK_PATH)
    if not pdf.exists():
        app.logger.error("PDF do e-book não encontrado em %s", pdf)
        return False
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD):
        app.logger.error("SMTP não configurado: preencha SMTP_HOST, SMTP_USER e SMTP_PASSWORD.")
        return False

    msg = EmailMessage()
    msg["Subject"] = "Seu e-book Pernas Leves — Beleza da Aurora"
    msg["From"] = f"{FROM_NAME} <{FROM_EMAIL}>"
    msg["To"] = destinatario
    saudacao = f"Olá, {nome}! " if nome else "Olá! "
    msg.set_content(
        f"""{saudacao}Obrigada pela sua compra!

Seu e-book Pernas Leves — Guia prático para pernas pesadas, inchadas e varizes está em anexo, em PDF.

Comece pela rotina de 7 dias, na página 19, e siga no seu ritmo.

Dúvidas? Fale no WhatsApp da Beleza da Aurora.

Beleza da Aurora — Pernas bonitas, cuidado com a pele, dicas.

Aviso: este é um material educativo. Não substitui consulta médica.
"""
    )
    msg.add_attachment(
        pdf.read_bytes(),
        maintype="application",
        subtype="pdf",
        filename="pernas-leves-ebook.pdf",
    )
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.starttls(context=context)
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    except Exception:
        # Render pode bloquear a porta 587; tenta a porta segura 465.
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=20, context=context) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        except Exception as e:
            app.logger.error("Falha ao enviar e-mail para %s: %s", destinatario, e)
            return False
    return True


_process_lock = threading.Lock()

def processar_pagamento(pagamento):
    """Envia o e-book se aprovado e no valor combinado. Serializado para
    webhook e polling não entregarem em duplicidade."""
    with _process_lock:
        payment_id = str(pagamento.get("id") or "")
        if not payment_id or payment_id in _enviados:
            return False
        status = pagamento.get("status")
        valor = float(pagamento.get("transaction_amount") or 0)
        email = (pagamento.get("payer") or {}).get("email", "")
        nome = (pagamento.get("payer") or {}).get("first_name", "")
        app.logger.info("Pagamento %s: status=%s valor=%s", payment_id, status, valor)
        if status != "approved":
            return False
        preco_esperado = _preco_do_pedido(pagamento)
        if valor < preco_esperado:
            app.logger.error("Valor %s abaixo de R$%s no pagamento %s", valor, preco_esperado, payment_id)
            return False
        # Pedido criado na página é a fonte do e-mail de entrega (Pix pode
        # não trazer e-mail do pagador). Reivindicar também fecha o pedido.
        pedido = reivindicar_pedido_pendente(pagamento)
        if pedido:
            email, nome = pedido["email"], pedido.get("nome", nome)
        elif not email_valido(email):
            app.logger.error("Pagamento %s aprovado sem e-mail válido e sem pedido pendente único", payment_id)
            return False
        sucesso = enviar_ebook(email, nome)
        if pedido:
            concluir_pedido_pendente(payment_id, sucesso)
            if sucesso:
                atualizar_pedido(pedido["id"], status_pagamento="approved", entrega_enviada=True)
        if sucesso:
            _marcar_enviado(payment_id)
            app.logger.info("E-book enviado (pagamento %s)", payment_id)
            return True
        return False

def verificar_pagamentos_recentes():
    """Verificação automática: pergunta ao Mercado Pago se há pagamentos
    aprovados novos, sem depender da notificação (webhook)."""
    if not MP_ACCESS_TOKEN:
        app.logger.error("MP_ACCESS_TOKEN vazio: verificação automática impossível.")
        return {"ok": False, "erro": "sem token"}
    try:
        r = requests.get(
            "https://api.mercadopago.com/v1/payments/search?sort=date_created&criteria=desc&limit=20",
            headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
            timeout=20,
        )
    except Exception as e:
        app.logger.error("Erro ao buscar pagamentos: %s", e)
        return {"ok": False, "erro": str(e)}
    if r.status_code != 200:
        app.logger.error("Mercado Pago devolveu %s na busca de pagamentos", r.status_code)
        return {"ok": False, "erro": f"MP {r.status_code}"}
    enviados = 0
    for pagamento in (r.json().get("results") or []):
        # A busca lista pagamentos sem o e-mail do pagador; é preciso
        # buscar cada pagamento por ID para ter o e-mail completo.
        completo = verificar_pagamento(str(pagamento.get("id") or ""))
        if completo and processar_pagamento(completo):
            enviados += 1
    return {"ok": True, "enviados": enviados}


def _loop_verificacao():
    while True:
        time.sleep(120)
        try:
            verificar_pagamentos_recentes()
        except Exception as e:
            app.logger.error("Loop de verificação falhou: %s", e)


threading.Thread(target=_loop_verificacao, daemon=True).start()


# --- v8 checkout transparente: Pix QR/copia-cola + cartão tokenizado ---
def _json_resposta(r):
    try:
        dados = r.json()
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}

def _post_pagamento_mp(payload, idempotency_key):
    return requests.post(
        "https://api.mercadopago.com/v1/payments",
        headers={
            "Authorization": f"Bearer {MP_ACCESS_TOKEN}",
            "Content-Type": "application/json",
            "X-Idempotency-Key": idempotency_key,
        },
        json=payload,
        timeout=20,
    )

def _status_publico(status, status_detail=""):
    if status == "approved":
        return "aprovado"
    if status in ("pending", "in_process", "in_mediation", "authorized"):
        return "aguardando"
    if status in ("cancelled", "expired") or "expired" in str(status_detail):
        return "expirado"
    if status in ("rejected", "refunded", "charged_back"):
        return "recusado"
    return "aguardando"

def _email_mascarado(email):
    email = str(email or "")
    if "@" not in email:
        return ""
    local, dominio = email.split("@", 1)
    return (local[:2] + "***@" + dominio) if local else "***@" + dominio

def _resumo_pagamento(pedido, pagamento):
    detalhes = pagamento.get("transaction_details") or {}
    resumo = {
        "ok": True,
        "pedido_id": pedido.get("id"),
        "metodo": pedido.get("metodo") or pagamento.get("payment_method_id"),
        "status": _status_publico(pagamento.get("status"), pagamento.get("status_detail")),
        "status_mp": pagamento.get("status"),
        "status_detail": pagamento.get("status_detail"),
        "price_brl": pedido.get("preco_brl"),
        "email_mascarado": _email_mascarado(pedido.get("email")),
        "entrega_enviada": bool(pedido.get("entrega_enviada") or str(pagamento.get("id") or "") in _enviados),
    }
    if pedido.get("metodo") == "cartao" or pagamento.get("installments"):
        resumo.update({
            "installments": pagamento.get("installments"),
            "installment_amount": detalhes.get("installment_amount"),
            "total_paid_amount": detalhes.get("total_paid_amount"),
        })
    if pedido.get("metodo") == "pix":
        dados = ((pagamento.get("point_of_interaction") or {}).get("transaction_data") or {})
        resumo["pix"] = {
            "qr_code": dados.get("qr_code", ""),
            "qr_code_base64": dados.get("qr_code_base64", ""),
            "ticket_url": dados.get("ticket_url", ""),
            "expira_em": pagamento.get("date_of_expiration") or pedido.get("expira_em"),
        }
    return resumo

def _validar_comprador(dados):
    nome = " ".join(str(dados.get("nome") or "").split())[:120]
    email = str(dados.get("email") or "").strip().lower()
    cpf = re.sub(r"\D", "", str(dados.get("cpf") or ""))
    if len(nome) < 3 or not email_valido(email):
        return None, "Informe nome e e-mail válidos."
    if not cpf_valido(cpf):
        return None, "Informe um CPF válido."
    partes = nome.split()
    return {
        "nome": nome,
        "primeiro_nome": partes[0],
        "sobrenome": " ".join(partes[1:]) or partes[0],
        "email": email,
        "cpf": cpf,
    }, None

def _client_request_id(dados):
    valor = str(dados.get("client_request_id") or "").strip()
    return valor if re.fullmatch(r"[A-Za-z0-9-]{16,80}", valor) else str(uuid.uuid4())

def _erro_json(mensagem, status):
    resp = jsonify({"ok": False, "erro": mensagem})
    resp.status_code = status
    return _cors(resp)

def _preparar_pedido(comprador, metodo, client_request_id):
    """Reaproveita tentativa idempotente ou cria pedido + token de status.
    CPF nunca é guardado; token de status só como hash."""
    existente = buscar_pedido_por_cliente(client_request_id)
    if existente and (existente.get("email") != comprador["email"] or existente.get("metodo") != metodo):
        # ID reaproveitado após corrigir e-mail/método não pode prender a
        # compradora: trata como nova tentativa (a antiga fica pendente e
        # expira), em vez de devolver "Tentativa inválida".
        client_request_id = str(uuid.uuid4())
        existente = None
    if existente:
        token = secrets.token_urlsafe(32)
        existente = atualizar_pedido(existente["id"], status_token_hash=_hash_token(token)) or existente
        return existente, token, None
    token = secrets.token_urlsafe(32)
    pedido = registrar_pedido_pendente(
        comprador["nome"], comprador["email"], preco=preco_atual(),
        metodo=metodo, client_request_id=client_request_id,
        status_token_hash=_hash_token(token), status_pagamento="criando",
        entrega_enviada=False,
    )
    return pedido, token, None

def _payload_base(pedido, comprador):
    base = os.environ.get("PUBLIC_BASE_URL", request.host_url.rstrip("/"))
    return {
        "transaction_amount": pedido["preco_brl"],
        "description": "E-book Pernas Leves — Beleza da Aurora",
        "external_reference": pedido["id"],
        "notification_url": base + "/webhook/mercado-pago",
        "statement_descriptor": "BELEZA DA AURORA",
        "payer": {
            "email": comprador["email"],
            "first_name": comprador["primeiro_nome"],
            "last_name": comprador["sobrenome"],
            "identification": {"type": "CPF", "number": comprador["cpf"]},
        },
        "additional_info": {"items": [{
            "id": "pernas-leves-ebook",
            "title": "E-book Pernas Leves — Beleza da Aurora",
            "quantity": 1,
            "unit_price": pedido["preco_brl"],
        }]},
    }

def _finalizar_criacao(pedido, token, pagamento):
    payment_id = str(pagamento.get("id") or "")
    pedido = atualizar_pedido(
        pedido["id"], payment_id=payment_id,
        status_pagamento=pagamento.get("status"),
        expira_em=pagamento.get("date_of_expiration"),
    ) or pedido
    if pagamento.get("status") == "approved":
        processar_pagamento(pagamento)
        pedido = buscar_pedido(pedido["id"]) or pedido
    resumo = _resumo_pagamento(pedido, pagamento)
    resumo["token_status"] = token
    return _cors(jsonify(resumo))

@app.route("/criar-pix", methods=["POST", "OPTIONS"])
def criar_pix():
    """Pix transparente: QR/copia-cola na própria página, sem redirect."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    if not _origem_permitida():
        return _erro_json("Origem não permitida.", 403)
    if not _limite_criacao_ok():
        return _erro_json("Muitas tentativas. Aguarde alguns minutos.", 429)
    dados = request.get_json(silent=True) or {}
    comprador, erro = _validar_comprador(dados)
    if erro:
        return _erro_json(erro, 400)
    if not MP_ACCESS_TOKEN:
        return _erro_json("Pagamento indisponível no momento.", 503)
    pedido, token, erro = _preparar_pedido(comprador, "pix", _client_request_id(dados))
    if erro:
        return _erro_json(erro, 409)
    if pedido.get("payment_id"):
        pagamento = verificar_pagamento(pedido["payment_id"])
        if pagamento and pagamento.get("external_reference") == pedido["id"]:
            if _status_publico(pagamento.get("status"), pagamento.get("status_detail")) in ("aguardando", "aprovado"):
                return _finalizar_criacao(pedido, token, pagamento)
            return _erro_json("Este Pix expirou ou foi cancelado. Gere um novo Pix.", 409)
    payload = _payload_base(pedido, comprador)
    payload["payment_method_id"] = "pix"
    payload["date_of_expiration"] = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(timespec="milliseconds")
    try:
        r = _post_pagamento_mp(payload, pedido["id"])
        pagamento = _json_resposta(r)
    except Exception:
        app.logger.exception("Falha de rede ao criar Pix")
        return _erro_json("Não foi possível gerar o Pix. Tente novamente.", 502)
    dados_pix = ((pagamento.get("point_of_interaction") or {}).get("transaction_data") or {})
    if r.status_code not in (200, 201) or not pagamento.get("id") or not dados_pix.get("qr_code"):
        app.logger.error("Mercado Pago não criou Pix: status=%s erro=%s", r.status_code, pagamento.get("error") or pagamento.get("message"))
        atualizar_pedido(pedido["id"], status_pagamento="erro_criacao")
        return _erro_json("Não foi possível gerar o Pix. Confira os dados e tente novamente.", 502)
    return _finalizar_criacao(pedido, token, pagamento)

@app.route("/criar-cartao", methods=["POST", "OPTIONS"])
def criar_cartao():
    """Cartão transparente até 3x. Recebe só token do Brick/SDK; número,
    validade e CVV nunca chegam a este servidor."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    if not _origem_permitida():
        return _erro_json("Origem não permitida.", 403)
    if not _limite_criacao_ok():
        return _erro_json("Muitas tentativas. Aguarde alguns minutos.", 429)
    dados = request.get_json(silent=True) or {}
    proibidos = {"card_number", "cardNumber", "security_code", "securityCode", "cvv", "expiration_month", "expiration_year"}
    if proibidos.intersection(dados.keys()):
        return _erro_json("Dados do cartão devem ser tokenizados pelo Mercado Pago.", 400)
    comprador, erro = _validar_comprador(dados)
    if erro:
        return _erro_json(erro, 400)
    token_cartao = str(dados.get("token") or "").strip()
    metodo = str(dados.get("payment_method_id") or "").strip().lower()
    issuer_id = str(dados.get("issuer_id") or "").strip()
    try:
        parcelas = int(dados.get("installments"))
    except Exception:
        parcelas = 0
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", token_cartao):
        return _erro_json("Token do cartão inválido. Confira o cartão e tente novamente.", 400)
    if not re.fullmatch(r"[a-z0-9_-]{2,30}", metodo) or metodo == "pix":
        return _erro_json("Bandeira do cartão inválida.", 400)
    if issuer_id and not issuer_id.isdigit():
        return _erro_json("Emissor do cartão inválido.", 400)
    if parcelas < 1 or parcelas > 3:
        return _erro_json("Parcelamento permitido: 1 a 3 vezes.", 400)
    if not MP_ACCESS_TOKEN:
        return _erro_json("Pagamento indisponível no momento.", 503)
    pedido, token, erro = _preparar_pedido(comprador, "cartao", _client_request_id(dados))
    if erro:
        return _erro_json(erro, 409)
    if pedido.get("payment_id"):
        pagamento = verificar_pagamento(pedido["payment_id"])
        if pagamento and pagamento.get("external_reference") == pedido["id"]:
            return _finalizar_criacao(pedido, token, pagamento)
    payload = _payload_base(pedido, comprador)
    payload.update({
        "token": token_cartao,
        "payment_method_id": metodo,
        "installments": parcelas,
        "binary_mode": False,
    })
    if issuer_id:
        payload["issuer_id"] = int(issuer_id)
    try:
        r = _post_pagamento_mp(payload, pedido["id"])
        pagamento = _json_resposta(r)
    except Exception:
        app.logger.exception("Falha de rede ao criar pagamento com cartão")
        return _erro_json("Não foi possível processar o cartão. Tente novamente.", 502)
    if r.status_code not in (200, 201) or not pagamento.get("id"):
        app.logger.error("Mercado Pago não criou cartão: status=%s erro=%s", r.status_code, pagamento.get("error") or pagamento.get("message"))
        atualizar_pedido(pedido["id"], status_pagamento="erro_criacao")
        return _erro_json("Não foi possível processar o cartão. Confira os dados ou use Pix.", 502)
    return _finalizar_criacao(pedido, token, pagamento)

@app.route("/pagamento-status", methods=["POST", "OPTIONS"])
def pagamento_status():
    """Polling seguro: token por pedido; payment_id nunca vem do navegador.
    Confirma no Mercado Pago e dispara entrega se aprovado."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    if not _origem_permitida():
        return _erro_json("Origem não permitida.", 403)
    dados = request.get_json(silent=True) or {}
    pedido = buscar_pedido(dados.get("pedido_id"))
    if not pedido or not _token_status_valido(pedido, request.headers.get("X-Order-Token", "")):
        return _erro_json("Pedido não encontrado.", 404)
    if not pedido.get("payment_id"):
        return _cors(jsonify({
            "ok": True, "pedido_id": pedido["id"], "metodo": pedido.get("metodo"),
            "status": "aguardando", "price_brl": pedido.get("preco_brl"),
            "email_mascarado": _email_mascarado(pedido.get("email")),
            "entrega_enviada": False,
        }))
    pagamento = verificar_pagamento(pedido["payment_id"])
    if not pagamento:
        return _erro_json("Não foi possível confirmar agora. Tentaremos novamente.", 502)
    if str(pagamento.get("external_reference") or "") != pedido["id"]:
        app.logger.error("Status: external_reference divergente no pedido %s", pedido["id"])
        return _erro_json("Não foi possível confirmar este pedido.", 409)
    if float(pagamento.get("transaction_amount") or 0) < float(pedido.get("preco_brl") or 0):
        return _erro_json("Valor do pagamento divergente.", 409)
    if pagamento.get("status") == "approved":
        processar_pagamento(pagamento)
    pedido = atualizar_pedido(
        pedido["id"], status_pagamento=pagamento.get("status"),
        entrega_enviada=bool(pedido.get("entrega_enviada") or str(pagamento.get("id") or "") in _enviados),
    ) or pedido
    return _cors(jsonify(_resumo_pagamento(pedido, pagamento)))

def _base_publica():
    """Base HTTPS pública. PUBLIC_BASE_URL manda; senão host da requisição
    forçando https fora de localhost (proxy do Render)."""
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if base:
        u = urlparse(base)
        if u.scheme == "http" and (u.hostname or "") not in ("localhost", "127.0.0.1"):
            base = "https://" + base[len("http://"):]
        return base
    host = (request.host or "").split(":")[0].lower()
    esquema = "http" if host in ("localhost", "127.0.0.1") else "https"
    return f"{esquema}://{request.host}"

def _url_sucesso(base):
    """SUCCESS_URL só se for HTTPS válida; senão página Render local.
    Valor antigo/inválido no ambiente não pode derrubar o checkout."""
    sucesso = os.environ.get("SUCCESS_URL", "").strip()
    u = urlparse(sucesso)
    if u.scheme == "https" and u.hostname:
        return sucesso
    if sucesso:
        app.logger.warning("SUCCESS_URL inválida ignorada; usando /obrigado.html")
    return base + "/obrigado.html"

def _post_preferencia_mp(payload):
    return requests.post(
        "https://api.mercadopago.com/checkout/preferences",
        headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}",
                 "Content-Type": "application/json"},
        json=payload, timeout=20)

@app.route("/criar-checkout", methods=["POST", "OPTIONS"])
def criar_checkout():
    """Checkout original MP: preferência com external_reference = pedido;
    casamento exato na entrega. Pix/cartão até 3x acontecem no MP."""
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
    elif not _origem_permitida():
        resp = jsonify({"ok": False, "erro": "Origem não permitida."}); resp.status_code = 403
    elif not _limite_criacao_ok():
        resp = jsonify({"ok": False, "erro": "Muitas tentativas. Aguarde alguns minutos."}); resp.status_code = 429
    else:
        dados = request.get_json(silent=True) or {}
        nome = " ".join(str(dados.get("nome") or "").split())[:120]
        email = str(dados.get("email") or "").strip().lower()
        if len(nome) < 3 or not email_valido(email):
            resp = jsonify({"ok": False, "erro": "Informe nome e e-mail válidos."}); resp.status_code = 400
        elif not MP_ACCESS_TOKEN:
            resp = jsonify({"ok": False, "erro": "Checkout indisponível no momento."}); resp.status_code = 503
        else:
            preco = preco_atual()
            pedido = registrar_pedido_pendente(nome, email, preco=preco)
            base = _base_publica()
            sucesso = _url_sucesso(base)
            partes = nome.split()
            comum = {
                "items": [{"id": "pernas-leves-ebook",
                           "title": "E-book Pernas Leves — Beleza da Aurora",
                           "quantity": 1, "currency_id": "BRL",
                           "unit_price": preco}],
                "payer": {"name": partes[0],
                          "surname": " ".join(partes[1:]) or partes[0],
                          "email": email},
                "external_reference": pedido["id"],
                "notification_url": base + "/webhook/mercado-pago",
                "back_urls": {"success": sucesso, "pending": sucesso,
                              "failure": base + "/"},
            }
            completo = {**comum,
                        "payment_methods": {"installments": 3,
                                            "default_installments": 1},
                        "auto_return": "approved"}
            url = None
            # Completo primeiro; se o MP rejeitar algum campo opcional,
            # tenta o essencial em vez de prender a compradora no erro.
            for tentativa, payload in enumerate((completo, comum), 1):
                try:
                    r = _post_preferencia_mp(payload)
                    dados_mp = _json_resposta(r)
                except Exception:
                    app.logger.exception("Falha de rede ao criar preferência MP")
                    break
                url = dados_mp.get("init_point") or dados_mp.get("sandbox_init_point")
                if url and r.status_code in (200, 201):
                    break
                causas = [c.get("code") for c in (dados_mp.get("cause") or [])
                          if isinstance(c, dict)]
                app.logger.error(
                    "MP não criou preferência (tentativa %s): status=%s "
                    "erro=%s causas=%s", tentativa, r.status_code,
                    dados_mp.get("message") or dados_mp.get("error"), causas)
                url = None
                if r.status_code in (401, 403):
                    break  # token/permissão: repetir não resolve
            if not url:
                resp = jsonify({"ok": False, "erro": "Não foi possível abrir o pagamento. Tente novamente."}); resp.status_code = 502
            else:
                atualizar_pedido(pedido["id"], checkout_criado=True)
                resp = jsonify({"ok": True, "checkout_url": url, "price_brl": preco})
    return _cors(resp)

@app.route("/preco", methods=["GET", "OPTIONS"])
def preco_publico():
    """Preço vigente para a página exibir. Fonte da verdade: servidor."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    v = preco_atual()
    return _cors(jsonify({"ok": True, "price_brl": v, "display": f"R$ {v:.2f}".replace(".", ",")}))

@app.route("/admin/preco", methods=["GET", "POST", "OPTIONS"])
def admin_preco():
    """Administrador muda o preço sem deploy da página.
    Exige Authorization: Bearer <ADMIN_TOKEN do Render>. Sem token
    configurado, endpoint fica desligado (503) — nunca aberto."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    autorizado = _admin_autorizado()
    if autorizado is None:
        resp = jsonify({"ok": False, "erro": "Admin não configurado no servidor."}); resp.status_code = 503
        return _cors(resp)
    if not autorizado:
        resp = jsonify({"ok": False, "erro": "Não autorizado."}); resp.status_code = 401
        return _cors(resp)
    if request.method == "GET":
        return _cors(jsonify({"ok": True, "price_brl": preco_atual()}))
    dados = request.get_json(silent=True) or {}
    # Só aceita o novo preço; qualquer outro campo do navegador é ignorado.
    novo = definir_preco(dados.get("price_brl"))
    if novo is None:
        resp = jsonify({"ok": False, "erro": f"Preço inválido. Use entre R$ {PRECO_MIN_BRL:.2f} e R$ {PRECO_MAX_BRL:.2f}."}); resp.status_code = 400
        return _cors(resp)
    app.logger.info("Preço alterado pelo admin para R$%.2f", novo)
    return _cors(jsonify({"ok": True, "price_brl": novo, "display": f"R$ {novo:.2f}".replace(".", ",")}))

@app.route("/config", methods=["GET", "OPTIONS"])
def config_publica():
    """Config que a página carrega (preço, links, textos). Sem segredos."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    return _cors(jsonify({"ok": True, "config": config_atual()}))

@app.route("/admin/config", methods=["GET", "POST", "OPTIONS"])
def admin_config():
    """Admin altera valores/links/textos sem deploy. Token do Render."""
    if request.method == "OPTIONS":
        return _cors(jsonify({"ok": True}))
    autorizado = _admin_autorizado()
    if autorizado is None:
        resp = jsonify({"ok": False, "erro": "Admin não configurado no servidor."}); resp.status_code = 503
        return _cors(resp)
    if not autorizado:
        resp = jsonify({"ok": False, "erro": "Não autorizado."}); resp.status_code = 401
        return _cors(resp)
    if request.method == "GET":
        return _cors(jsonify({"ok": True, "config": config_atual()}))
    cfg, erro = salvar_config(request.get_json(silent=True) or {})
    if erro:
        resp = jsonify({"ok": False, "erro": erro}); resp.status_code = 400
        return _cors(resp)
    app.logger.info("Config alterada pelo admin")
    return _cors(jsonify({"ok": True, "config": cfg}))

@app.route("/pedido-pendente", methods=["POST", "OPTIONS"])
def pedido_pendente():
    """Guarda nome/e-mail antes do checkout; Pix pode não trazer e-mail."""
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
    else:
        dados = request.get_json(silent=True) or {}
        nome = str(dados.get("nome") or "").strip()[:120]
        email = str(dados.get("email") or "").strip().lower()
        if not nome or not email_valido(email):
            resp = jsonify({"ok": False, "erro": "Informe nome e e-mail válidos."})
            resp.status_code = 400
        else:
            registrar_pedido_pendente(nome, email)
            resp = jsonify({"ok": True})
    return _cors(resp)

@app.route("/verificar", methods=["GET", "POST"])
def verificar_agora():
    """Verificação manual: chama agora a busca de pagamentos aprovados."""
    return jsonify(verificar_pagamentos_recentes()), 200


@app.route("/webhook/mercado-pago", methods=["POST"])
def webhook_mercado_pago():
    """Endpoint que o Mercado Pago chama quando um pagamento muda de estado."""
    dados = request.get_json(silent=True) or {}
    # O Mercado Pago pode avisar por "data.id" (payment) ou por "id" + "topic".
    payment_id = str((dados.get("data") or {}).get("id") or dados.get("id") or "")
    topic = dados.get("type") or dados.get("topic") or ""
    if not payment_id:
        return jsonify({"ok": True, "motivo": "sem payment_id, ignorado"}), 200
    if topic and not str(topic).startswith("payment"):
        return jsonify({"ok": True, "motivo": f"topic {topic} ignorado"}), 200

    if not verificar_assinatura(request.data, request.headers.get("x-signature", "")):
        return jsonify({"ok": False, "erro": "assinatura inválida"}), 401

    pagamento = verificar_pagamento(payment_id)
    if not pagamento:
        return jsonify({"ok": False, "erro": "não foi possível confirmar o pagamento"}), 200

    enviado = processar_pagamento(pagamento)
    return jsonify({"ok": enviado, "payment_id": payment_id}), 200


# --- Página servida pelo próprio Render (sem créditos Netlify) ---
# Whitelist fixa: só estes dois HTML. O PDF do e-book nunca é servido
# por rota pública — continua só no anexo do e-mail após pagamento.
_PAGINAS = {"index": "index.html", "obrigado": "obrigado.html"}

def _servir_pagina(nome):
    arquivo = Path(__file__).parent / _PAGINAS[nome]
    if not arquivo.exists():
        return jsonify({"ok": False, "erro": "Página não publicada neste serviço."}), 404
    resp = send_file(arquivo, mimetype="text/html; charset=utf-8")
    # HTML sempre revalidado: config/preço já vêm de /config, e uma nova
    # versão da página entra no próximo deploy sem cache preso.
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp

@app.route("/", methods=["GET"])
@app.route("/index.html", methods=["GET"])
def pagina_inicial():
    """Presell + checkout Pix/cartão + admin oculto (?admin=1)."""
    return _servir_pagina("index")

@app.route("/obrigado.html", methods=["GET"])
def pagina_obrigado():
    return _servir_pagina("obrigado")

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "servico": "pernas-leves-webhook", "versao": "v9", "pagina": "render", "price_brl": preco_atual()}), 200


if __name__ == "__main__":
    # Porta por variável de ambiente (Render/Railway definem PORT).
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
