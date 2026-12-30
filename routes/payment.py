import base64
import re
import threading
import time
from functools import wraps

from flask import Blueprint, current_app, jsonify, request, url_for

from services import firebase_remote_config as remote_config
from services import supabase_edge as edge

payment_bp = Blueprint("payment", __name__)

ZENIME_CODE_PATTERN = re.compile(r"^ZN-[A-Z0-9]{6}$")

# Batas ukuran file bukti transfer yang diterima (base64 di JSON body, ~5MB
# cukup buat screenshot/foto transfer biasa tanpa bikin request kegedean).
MAX_PROOF_BASE64_CHARS = 7_000_000


# ---------------------------------------------------------------------------
# Rate-limit sederhana per-IP (anti spam order & spam upload). Disimpan di
# memori proses; cukup untuk storefront kecil. Kalau di-scale multi-instance,
# pindah ke Redis.
# ---------------------------------------------------------------------------
_rl_lock = threading.Lock()
_rl_hits: dict[str, list[float]] = {}


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _rate_limited(bucket: str, max_hits: int, window_sec: int) -> bool:
    """True kalau IP ini sudah melebihi max_hits dalam window_sec untuk bucket."""
    key = f"{bucket}:{_client_ip()}"
    now = time.time()
    with _rl_lock:
        hits = [t for t in _rl_hits.get(key, []) if now - t < window_sec]
        if len(hits) >= max_hits:
            _rl_hits[key] = hits
            return True
        hits.append(now)
        _rl_hits[key] = hits
        if len(_rl_hits) > 10000:
            _rl_hits.clear()
    return False


# Magic bytes gambar yang diizinkan untuk bukti transfer (anti upload SVG/HTML/
# script/.php). Cek byte awal file hasil decode base64.
def _is_allowed_image(raw: bytes) -> bool:
    if len(raw) < 12:
        return False
    if raw[:3] == b"\xff\xd8\xff":            # JPEG
        return True
    if raw[:8] == b"\x89PNG\r\n\x1a\n":        # PNG
        return True
    if raw[:6] in (b"GIF87a", b"GIF89a"):       # GIF
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":  # WEBP
        return True
    return False


# Daftar kode pembayaran yang di-expose ke storefront.
#
# CUMA AULAA yang aktif -- semua metode Sakurupiah (QRIS, e-wallet, VA,
# retail) DAN Pakasir DIKELUARIN dari daftar ini, biar checkout otomatis
# nggak bisa milih metode itu lagi. Kalaupun ada request lama yang masih
# ngirim kode Sakurupiah/Pakasir, bakal ditolak duluan di validasi
# VALID_METHOD_CODES di bawah karena kodenya udah nggak ada lagi di daftar ini.
#
# Mau balikin Sakurupiah lagi nanti? Tinggal un-comment daftar lama yang
# disimpan di bagian bawah (SAKURUPIAH_METHODS_DISABLED) dan gabung lagi ke
# PAYMENT_METHODS.
PAYMENT_METHODS = [
    {"code": "QRIS_AULAA", "label": "QRIS", "group": "QRIS", "note": "Powered by Aulaa"},
    {"code": "QRIS_BUATQRIS", "label": "QRIS BuatQris", "group": "QRIS", "note": "Powered by BuatQris"},
    {"code": "QRIS_KLIKQRIS", "label": "QRIS KlikQRIS", "group": "QRIS", "note": "Powered by KlikQRIS"},
]

# Metode yang disembunyikan dari daftar storefront sampai env BUATQRIS_SHOW=1,
# tapi tetap diterima /payment/create (buat tes lewat request langsung).
HIDDEN_UNLESS_FLAG = {"QRIS_BUATQRIS": "BUATQRIS_SHOW", "QRIS_KLIKQRIS": "KLIKQRIS_SHOW"}

# Saklar Remote Config per metode (lihat services/firebase_remote_config.py).
METHOD_TOGGLE = {
    "QRIS_AULAA": "aulaa",
    "QRIS_DAYY": "dayy",
    "QRIS_BUATQRIS": "buatqris",
    "QRIS_KLIKQRIS": "klikqris",
}


def _maintenance_codes() -> list[str]:
    return [
        m["code"] for m in PAYMENT_METHODS
        if m["code"] in METHOD_TOGGLE
        and remote_config.is_payment_maintenance(METHOD_TOGGLE[m["code"]])
    ]


