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
import hmac
import os
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# --- Configuração: tudo por variável de ambiente, nada fixo no código ---
MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN", "")  # Access Token do Mercado Pago (Robson)
MP_WEBHOOK_SECRET = os.environ.get("MP_WEBHOOK_SECRET", "")  # Chave secreta do webhook, se configurada
EBOOK_PATH = os.environ.get(
    "EBOOK_PATH",
    str(Path(__file__).parent.parent / "ebook-pernas-leves" / "pernas-leves-ebook.pdf"),
)
EBOOK_PRICE_BRL = float(os.environ.get("EBOOK_PRICE_BRL", "27"))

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
        return False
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


def enviar_ebook(destinatario: str, nome: str = "") -> bool:
    """Envia o PDF do e-book por e-mail. Devolve True se enviou."""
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
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls(context=context)
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)
    return True


@app.route("/webhook/mercado-pago", methods=["POST"])
def webhook_mercado_pago():
    """Endpoint que o Mercado Pago chama quando um pagamento muda de estado."""
    dados = request.get_json(silent=True) or {}
    # O Mercado Pago pode avisar por "data.id" (payment) ou por "id" + "topic".
    payment_id = str((dados.get("data") or {}).get("id") or dados.get("id") or "")
    topic = dados.get("type") or dados.get("topic") or ""
    if not payment_id:
        return jsonify({"ok": True, "motivo": "sem payment_id, ignorado"}), 200
    if topic and topic not in ("payment",):
        return jsonify({"ok": True, "motivo": f"topic {topic} ignorado"}), 200

    if not verificar_assinatura(request.data, request.headers.get("x-signature", "")):
        return jsonify({"ok": False, "erro": "assinatura inválida"}), 401

    pagamento = verificar_pagamento(payment_id)
    if not pagamento:
        return jsonify({"ok": False, "erro": "não foi possível confirmar o pagamento"}), 200

    status = pagamento.get("status")
    valor = float(pagamento.get("transaction_amount") or 0)
    email = (pagamento.get("payer") or {}).get("email", "")
    nome = (pagamento.get("payer") or {}).get("first_name", "")
    app.logger.info("Pagamento %s: status=%s valor=%s email=%s", payment_id, status, valor, email)

    # Só liberta o e-book com pagamento APROVADO e valor igual ao do e-book.
    if status != "approved":
        return jsonify({"ok": True, "motivo": f"status {status}, e-book não enviado"}), 200
    if valor < EBOOK_PRICE_BRL:
        app.logger.error("Valor %s abaixo de R$%s no pagamento %s", valor, EBOOK_PRICE_BRL, payment_id)
        return jsonify({"ok": True, "motivo": "valor abaixo do preço, e-book não enviado"}), 200
    if not email:
        app.logger.error("Pagamento %s aprovado sem e-mail do pagador", payment_id)
        return jsonify({"ok": True, "motivo": "sem e-mail, e-book não enviado"}), 200

    enviado = enviar_ebook(email, nome)
    return jsonify({"ok": enviado, "payment_id": payment_id}), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "servico": "pernas-leves-webhook"}), 200


if __name__ == "__main__":
    # Porta por variável de ambiente (Render/Railway definem PORT).
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
