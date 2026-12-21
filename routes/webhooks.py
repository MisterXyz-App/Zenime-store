"""
Webhook receiver buat Aulaa -- dipindah dari Edge Function Supabase
(aulaa-webhook) ke sini supaya Aulaa nembak ke Flask/Vercel (jaringannya
lebih stabil daripada VPS self-host), baru Flask yang manggil balik ke
Supabase (lewat PostgREST, services/supabase_edge.py) buat baca & update
tabel premium_claims/coin_claims/donations.

CATATAN: kalau VPS Supabase-nya sendiri yang down total, update ke
database tetap akan gagal dari sini juga -- ini cuma menyelesaikan kasus
dimana Aulaa gagal connect ke VPS (misal firewall/koneksi masuk doang),
bukan downtime total VPS. Daftarkan URL berikut di Dashboard Aulaa >
Projects > Webhook: https://<domain-store-kamu>/webhooks/aulaa

Payload Aulaa flat (order_id, amount, currency, country_code, status,
payment_method, formatted_amount, paid_at) -- order_id (=merchant_ref kita)
jadi kunci utama, gak ada trx_id terpisah.
"""

import hashlib
import hmac
import json
import logging

from flask import Blueprint, current_app, jsonify, request

from services import supabase_edge as edge

logger = logging.getLogger(__name__)

webhook_bp = Blueprint("webhook", __name__)


def _verify_signature(raw_body: bytes, signature: str) -> bool:
    secret = current_app.config.get("AULAA_WEBHOOK_SECRET", "")
    if not secret:
        logger.error("AULAA_WEBHOOK_SECRET belum di-set, menolak semua webhook Aulaa")
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    # compare_digest -- constant-time, sama kayak timingSafeEqual versi Edge Function.
    return hmac.compare_digest(signature or "", expected)


def _resolve_product_type(merchant_ref: str) -> str | None:
    """Cari order_id (=merchant_ref) ini punya transaksi premium, coin, atau donasi."""
    if edge.rest_select_one("premium_claims", {"merchant_ref": merchant_ref}):
        return "premium"
    if edge.rest_select_one("coin_claims", {"merchant_ref": merchant_ref}):
        return "coin"
    if edge.rest_select_one("donations", {"merchant_ref": merchant_ref}):
        return "donation"
    # Koin Pancing (Zenime Town, merchant_ref "ZTC-...") -- dicek PALING AKHIR
    # supaya alur premium/coin/donasi di atas tidak berubah sama sekali.
    if edge.rest_select_one("town_coin_claims", {"merchant_ref": merchant_ref}):
        return "towncoin"
    return None


_TABLE_BY_PRODUCT_TYPE = {
    "coin": "coin_claims",
    "donation": "donations",
    "towncoin": "town_coin_claims",
}

_PAID_RPC_BY_PRODUCT_TYPE = {
    "coin": "mark_coin_claim_paid",
    "donation": "mark_donation_paid",
    "towncoin": "town_coin_claim_paid",
}


def _paid_payload(product_type: str, merchant_ref: str, trx_id: str) -> dict:
    """town_coin_claim_paid cuma punya 1 parameter (p_merchant_ref); RPC lain tetap 2 parameter seperti sebelumnya."""
    if product_type == "towncoin":
        return {"p_merchant_ref": merchant_ref}
    return {"p_merchant_ref": merchant_ref, "p_trx_id": trx_id}


@webhook_bp.route("/webhooks/aulaa", methods=["POST"])
def aulaa_webhook():
    # WAJIB baca body sebagai raw bytes dulu -- signature dihitung dari raw bytes,
    # bukan dari hasil re-serialize request.get_json().
    raw_body = request.get_data()
    signature = request.headers.get("x-webhook-signature", "")

    if not _verify_signature(raw_body, signature):
        return jsonify({"received": False, "error": "Invalid signature"}), 401

    try:
        data = json.loads(raw_body)
    except ValueError:
        return jsonify({"received": False, "error": "Invalid JSON"}), 400

    merchant_ref = data.get("order_id")
    status_text = str(data.get("status", "")).strip().lower()
    logger.info("aulaa webhook payload diterima: %s", data)

    try:
        product_type = _resolve_product_type(merchant_ref)
    except edge.UpstreamError as exc:
        return jsonify({"received": False, "error": str(exc)}), 500

    if not product_type:
        logger.info(
            "order_id tidak ditemukan di premium_claims, coin_claims, maupun donations: %s", merchant_ref
        )
        return jsonify({"received": False, "error": "order_id tidak dikenal"}), 404

    table = _TABLE_BY_PRODUCT_TYPE.get(product_type, "premium_claims")

    try:
        if status_text == "paid":
            # Idempotent di sisi RPC -- aman dipanggil dobel kalau Aulaa retry
            # webhook buat trx yang sama (sampai 4x total: awal + 3 retry).
            rpc_name = _PAID_RPC_BY_PRODUCT_TYPE.get(product_type, "mark_premium_claim_paid")
            edge.rest_rpc(rpc_name, _paid_payload(product_type, merchant_ref, merchant_ref))

        elif status_text in ("expired", "cancelled", "failed"):
            # jangan overwrite kalau row udah "paid" duluan
            edge.rest_update(table, {"merchant_ref": merchant_ref, "status": "pending"}, {"status": "expired"})

        elif status_text == "refunded":
            # beda dari expired/cancelled/failed -- refund cuma kejadian SETELAH
            # transaksi udah "paid", jadi gak dibatasi status=pending kayak di atas
            edge.rest_update(table, {"merchant_ref": merchant_ref}, {"status": "refunded"})

        elif status_text == "pending":
            pass

        else:
            logger.info("status webhook tidak dikenal: %s", status_text)
            return jsonify({"received": False, "error": "Unrecognized status"}), 400

    except edge.UpstreamError as exc:
        return jsonify({"received": False, "error": str(exc)}), 500

    return jsonify({"received": True})


