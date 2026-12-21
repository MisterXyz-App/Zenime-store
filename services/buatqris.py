"""
Client tipis ke Open API BuatQris (https://api.buatqris.site).

Dipanggil HANYA dari server (Flask) -- secret_token tidak pernah dikirim ke
browser/app. Semua kredensial dibaca dari environment variable (lihat
config.py: BUATQRIS_*).

Alur dipakai oleh services/supabase_edge.py create_buatqris_invoice():
  1. klaim dibuat lewat RPC create_premium_claim / create_coin_claim
  2. create_qris() bikin tagihan QRIS di BuatQris
  3. transaction_id BuatQris disimpan di kolom trx_id klaim
  4. webhook /webhooks/buatqris (event payment.success) cocokkan trx_id
     lalu panggil mark_premium_claim_paid / mark_coin_claim_paid
"""

import logging

import requests
from flask import current_app

logger = logging.getLogger(__name__)


class BuatQrisError(Exception):
    """Gagal bikin tagihan di BuatQris (kredensial salah, timeout, ditolak)."""


def is_configured() -> bool:
    cfg = current_app.config
    return bool(cfg.get("BUATQRIS_ACCOUNT_ID") and cfg.get("BUATQRIS_SECRET_TOKEN"))


def create_qris(amount: int, description: str) -> dict:
    """Panggil action=api_create_qris. Return field `data` dari respons BuatQris."""
    cfg = current_app.config
    if not is_configured():
        raise BuatQrisError("BUATQRIS_ACCOUNT_ID / BUATQRIS_SECRET_TOKEN belum diisi")

    form = {
        "action": "api_create_qris",
        "account_id": cfg["BUATQRIS_ACCOUNT_ID"],
        "secret_token": cfg["BUATQRIS_SECRET_TOKEN"],
        "amount": str(int(amount)),
        "description": (description or "Pembayaran Zenime")[:100],
        "fee_by": "user",
        "app_name": "zenime-store",
    }
    callback_url = cfg.get("BUATQRIS_CALLBACK_URL")
    if callback_url:
        form["callback_url"] = callback_url
    if cfg.get("BUATQRIS_TEST_MODE"):
        form["test"] = "1"

    timeout = cfg.get("EDGE_FUNCTION_TIMEOUT_SECONDS", 12)
    try:
        response = requests.post(cfg["BUATQRIS_API_URL"], data=form, timeout=timeout)
    except requests.RequestException as exc:
        raise BuatQrisError(f"Gagal konek ke BuatQris: {exc}") from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise BuatQrisError(f"Respons BuatQris bukan JSON (HTTP {response.status_code})") from exc

    # Patokan sukses = field success, bukan cuma HTTP 200 (lihat dokumentasi).
    if not body.get("success") or not isinstance(body.get("data"), dict):
        raise BuatQrisError(str(body.get("message") or "Gagal membuat tagihan BuatQris"))

    data = body["data"]
    if not data.get("transaction_id"):
        raise BuatQrisError("Respons BuatQris tanpa transaction_id")
    return data
