"""
Entrega automática do e-book Pernas Leves via webhook do Mercado Pago.

Como funciona:
1. A cliente paga R$27 no checkout do Mercado Pago (link criado pelo Robson).
2. O Mercado Pago avisa este servidor com um webhook (notificação de pagamento).
3. Este script confere o pagamento na API do Mercado Pago (não confia só no
   aviso que chegou) e, se o status for "approved", envia o e-book em PDF
   por e-mail para a cliente.

IMPORTANTE — segurança:
- NENHUMA credencial está escrita neste arquivo. Tudo vem de variáveis de
  ambiente (ver .env.example). Nunca cole access token, senha de e-mail ou
  chave aqui, nem no chat.
- Este script precisa rodar num servidor (Render, Railway, VPS etc.).
  Um site estático no Netlify Drop NÃO roda webhook — a presell fica no
  Netlify, o webhook fica num servidor à parte. Ver WEBHOOK-README.md.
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
from flask import Flask, jsonify, request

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

def registrar_pedido_pendente(nome, email, pedido_id=None, preco=None):
    agora = datetime.now(timezone.utc)
    pedido = {"id": pedido_id or str(uuid.uuid4()), "nome": nome, "email": email, "criado_em": agora.isoformat(), "status": "pendente", "preco_brl": preco}
    with _pending_lock:
        pedidos = [x for x in _ler_pendentes() if (_parse_data(x.get("criado_em")) or agora) > agora - timedelta(days=2)]
        pedidos.append(pedido)
        _salvar_pendentes(pedidos)
    return pedido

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
    "upsell_url": os.environ.get("UPSELL_URL", "https://venaliv.com.br/siteoficial?4f=1nALL027"),
    "checkout_url": "",  # vazio = checkout dinâmico Mercado Pago (recomendado)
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
    origem = request.headers.get("Origin", "")
    if origem.endswith(".netlify.app"):
        resp.headers["Access-Control-Allow-Origin"] = origem
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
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


def processar_pagamento(pagamento):
    """Envia o e-book se o pagamento estiver aprovado e no valor certo.
    Devolve True se enviou agora, False caso contrário."""
    payment_id = str(pagamento.get("id") or "")
    if not payment_id or payment_id in _enviados:
        return False
    status = pagamento.get("status")
    valor = float(pagamento.get("transaction_amount") or 0)
    email = (pagamento.get("payer") or {}).get("email", "")
    nome = (pagamento.get("payer") or {}).get("first_name", "")
    app.logger.info("Pagamento %s: status=%s valor=%s email=%s", payment_id, status, valor, email)
    if status != "approved":
        return False
    preco_esperado = _preco_do_pedido(pagamento)
    if valor < preco_esperado:
        app.logger.error("Valor %s abaixo de R$%s no pagamento %s", valor, preco_esperado, payment_id)
        return False
    pedido = None
    if not email_valido(email):
        pedido = reivindicar_pedido_pendente(pagamento)
        if not pedido:
            app.logger.error("Pagamento %s aprovado sem e-mail válido e sem pedido pendente único", payment_id)
            return False
        email, nome = pedido["email"], pedido.get("nome", nome)
    sucesso = enviar_ebook(email, nome)
    if pedido:
        concluir_pedido_pendente(payment_id, sucesso)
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


@app.route("/criar-checkout", methods=["POST", "OPTIONS"])
def criar_checkout():
    """Cria preferência MP com external_reference = pedido; casamento exato."""
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
    else:
        dados = request.get_json(silent=True) or {}
        nome = str(dados.get("nome") or "").strip()[:120]
        email = str(dados.get("email") or "").strip().lower()
        if not nome or not email_valido(email):
            resp = jsonify({"ok": False, "erro": "Informe nome e e-mail válidos."}); resp.status_code = 400
        elif not MP_ACCESS_TOKEN:
            resp = jsonify({"ok": False, "erro": "Checkout indisponível no momento."}); resp.status_code = 503
        else:
            preco = preco_atual()
            pedido = registrar_pedido_pendente(nome, email, preco=preco)
            base = os.environ.get("PUBLIC_BASE_URL", request.host_url.rstrip("/"))
            sucesso = os.environ.get("SUCCESS_URL", "https://pernas-leves-beleza-da-aurora.netlify.app/obrigado.html")
            payload = {
                "items": [{"title": "E-book Pernas Leves — Beleza da Aurora", "quantity": 1, "currency_id": "BRL", "unit_price": preco}],
                "payer": {"name": nome, "email": email},
                "external_reference": pedido["id"],
                "notification_url": base + "/webhook/mercado-pago",
                "back_urls": {"success": sucesso, "pending": sucesso, "failure": sucesso},
                "auto_return": "approved",
            }
            try:
                r = requests.post("https://api.mercadopago.com/checkout/preferences", headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}", "Content-Type": "application/json"}, json=payload, timeout=20)
                dados_mp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            except Exception:
                dados_mp, r = {}, None
            url = dados_mp.get("init_point") or dados_mp.get("sandbox_init_point")
            if not url:
                app.logger.error("Mercado Pago não criou preferência: status=%s", getattr(r, "status_code", "erro"))
                resp = jsonify({"ok": False, "erro": "Não foi possível abrir o pagamento. Tente novamente."}); resp.status_code = 502
            else:
                resp = jsonify({"ok": True, "checkout_url": url, "price_brl": preco})
    origem = request.headers.get("Origin", "")
    if origem.endswith(".netlify.app"):
        resp.headers["Access-Control-Allow-Origin"] = origem
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp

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
    origem = request.headers.get("Origin", "")
    if origem.endswith(".netlify.app") or origem in ("https://pernas-leves-beleza-da-aurora.netlify.app",):
        resp.headers["Access-Control-Allow-Origin"] = origem
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp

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


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "servico": "pernas-leves-webhook", "versao": "v7", "price_brl": preco_atual()}), 200


if __name__ == "__main__":
    # Porta por variável de ambiente (Render/Railway definem PORT).
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