def _enabled_methods() -> list[dict]:
    maintenance = set(_maintenance_codes())
    return [
        m for m in PAYMENT_METHODS
        if m["code"] not in maintenance
        and remote_config.is_payment_enabled(METHOD_TOGGLE.get(m["code"], "auto"))
        and (m["code"] not in HIDDEN_UNLESS_FLAG
             or current_app.config.get(HIDDEN_UNLESS_FLAG[m["code"]]))
    ]


def _route_gateway(method: str) -> str:
    """Env QRIS_GATEWAY mengalihkan semua request QRIS Aulaa (termasuk dari app
    yang kodenya masih kirim QRIS_AULAA) ke gateway lain -- tanpa update app.
      buatqris -> BuatQris, klikqris -> KlikQRIS, kosong/aulaa -> Aulaa."""
    if method == "QRIS_AULAA":
        target = {"buatqris": "QRIS_BUATQRIS", "klikqris": "QRIS_KLIKQRIS"}.get(
            current_app.config.get("QRIS_GATEWAY", "")
        )
        if target:
            return target
    return method


def _method_maintenance_response():
    return jsonify({
        "ok": False,
        "field": "method",
        "code": "payment_maintenance",
        "message": "Metode QRIS ini sedang maintenance. Pilih metode QRIS lain.",
    }), 403


def _method_disabled_response():
    return jsonify({
        "ok": False,
        "field": "method",
        "code": "payment_disabled",
        "message": "Metode pembayaran ini sedang tidak tersedia. Pilih metode lain.",
    }), 403

# Disimpan buat referensi / gampang diaktifin lagi nanti -- TIDAK dipakai
# selama list ini nggak digabung ke PAYMENT_METHODS di atas.
SAKURUPIAH_METHODS_DISABLED = [
    {"code": "QRIS", "label": "QRIS", "group": "QRIS", "note": "Semua e-wallet & m-banking"},
    {"code": "GOPAY", "label": "GoPay", "group": "E-Wallet"},
    {"code": "DANA", "label": "DANA", "group": "E-Wallet"},
    {"code": "ShopeePay", "label": "ShopeePay", "group": "E-Wallet"},
    {"code": "BCAVA", "label": "BCA Virtual Account", "group": "Virtual Account"},
    {"code": "BRIVA", "label": "BRI Virtual Account", "group": "Virtual Account"},
    {"code": "BNCVA", "label": "BNC Virtual Account", "group": "Virtual Account"},
    {"code": "SINARMAS", "label": "Sinarmas Virtual Account", "group": "Virtual Account"},
    {"code": "DANAMON", "label": "Danamon Virtual Account", "group": "Virtual Account"},
    {"code": "MUAMALAT", "label": "Muamalat Virtual Account", "group": "Virtual Account"},
    {"code": "BSIVA", "label": "BSI Virtual Account", "group": "Virtual Account"},
    {"code": "OCBC", "label": "OCBC Virtual Account", "group": "Virtual Account"},
    {"code": "BAGVA", "label": "BAG Virtual Account", "group": "Virtual Account"},
    {"code": "ALFAMART", "label": "Alfamart", "group": "Retail"},
    {"code": "INDOMARET", "label": "Indomaret", "group": "Retail"},
]
VALID_METHOD_CODES = {m["code"] for m in PAYMENT_METHODS}
METHOD_LABELS = {m["code"]: m["label"] for m in PAYMENT_METHODS}


PAYMENT_DISABLED_MESSAGES = {
    "auto": "Pembayaran otomatis (QRIS) sedang tidak tersedia. Silakan coba lagi nanti.",
    "manual": "Pembayaran transfer manual sedang tidak tersedia. Silakan coba lagi nanti.",
}