# ---------------------------------------------------------------------------
# QRIS Dayy (paygate pribadi)
#
# Paygate (Edge Function "paygate" di project Supabase terpisah) nembak ke
# sini begitu notif uang masuk cocok dengan tagihan. Body ditandatangani
# HMAC-SHA256 pakai PAYGATE_CALLBACK_SECRET di header x-paygate-signature.
#
# Payload: { event: "payment.paid", id, ref, base_amount, unique_code,
#            final_amount, paid_at, metadata }
# "ref" = merchant_ref klaim (ZNM-.../ZNC-...), diisi dayy-create-invoice.
# Daftarkan URL ini sebagai DAYY_CALLBACK_URL di .env VPS:
#   https://<domain-store-kamu>/webhooks/dayy
# ---------------------------------------------------------------------------

def _verify_paygate_signature(raw_body: bytes, signature: str) -> bool:
    secret = current_app.config.get("PAYGATE_CALLBACK_SECRET", "")
    if not secret:
        logger.error("PAYGATE_CALLBACK_SECRET belum di-set, menolak semua callback paygate")
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature or "", expected)


@webhook_bp.route("/webhooks/dayy", methods=["POST"])
def dayy_webhook():
    raw_body = request.get_data()
    if not _verify_paygate_signature(raw_body, request.headers.get("x-paygate-signature", "")):
        return jsonify({"received": False, "error": "Invalid signature"}), 401

    try:
        data = json.loads(raw_body)
    except ValueError:
        return jsonify({"received": False, "error": "Invalid JSON"}), 400

    logger.info("paygate callback diterima: %s", data)

    if data.get("event") != "payment.paid":
        return jsonify({"received": True, "ignored": data.get("event")})

    merchant_ref = str(data.get("ref") or "").strip()
    if not merchant_ref:
        return jsonify({"received": False, "error": "ref kosong"}), 400

    try:
        product_type = _resolve_product_type(merchant_ref)
    except edge.UpstreamError as exc:
        return jsonify({"received": False, "error": str(exc)}), 500

    if not product_type:
        logger.info("ref paygate tidak ditemukan di tabel klaim: %s", merchant_ref)
        return jsonify({"received": False, "error": "ref tidak dikenal"}), 404

    rpc_name = _PAID_RPC_BY_PRODUCT_TYPE.get(product_type, "mark_premium_claim_paid")
    try:
        # Idempotent di sisi RPC -- aman kalau paygate kirim ulang (callback-retry).
        edge.rest_rpc(rpc_name, _paid_payload(product_type, merchant_ref, str(data.get("id") or merchant_ref)))
    except edge.UpstreamError as exc:
        return jsonify({"received": False, "error": str(exc)}), 500

    return jsonify({"received": True})


# ---------------------------------------------------------------------------
# KlikQRIS Pulse
#
# Signature di body = hmac_sha256(id_merchant|order_id|int(total_amount),
# api_key). order_id = merchant_ref klaim, jadi pakai _resolve_product_type
# yang sama dengan Aulaa.
# ---------------------------------------------------------------------------

