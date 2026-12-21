"""
Client tipis ke KlikQRIS Pulse API (https://klikqris.com/api/pulse/...).

Dipanggil HANYA dari server (Flask). Kredensial dari environment variable
(config.py: KLIKQRIS_*). Base URL sandbox / live diatur lewat KLIKQRIS_API_URL.

order_id KlikQRIS = merchant_ref klaim (ZNM-.../ZNC-...), jadi webhook bisa
langsung cari klaimnya pakai merchant_ref.

Signature (create & webhook):
  hmac_sha256(id_merchant + "|" + order_id + "|" + int(total_amount), api_key)
"""

import hashlib
import hmac

import requests
from flask import current_app


class KlikQrisError(Exception):
    """Gagal bikin tagihan di KlikQRIS (kredensial salah, timeout, ditolak)."""


def is_configured() -> bool:
    cfg = current_app.config
    return bool(cfg.get("KLIKQRIS_API_KEY") and cfg.get("KLIKQRIS_ID_MERCHANT"))


def _headers() -> dict:
    cfg = current_app.config
    return {
        "Content-Type": "application/json",
        "x-api-key": cfg["KLIKQRIS_API_KEY"],
        "id_merchant": cfg["KLIKQRIS_ID_MERCHANT"],
    }


def expected_signature(order_id: str, total_amount) -> str:
    cfg = current_app.config
    msg = f"{cfg.get('KLIKQRIS_ID_MERCHANT', '')}|{order_id}|{int(total_amount or 0)}"
    return hmac.new(cfg.get("KLIKQRIS_API_KEY", "").encode(), msg.encode(), hashlib.sha256).hexdigest()


def create_transaction(order_id: str, amount: int, keterangan: str) -> dict:
    """POST /create. Return field `data` dari respons KlikQRIS."""
    cfg = current_app.config
    if not is_configured():
        raise KlikQrisError("KLIKQRIS_API_KEY / KLIKQRIS_ID_MERCHANT belum diisi")

    payload = {
        "order_id": order_id,
        "id_merchant": cfg["KLIKQRIS_ID_MERCHANT"],
        "amount": int(amount),
        "keterangan": (keterangan or "Pembayaran Zenime")[:180],
    }
    if cfg.get("KLIKQRIS_CALLBACK_URL"):
        payload["callback_url"] = cfg["KLIKQRIS_CALLBACK_URL"]

    url = cfg["KLIKQRIS_API_URL"].rstrip("/") + "/create"
    timeout = cfg.get("EDGE_FUNCTION_TIMEOUT_SECONDS", 12)
    try:
        response = requests.post(url, json=payload, headers=_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise KlikQrisError(f"Gagal konek ke KlikQRIS: {exc}") from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise KlikQrisError(f"Respons KlikQRIS bukan JSON (HTTP {response.status_code})") from exc

    if not body.get("status") or not isinstance(body.get("data"), dict):
        raise KlikQrisError(str(body.get("message") or "Gagal membuat tagihan KlikQRIS"))

    data = body["data"]
    # Pastikan respons asli dari KlikQRIS (signature cocok dengan kredensial kita).
    sig = str(data.get("signature") or "")
    if sig and not hmac.compare_digest(sig, expected_signature(data.get("order_id", ""), data.get("total_amount"))):
        raise KlikQrisError("Signature respons KlikQRIS tidak cocok")
    return data