def require_payment_enabled(kind):
    """Tolak request (403) kalau metode `kind` lagi dimatikan lewat Remote
    Config. Dipasang DI BAWAH @payment_bp.route supaya route tetap terdaftar."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not remote_config.is_payment_enabled(kind):
                return jsonify({
                    "ok": False,
                    "code": "payment_disabled",
                    "message": PAYMENT_DISABLED_MESSAGES[kind],
                }), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator


@payment_bp.route("/api/payment-options", methods=["GET"])
def payment_options():
    response = jsonify({"ok": True, **remote_config.payment_options()})
    response.headers["Cache-Control"] = "no-store"
    return response


@payment_bp.route("/api/packages", methods=["GET"])
def list_packages():
    try:
        packages = edge.list_packages()
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memuat daftar paket. Coba lagi."}), 502

    return jsonify({"ok": True, "packages": packages})


@payment_bp.route("/api/coin-packages", methods=["GET"])
def list_coin_packages():
    try:
        packages = edge.list_coin_packages()
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memuat daftar paket ZCoin. Coba lagi."}), 502

    return jsonify({"ok": True, "packages": packages})


@payment_bp.route("/api/payment-methods", methods=["GET"])
def list_payment_methods():
    response = jsonify({"ok": True, "methods": _enabled_methods(), "maintenance": _maintenance_codes()})
    response.headers["Cache-Control"] = "no-store"
    return response


@payment_bp.route("/payment/create", methods=["POST"])
@require_payment_enabled("auto")
def create_payment():
    if _rate_limited("pay_create", max_hits=8, window_sec=60):
        return jsonify({"ok": False, "message": "Terlalu banyak percobaan. Coba lagi sebentar."}), 429
    body = request.get_json(silent=True) or {}

    zenime_code = str(body.get("zenime_code", "")).strip().upper()
    package_id = str(body.get("package_id", "")).strip()
    method = str(body.get("method", "QRIS")).strip()

    # --- Validasi server-side: JANGAN percaya input mentah dari client -----
    if not zenime_code or not ZENIME_CODE_PATTERN.match(zenime_code):
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Format kode akun tidak valid. Contoh: ZN-A1B2C3",
        }), 400

    if not package_id:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Pilih salah satu paket premium terlebih dahulu.",
        }), 400

    if method not in VALID_METHOD_CODES:
        return jsonify({
            "ok": False,
            "field": "method",
            "message": "Pilih metode pembayaran yang tersedia.",
        }), 400

    # App versi baru mengirim "gateway" (pilihan user) -> hormati pilihannya.
    # Request lama / web (tanpa "gateway") tetap dialihkan lewat env QRIS_GATEWAY.
    if not str(body.get("gateway", "")).strip():
        method = _route_gateway(method)

    if not remote_config.is_payment_enabled(METHOD_TOGGLE.get(method, "auto")):
        return _method_disabled_response()

    if method in _maintenance_codes():
        return _method_maintenance_response()

    try:
        invoice = edge.create_invoice(zenime_code, package_id, method)
    except edge.AccountNotFoundError:
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Kode akun tidak ditemukan. Periksa lagi di Profil app Zenime.",
        }), 404
    except edge.InvalidPackageError:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Paket yang dipilih tidak valid. Muat ulang halaman.",
        }), 400
    except edge.UpstreamError:
        return jsonify({
            "ok": False,
            "message": "Gagal membuat pembayaran saat ini. Coba beberapa saat lagi.",
        }), 502

    reference_id = invoice.get("reference_id")
    if not reference_id:
        return jsonify({
            "ok": False,
            "message": "Pembayaran gagal dibuat. Coba beberapa saat lagi.",
        }), 502

    return jsonify({
        "ok": True,
        "reference_id": reference_id,
        # "metode" cuma buat label tampilan di halaman /pembayaran (non-otoritatif,
        # channel yang benar-benar dipakai sudah ditentukan di request ke Sakurupiah).
        "redirect_url": url_for("main.pembayaran", reference_id=reference_id, metode=method),
    })


@payment_bp.route("/api/payment/status/<reference_id>", methods=["GET"])
def check_status(reference_id):
    try:
        data = edge.check_status(reference_id)
    except edge.InvoiceNotFoundError:
        return jsonify({"ok": False, "message": "Transaksi tidak ditemukan."}), 404
    except edge.UpstreamError:
        # Untuk polling, jangan matikan status "waiting" di client hanya karena
        # satu request gagal — cukup balas 502 dan biarkan JS coba lagi di siklus berikutnya.
        return jsonify({"ok": False, "message": "Gagal memeriksa status."}), 502

    return jsonify({
        "ok": True,
        "reference_id": data.get("reference_id", reference_id),
        "status": data.get("status", "pending"),
    })


@payment_bp.route("/api/payment/detail/<reference_id>", methods=["GET"])
def payment_detail(reference_id):
    """Detail tagihan dalam bentuk JSON (untuk halaman bayar di dalam app).

    Isinya SAMA dengan yang sudah ditampilkan halaman publik
    /pembayaran/<reference_id> (QR / link checkout Aulaa, nominal, status),
    jadi tidak membuka data baru. Juga dipakai untuk klaim manual (tabel sama).
    """
    try:
        data = edge.check_status(reference_id)
    except edge.InvoiceNotFoundError:
        return jsonify({"ok": False, "message": "Transaksi tidak ditemukan."}), 404
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memuat detail pembayaran."}), 502

    response = jsonify({
        "ok": True,
        "reference_id": data.get("reference_id", reference_id),
        "status": (data.get("status") or "pending").lower(),
        "amount": data.get("amount", 0),
        "package_label": data.get("package_label"),
        "qr_image": data.get("qr_image"),
        "checkout_url": data.get("checkout_url"),
        "created_at": data.get("created_at"),
        "expires_at": data.get("expires_at"),
        "manual_qris_url": url_for("static", filename="img/qris-manual.png", _external=True),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# ZCoin — top up (pola sama persis dengan checkout Premium di atas)
# ---------------------------------------------------------------------------

@payment_bp.route("/coin-payment/create", methods=["POST"])
@require_payment_enabled("auto")
def create_coin_payment():
    body = request.get_json(silent=True) or {}

    zenime_code = str(body.get("zenime_code", "")).strip().upper()
    package_id = str(body.get("package_id", "")).strip()
    method = str(body.get("method", "QRIS")).strip()

    if not zenime_code or not ZENIME_CODE_PATTERN.match(zenime_code):
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Format kode akun tidak valid. Contoh: ZN-A1B2C3",
        }), 400

    if not package_id:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Pilih salah satu paket ZCoin terlebih dahulu.",
        }), 400

    if method not in VALID_METHOD_CODES:
        return jsonify({
            "ok": False,
            "field": "method",
            "message": "Pilih metode pembayaran yang tersedia.",
        }), 400

    # App versi baru mengirim "gateway" (pilihan user) -> hormati pilihannya.
    # Request lama / web (tanpa "gateway") tetap dialihkan lewat env QRIS_GATEWAY.
    if not str(body.get("gateway", "")).strip():
        method = _route_gateway(method)

    if not remote_config.is_payment_enabled(METHOD_TOGGLE.get(method, "auto")):
        return _method_disabled_response()

    if method in _maintenance_codes():
        return _method_maintenance_response()

    try:
        invoice = edge.create_coin_invoice(zenime_code, package_id, method)
    except edge.AccountNotFoundError:
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Kode akun tidak ditemukan. Periksa lagi di Profil app Zenime.",
        }), 404
    except edge.InvalidPackageError:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Paket ZCoin yang dipilih tidak valid. Muat ulang halaman.",
        }), 400
    except edge.UpstreamError:
        return jsonify({
            "ok": False,
            "message": "Gagal membuat pembayaran saat ini. Coba beberapa saat lagi.",
        }), 502

    reference_id = invoice.get("reference_id")
    if not reference_id:
        return jsonify({
            "ok": False,
            "message": "Pembayaran gagal dibuat. Coba beberapa saat lagi.",
        }), 502

    return jsonify({
        "ok": True,
        "reference_id": reference_id,
        "redirect_url": url_for("main.coin_pembayaran", reference_id=reference_id, metode=method),
    })


@payment_bp.route("/api/coin-payment/status/<reference_id>", methods=["GET"])
def check_coin_payment_status(reference_id):
    try:
        data = edge.check_coin_status(reference_id)
    except edge.InvoiceNotFoundError:
        return jsonify({"ok": False, "message": "Transaksi tidak ditemukan."}), 404
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memeriksa status."}), 502

    return jsonify({
        "ok": True,
        "reference_id": data.get("reference_id", reference_id),
        "status": data.get("status", "pending"),
    })


@payment_bp.route("/api/coin-payment/detail/<reference_id>", methods=["GET"])
def coin_payment_detail(reference_id):
    """Detail tagihan ZCoin dalam bentuk JSON (untuk halaman bayar di dalam app).
    Sama dengan /api/payment/detail, tapi baca tabel coin_claims."""
    try:
        data = edge.check_coin_status(reference_id)
    except edge.InvoiceNotFoundError:
        return jsonify({"ok": False, "message": "Transaksi tidak ditemukan."}), 404
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memuat detail pembayaran."}), 502

    response = jsonify({
        "ok": True,
        "reference_id": data.get("reference_id", reference_id),
        "status": (data.get("status") or "pending").lower(),
        "amount": data.get("amount", 0),
        "package_label": data.get("package_label"),
        "coin_amount": data.get("coin_amount"),
        "qr_image": data.get("qr_image"),
        "checkout_url": data.get("checkout_url"),
        "created_at": data.get("created_at"),
        "expires_at": data.get("expires_at"),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# Pembayaran manual (QRIS pribadi) — untuk pembeli luar negeri yang QRIS
# Sakurupiah-nya tidak kebaca e-wallet/bank mereka. Verifikasi dilakukan
# manual oleh admin, bukan otomatis lewat webhook.
# ---------------------------------------------------------------------------

@payment_bp.route("/api/manual-payment/create", methods=["POST"])
@require_payment_enabled("manual")
def create_manual_payment():
    body = request.get_json(silent=True) or {}

    zenime_code = str(body.get("zenime_code", "")).strip().upper()
    package_id = str(body.get("package_id", "")).strip()

    if not zenime_code or not ZENIME_CODE_PATTERN.match(zenime_code):
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Format kode akun tidak valid. Contoh: ZN-A1B2C3",
        }), 400

    if not package_id:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Pilih salah satu paket premium terlebih dahulu.",
        }), 400

    try:
        claim = edge.create_manual_claim(zenime_code, package_id)
    except edge.AccountNotFoundError:
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Kode akun tidak ditemukan. Periksa lagi di Profil app Zenime.",
        }), 404
    except edge.InvalidPackageError:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Paket yang dipilih tidak valid. Muat ulang halaman.",
        }), 400
    except edge.ClaimRejectedError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 429
    except edge.UpstreamError:
        return jsonify({
            "ok": False,
            "message": "Gagal membuat klaim pembayaran manual. Coba beberapa saat lagi.",
        }), 502

    claim_id = claim.get("claim_id")
    if not claim_id:
        return jsonify({
            "ok": False,
            "message": "Klaim gagal dibuat. Coba beberapa saat lagi.",
        }), 502

    return jsonify({
        "ok": True,
        "claim_id": claim_id,
        "redirect_url": url_for("main.bayar_manual_detail", claim_id=claim_id),
    })


@payment_bp.route("/api/manual-payment/upload-proof", methods=["POST"])
def upload_manual_proof():
    body = request.get_json(silent=True) or {}

    claim_id = str(body.get("claim_id", "")).strip()
    proof_base64 = str(body.get("proof_base64", ""))
    proof_filename = str(body.get("proof_filename", "bukti.jpg")).strip() or "bukti.jpg"

    if not claim_id:
        return jsonify({"ok": False, "message": "Klaim tidak ditemukan."}), 400

    if not proof_base64:
        return jsonify({
            "ok": False,
            "field": "proof",
            "message": "Upload screenshot/foto bukti transfer terlebih dahulu.",
        }), 400

    if len(proof_base64) > MAX_PROOF_BASE64_CHARS:
        return jsonify({
            "ok": False,
            "field": "proof",
            "message": "Ukuran file terlalu besar. Gunakan screenshot di bawah 5MB.",
        }), 400

    if _rate_limited("upload_proof", max_hits=10, window_sec=60):
        return jsonify({"ok": False, "message": "Terlalu banyak upload. Coba lagi sebentar."}), 429

    try:
        raw = base64.b64decode(proof_base64, validate=True)
    except Exception:
        return jsonify({
            "ok": False,
            "field": "proof",
            "message": "File bukti tidak valid. Coba upload ulang.",
        }), 400

    # Wajib benar-benar gambar (cek magic bytes), bukan SVG/HTML/script/.php.
    if not _is_allowed_image(raw):
        return jsonify({
            "ok": False,
            "field": "proof",
            "message": "File harus berupa gambar (JPG, PNG, WEBP, atau GIF).",
        }), 400

    # Paksa ekstensi aman sesuai isi file, abaikan nama dari client.
    if raw[:3] == b"\xff\xd8\xff":
        proof_filename = "bukti.jpg"
    elif raw[:8] == b"\x89PNG\r\n\x1a\n":
        proof_filename = "bukti.png"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        proof_filename = "bukti.gif"
    else:
        proof_filename = "bukti.webp"

    try:
        edge.upload_manual_proof(claim_id, proof_base64, proof_filename)
    except edge.UpstreamError as exc:
        return jsonify({"ok": False, "message": str(exc) or "Gagal mengunggah bukti transfer."}), 502

    return jsonify({"ok": True})


@payment_bp.route("/api/coin-manual-payment/create", methods=["POST"])
@require_payment_enabled("manual")
def create_coin_manual_payment():
    body = request.get_json(silent=True) or {}

    zenime_code = str(body.get("zenime_code", "")).strip().upper()
    package_id = str(body.get("package_id", "")).strip()

    if not zenime_code or not ZENIME_CODE_PATTERN.match(zenime_code):
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Format kode akun tidak valid. Contoh: ZN-A1B2C3",
        }), 400

    if not package_id:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Pilih salah satu paket ZCoin terlebih dahulu.",
        }), 400

    try:
        claim = edge.create_coin_manual_claim(zenime_code, package_id)
    except edge.AccountNotFoundError:
        return jsonify({
            "ok": False,
            "field": "zenime_code",
            "message": "Kode akun tidak ditemukan. Periksa lagi di Profil app Zenime.",
        }), 404
    except edge.InvalidPackageError:
        return jsonify({
            "ok": False,
            "field": "package_id",
            "message": "Paket ZCoin yang dipilih tidak valid. Muat ulang halaman.",
        }), 400
    except edge.ClaimRejectedError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 429
    except edge.UpstreamError:
        return jsonify({
            "ok": False,
            "message": "Gagal membuat klaim pembayaran manual. Coba beberapa saat lagi.",
        }), 502

    claim_id = claim.get("claim_id")
    if not claim_id:
        return jsonify({
            "ok": False,
            "message": "Klaim gagal dibuat. Coba beberapa saat lagi.",
        }), 502

    return jsonify({
        "ok": True,
        "claim_id": claim_id,
        "redirect_url": url_for("main.coin_bayar_manual_detail", claim_id=claim_id),
    })


# ---------------------------------------------------------------------------
# Donasi ("Dukung Kami") -- lepas dari akun Zenime manapun, nominal bebas.
# Pola sama kayak checkout Premium/ZCoin di atas, tapi tanpa zenime_code &
# package_id. Lihat supabase/migrations/2026-10-06_donations.sql.
# ---------------------------------------------------------------------------

MIN_DONATION_AMOUNT = 1_000
MAX_DONATION_AMOUNT = 10_000_000


@payment_bp.route("/api/donation/create", methods=["POST"])
@require_payment_enabled("auto")
def create_donation():
    body = request.get_json(silent=True) or {}

    donor_name = str(body.get("donor_name", "")).strip()[:60]
    message = str(body.get("message", "")).strip()[:300]
    zenime_code = str(body.get("zenime_code", "")).strip().upper()[:40]

    try:
        amount = int(body.get("amount", 0))
    except (TypeError, ValueError):
        amount = 0

    if amount < MIN_DONATION_AMOUNT or amount > MAX_DONATION_AMOUNT:
        return jsonify({
            "ok": False,
            "field": "amount",
            "message": "Nominal donasi antara Rp {:,} - Rp {:,}".format(
                MIN_DONATION_AMOUNT, MAX_DONATION_AMOUNT
            ).replace(",", "."),
        }), 400

    try:
        invoice = edge.create_donation(donor_name, message, amount, zenime_code)
    except edge.UpstreamError:
        return jsonify({
            "ok": False,
            "message": "Gagal membuat donasi saat ini. Coba beberapa saat lagi.",
        }), 502

    reference_id = invoice.get("reference_id")
    if not reference_id:
        return jsonify({
            "ok": False,
            "message": "Donasi gagal dibuat. Coba beberapa saat lagi.",
        }), 502

    return jsonify({
        "ok": True,
        "reference_id": reference_id,
        "redirect_url": url_for("main.donasi_pembayaran", reference_id=reference_id),
    })


@payment_bp.route("/api/donation/status/<reference_id>", methods=["GET"])
def check_donation_payment_status(reference_id):
    try:
        data = edge.check_donation_status(reference_id)
    except edge.InvoiceNotFoundError:
        return jsonify({"ok": False, "message": "Transaksi tidak ditemukan."}), 404
    except edge.UpstreamError:
        return jsonify({"ok": False, "message": "Gagal memeriksa status."}), 502

    return jsonify({
        "ok": True,
        "reference_id": data.get("reference_id", reference_id),
        "status": data.get("status", "pending"),
    })