@webhook_bp.route("/webhooks/klikqris", methods=["POST"])
def klikqris_webhook():
    from services import klikqris

    if not klikqris.is_configured():
        return jsonify(ok=False, error="klikqris belum dikonfigurasi"), 401

    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    expected = klikqris.expected_signature(order_id, data.get("total_amount"))
    if not order_id or not hmac.compare_digest(expected, str(data.get("signature", ""))):
        return jsonify(ok=False, error="invalid signature"), 401

    logger.info("klikqris webhook diterima: %s", data)
    status_text = str(data.get("status") or "").strip().upper()

    try:
        product_type = _resolve_product_type(order_id)
    except edge.UpstreamError as exc:
        return jsonify(ok=False, error=str(exc)), 500

    if not product_type:
        # Bukan klaim dari store ini (mis. transaksi tes manual) -- balas 200 biar gak di-retry.
        logger.info("order_id KlikQRIS tidak dikenal: %s", order_id)
        return jsonify(ok=True, ignored="unknown order_id")

    table = _TABLE_BY_PRODUCT_TYPE.get(product_type, "premium_claims")

    try:
        if status_text == "PAID":
            claim = edge.rest_select_one(table, {"merchant_ref": order_id}, select="id,amount")
            claim_amount = int((claim or {}).get("amount") or 0)
            paid_total = int(data.get("total_amount") or 0)
            paid_base = int(data.get("amount") or 0)
            if claim_amount not in (paid_total, paid_base):
                logger.error(
                    "nominal KlikQRIS tidak cocok order=%s klaim=%s total=%s amount=%s",
                    order_id, claim_amount, paid_total, paid_base,
                )
                return jsonify(ok=False, error="amount mismatch"), 400

            # Idempotent di sisi RPC -- aman kalau KlikQRIS kirim ulang.
            rpc_name = _PAID_RPC_BY_PRODUCT_TYPE.get(product_type, "mark_premium_claim_paid")
            trx_id = str(data.get("reference_no") or order_id)
            edge.rest_rpc(rpc_name, _paid_payload(product_type, order_id, trx_id))

        elif status_text in ("EXPIRED", "FAILED"):
            edge.rest_update(table, {"merchant_ref": order_id, "status": "pending"}, {"status": "expired"})

    except edge.UpstreamError as exc:
        return jsonify(ok=False, error=str(exc)), 500

    return jsonify(ok=True), 200


@webhook_bp.route("/buatqris-verify-500dd44cd1313b3d485e9668aa05ffd1.txt")
def buatqris_verify():
    from flask import Response
    return Response("", mimetype="text/plain")


# ---------------------------------------------------------------------------
# BuatQris
#
# Header X-BuatQris-Signature = "sha256=" + HMAC-SHA256(raw body, signing
# secret). Klaim dicari lewat kolom trx_id (= transaction_id BuatQris, diisi
# services/supabase_edge.py create_buatqris_invoice).
# ---------------------------------------------------------------------------

_BUATQRIS_TABLES = (("premium_claims", "premium"), ("coin_claims", "coin"))


def _find_buatqris_claim(transaction_id: str):
    for table, product_type in _BUATQRIS_TABLES:
        row = edge.rest_select_one(
            table, {"trx_id": transaction_id}, select="id,merchant_ref,amount,status"
        )
        if row:
            return table, product_type, row
    return None, None, None


@webhook_bp.route("/webhooks/buatqris", methods=["POST"])
def buatqris_webhook():
    secret = current_app.config.get("BUATQRIS_SIGNING_SECRET", "")
    raw_body = request.get_data()
    calc = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    sig = request.headers.get("X-BuatQris-Signature", "")

    if not secret or not hmac.compare_digest(calc, sig):
        return jsonify(ok=False, error="invalid signature"), 401

    try:
        data = json.loads(raw_body)
    except ValueError:
        return jsonify(ok=False, error="invalid json"), 400

    logger.info("buatqris webhook diterima: %s", data)
    event = str(data.get("event") or "")
    transaction_id = str(data.get("transaction_id") or "").strip()

    if not event.startswith("payment.") or not transaction_id:
        return jsonify(ok=True, ignored=event or "no event")

    # Transaksi sandbox gak boleh ngredit beneran, kecuali lagi mode tes.
    if data.get("is_test") and not current_app.config.get("BUATQRIS_TEST_MODE"):
        logger.info("webhook sandbox diabaikan (BUATQRIS_TEST_MODE mati): %s", transaction_id)
        return jsonify(ok=True, ignored="sandbox")

    try:
        table, product_type, claim = _find_buatqris_claim(transaction_id)
    except edge.UpstreamError as exc:
        return jsonify(ok=False, error=str(exc)), 500

    if not claim:
        # Bukan transaksi dari store ini (mis. tes manual) -- balas 200 biar gak di-retry.
        logger.info("transaction_id BuatQris tidak dikenal: %s", transaction_id)
        return jsonify(ok=True, ignored="unknown transaction")

    try:
        if event == "payment.success":
            claim_amount = int(claim.get("amount") or 0)
            paid_total = int(data.get("total_amount") or 0)
            paid_base = int(data.get("amount") or 0)
            # amount klaim = total_amount (kalau update amount berhasil) atau
            # nominal dasar (kalau fallback tanpa amount).
            if claim_amount not in (paid_total, paid_base):
                logger.error(
                    "nominal BuatQris tidak cocok trx=%s klaim=%s total=%s amount=%s",
                    transaction_id, claim_amount, paid_total, paid_base,
                )
                return jsonify(ok=False, error="amount mismatch"), 400

            # Idempotent di sisi RPC -- aman kalau BuatQris kirim ulang.
            rpc_name = _PAID_RPC_BY_PRODUCT_TYPE.get(product_type, "mark_premium_claim_paid")
            edge.rest_rpc(rpc_name, _paid_payload(product_type, claim["merchant_ref"], transaction_id))

        elif event in ("payment.expired", "payment.failed"):
            edge.rest_update(table, {"id": claim["id"], "status": "pending"}, {"status": "expired"})

    except edge.UpstreamError as exc:
        return jsonify(ok=False, error=str(exc)), 500

    return jsonify(ok=True), 200
