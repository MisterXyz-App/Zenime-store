"""
Lapisan service untuk memanggil Supabase Edge Function.

PENTING: Flask TIDAK pernah menyimpan/menghitung signature atau API key
Sakurupiah secara langsung. Semua itu ditangani di dalam Edge Function
`sakurupiah-create-invoice` / `sakurupiah-check-status` di sisi Supabase.
Modul ini hanya jadi jembatan HTTP yang tipis + validasi & error handling.
"""

import time
import uuid
import requests
from flask import current_app


class UpstreamError(Exception):
    """Error umum saat memanggil Edge Function (timeout, 5xx, koneksi putus, dll)."""


class AccountNotFoundError(Exception):
    """Kode akun Zenime tidak ditemukan / tidak valid di sisi backend."""


class InvalidPackageError(Exception):
    """package_id yang dikirim tidak dikenali di sisi backend."""


class InvoiceNotFoundError(Exception):
    """reference_id transaksi tidak ditemukan saat cek status."""


class ClaimRejectedError(Exception):
    """Edge Function menolak klaim dengan alasan yang perlu dibaca user
    (mis. masih ada pembayaran manual pending, akun diblokir)."""


def _edge_function_url(function_name: str) -> str:
    base = current_app.config["SUPABASE_URL"].rstrip("/")
    return f"{base}/functions/v1/{function_name}"


def _edge_headers() -> dict:
    service_key = current_app.config["SUPABASE_SERVICE_ROLE_KEY"]
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {service_key}",
        "apikey": service_key,
    }


def _admin_headers() -> dict:
    """Header buat Edge Function yang diproteksi x-admin-key (manual-payment-list-pending/approve/reject)."""
    headers = _edge_headers()
    headers["x-admin-key"] = current_app.config["MANUAL_APPROVE_ADMIN_KEY"]
    return headers


def _is_configured() -> bool:
    return bool(current_app.config["SUPABASE_URL"] and current_app.config["SUPABASE_SERVICE_ROLE_KEY"])


# ---------------------------------------------------------------------------
# PostgREST langsung (/rest/v1/...) -- BUKAN lewat /functions/v1/.
#
# Dipakai khusus sama webhook Aulaa (lihat routes/webhooks.py). Dulu logic
# ini jalan di Edge Function (aulaa-webhook) yang dipanggil Aulaa langsung
# via custom domain supabase.zenime.biz.id di VPS -- pindah ke sini supaya
# Aulaa nembak ke Flask/Vercel (lebih stabil), baru Flask yang manggil balik
# ke Supabase buat baca/update tabel.
# ---------------------------------------------------------------------------

def _rest_url(path: str) -> str:
    base = current_app.config["SUPABASE_URL"].rstrip("/")
    return f"{base}/rest/v1/{path}"


def _rest_headers(extra: dict | None = None) -> dict:
    service_key = current_app.config["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def rest_select_one(table: str, filters: dict, select: str = "id") -> dict | None:
    """SELECT satu baris lewat PostgREST. filters di-AND-kan sebagai eq."""
    params = {"select": select, "limit": "1"}
    for key, value in filters.items():
        params[key] = f"eq.{value}"

    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    try:
        response = requests.get(_rest_url(table), params=params, headers=_rest_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal baca tabel {table}: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Gagal baca tabel {table} (HTTP {response.status_code}): {response.text[:200]}")

    rows = response.json()
    return rows[0] if rows else None


def rest_rpc(function_name: str, payload: dict) -> None:
    """Panggil Postgres function lewat /rest/v1/rpc/{function_name}."""
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    try:
        response = requests.post(
            _rest_url(f"rpc/{function_name}"), json=payload, headers=_rest_headers(), timeout=timeout
        )
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal panggil RPC {function_name}: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"RPC {function_name} gagal (HTTP {response.status_code}): {response.text[:200]}")


def rest_rpc_rows(function_name: str, payload: dict) -> list:
    """Sama kayak rest_rpc, tapi balikin hasil JSON (buat RPC yang return rows)."""
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    try:
        response = requests.post(
            _rest_url(f"rpc/{function_name}"), json=payload, headers=_rest_headers(), timeout=timeout
        )
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal panggil RPC {function_name}: {exc}") from exc

    if response.status_code >= 400:
        text = response.text[:300]
        if "ACCOUNT_NOT_FOUND" in text:
            raise AccountNotFoundError("Kode Zenime tidak ditemukan")
        if "INVALID_PACKAGE" in text:
            raise InvalidPackageError("Paket tidak ditemukan atau tidak aktif")
        raise UpstreamError(f"RPC {function_name} gagal (HTTP {response.status_code}): {text}")

    data = response.json()
    if isinstance(data, dict):
        return [data]
    return data or []


def rest_update(table: str, filters: dict, body: dict) -> None:
    """UPDATE baris lewat PostgREST. filters di-AND-kan sebagai eq."""
    params = {}
    for key, value in filters.items():
        params[key] = f"eq.{value}"

    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    headers = _rest_headers({"Prefer": "return=minimal"})
    try:
        response = requests.patch(_rest_url(table), params=params, json=body, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal update tabel {table}: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Update tabel {table} gagal (HTTP {response.status_code}): {response.text[:200]}")


def _post(function_name: str, payload: dict) -> dict:
    """POST tipis ke Edge Function dengan timeout & error handling seragam."""
    url = _edge_function_url(function_name)
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]

    try:
        response = requests.post(url, json=payload, headers=_edge_headers(), timeout=timeout)
    except requests.Timeout as exc:
        raise UpstreamError(f"Timeout saat menghubungi {function_name}") from exc
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal menghubungi {function_name}: {exc}") from exc

    if response.status_code >= 500:
        raise UpstreamError(f"{function_name} mengembalikan error server ({response.status_code})")

    try:
        data = response.json()
    except ValueError as exc:
        raise UpstreamError(f"Respons {function_name} bukan JSON yang valid") from exc

    if response.status_code == 404:
        raise InvoiceNotFoundError(data.get("message", "Data tidak ditemukan"))

    if response.status_code >= 400:
        # Edge Function diharapkan mengirim { "error_code": "...", "message": "..." }
        error_code = data.get("error_code", "")
        message = data.get("message", "Permintaan ditolak")

        if error_code == "account_not_found":
            raise AccountNotFoundError(message)
        if error_code == "invalid_package":
            raise InvalidPackageError(message)
        if error_code in ("too_many_pending", "banned"):
            raise ClaimRejectedError(message)

        raise UpstreamError(message)

    return data


def _get(function_name: str, params: dict | None = None) -> dict:
    url = _edge_function_url(function_name)
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]

    try:
        response = requests.get(url, params=params or {}, headers=_edge_headers(), timeout=timeout)
    except requests.Timeout as exc:
        raise UpstreamError(f"Timeout saat menghubungi {function_name}") from exc
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal menghubungi {function_name}: {exc}") from exc

    if response.status_code >= 500:
        raise UpstreamError(f"{function_name} mengembalikan error server ({response.status_code})")

    try:
        data = response.json()
    except ValueError as exc:
        raise UpstreamError(f"Respons {function_name} bukan JSON yang valid") from exc

    if response.status_code == 404:
        raise InvoiceNotFoundError(data.get("message", "Data tidak ditemukan"))

    if response.status_code >= 400:
        raise UpstreamError(data.get("message", "Permintaan ditolak"))

    return data


# ---------------------------------------------------------------------------
# Daftar paket
# ---------------------------------------------------------------------------

_MOCK_PACKAGES = [
    {"id": "pkg_1m", "label": "1 Bulan", "duration_text": "1 bulan", "price": 15000, "badge": None},
    {"id": "pkg_3m", "label": "3 Bulan", "duration_text": "3 bulan", "price": 40000, "badge": "Hemat"},
    {"id": "pkg_12m", "label": "1 Tahun", "duration_text": "12 bulan", "price": 140000, "badge": "Paling Populer"},
]


def list_packages() -> list[dict]:
    """
    Ambil daftar paket premium. Sumber kebenaran ada di Supabase (lewat
    Edge Function `zenime-list-packages` yang membaca tabel paket), BUKAN
    hardcode di sini. Selama kredensial Supabase belum diisi, fallback ke
    data mock supaya frontend tetap bisa dikembangkan secara lokal.
    """
    if not _is_configured():
        if current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            return _MOCK_PACKAGES
        raise UpstreamError("Supabase belum dikonfigurasi")

    data = _get(current_app.config["SUPABASE_FN_LIST_PACKAGES"])
    return data.get("packages", [])


def get_package_by_id(package_id: str) -> dict | None:
    for pkg in list_packages():
        if pkg["id"] == package_id:
            return pkg
    return None


# ---------------------------------------------------------------------------
# ZCoin — daftar paket top up
# ---------------------------------------------------------------------------

_MOCK_COIN_PACKAGES = [
    {"id": "zcoin_1000", "label": "1.000 ZCoin", "coin_amount": 1000, "bonus_coin": 0, "price": 10000},
    {"id": "zcoin_5000", "label": "5.000 ZCoin", "coin_amount": 5000, "bonus_coin": 250, "price": 45000},
    {"id": "zcoin_10000", "label": "10.000 ZCoin", "coin_amount": 10000, "bonus_coin": 750, "price": 85000},
    {"id": "zcoin_25000", "label": "25.000 ZCoin", "coin_amount": 25000, "bonus_coin": 2500, "price": 200000},
]


def list_coin_packages() -> list[dict]:
    """Sama pola-nya kayak list_packages(), tapi baca dari zenime-list-coin-packages."""
    if not _is_configured():
        if current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            return _MOCK_COIN_PACKAGES
        raise UpstreamError("Supabase belum dikonfigurasi")

    data = _get(current_app.config["SUPABASE_FN_LIST_COIN_PACKAGES"])
    return data.get("packages", [])


def get_coin_package_by_id(package_id: str) -> dict | None:
    for pkg in list_coin_packages():
        if pkg["id"] == package_id:
            return pkg
    return None


# ---------------------------------------------------------------------------
# Invoice (create) — proxy ke sakurupiah-create-invoice
# ---------------------------------------------------------------------------

def create_invoice(zenime_code: str, package_id: str, method: str = "QRIS") -> dict:
    """
    Minta Edge Function `sakurupiah-create-invoice` membuat invoice.
    Edge Function yang menangani signature Sakurupiah, verifikasi kode akun
    ke tabel user, dan penyimpanan record transaksi.

    `method` adalah kode channel pembayaran Sakurupiah (QRIS, GOPAY, DANA,
    BCAVA, dll — lihat routes/payment.py PAYMENT_METHODS untuk daftar yang
    kita expose). Default QRIS biar backward-compatible kalau caller lama
    belum kirim method.

    Return dict diharapkan berisi minimal:
      reference_id, amount, qr_image (data URI/URL) atau checkout_url,
      package_label, zenime_code, created_at, expires_at
    """
    package = get_package_by_id(package_id)
    if package is None:
        raise InvalidPackageError("Paket yang dipilih tidak valid")

    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_create_invoice(zenime_code, package)

    # Method "QRIS_BUATQRIS" -> BuatQris (dipanggil langsung dari Flask).
    if method == "QRIS_BUATQRIS":
        return create_buatqris_invoice(zenime_code, package_id, "premium")

    # Method "QRIS_KLIKQRIS" -> KlikQRIS Pulse (dipanggil langsung dari Flask).
    if method == "QRIS_KLIKQRIS":
        return create_klikqris_invoice(zenime_code, package_id, "premium")

    # Method "QRIS_DAYY" -> paygate pribadi (Edge Function dayy-create-invoice).
    if method == "QRIS_DAYY":
        payload = {"zenime_code": zenime_code, "package_id": package_id}
        return _post(current_app.config["SUPABASE_FN_CREATE_INVOICE_DAYY"], payload)

    # Method "QRIS_AULAA" -> gateway Aulaa (Edge Function terpisah).
    if method == "QRIS_AULAA":
        payload = {"zenime_code": zenime_code, "package_id": package_id, "method": "qris"}
        data = _post(current_app.config["SUPABASE_FN_CREATE_INVOICE_AULAA"], payload)
        return data

    payload = {"zenime_code": zenime_code, "package_id": package_id, "method": method}
    data = _post(current_app.config["SUPABASE_FN_CREATE_INVOICE"], payload)
    return data


def _mock_create_invoice(zenime_code: str, package: dict) -> dict:
    """Dipakai hanya saat SUPABASE_URL/SERVICE_ROLE_KEY belum diisi (mode dev lokal)."""
    reference_id = f"ZS-{uuid.uuid4().hex[:10].upper()}"
    now = time.time()
    return {
        "reference_id": reference_id,
        "amount": package["price"],
        "package_id": package["id"],
        "package_label": package["label"],
        "zenime_code": zenime_code,
        "qr_image": None,  # isi dengan data URI QR asli setelah Edge Function tersambung
        "checkout_url": None,
        "status": "pending",
        "created_at": now,
        "expires_at": now + 15 * 60,
    }


# ---------------------------------------------------------------------------
# ZCoin — invoice top up, proxy ke Edge Function yang sama dengan premium
# (SUPABASE_FN_CREATE_COIN_INVOICE, default-nya sakurupiah-create-invoice)
# TAPI dengan field "product_type": "coin" di payload, biar Edge Function-nya
# tahu ini transaksi ZCoin -- bukan premium -- dan nanti pas webhook Sakurupiah
# masuk, dia manggil credit_coin() bukan aktivasi premium.
#
# PENTING: ini asumsi desain dari sisi Flask. Edge Function
# sakurupiah-create-invoice / sakurupiah-check-status / webhook penerima
# callback Sakurupiah WAJIB disesuaikan dulu di sisi Supabase supaya beneran
# baca field product_type ini -- kalau belum, request bakal tetap kebaca
# sebagai request premium biasa.
# ---------------------------------------------------------------------------

def create_coin_invoice(zenime_code: str, package_id: str, method: str = "QRIS") -> dict:
    """
    Return dict diharapkan berisi minimal: reference_id, amount, qr_image
    atau checkout_url, package_label, zenime_code, coin_amount (total ZCoin
    yang bakal dikredit), created_at, expires_at.
    """
    package = get_coin_package_by_id(package_id)
    if package is None:
        raise InvalidPackageError("Paket ZCoin yang dipilih tidak valid")

    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_create_coin_invoice(zenime_code, package)

    if method == "QRIS_BUATQRIS":
        return create_buatqris_invoice(zenime_code, package_id, "coin")

    if method == "QRIS_KLIKQRIS":
        return create_klikqris_invoice(zenime_code, package_id, "coin")

    if method == "QRIS_DAYY":
        payload = {"zenime_code": zenime_code, "package_id": package_id, "product_type": "coin"}
        return _post(current_app.config["SUPABASE_FN_CREATE_INVOICE_DAYY"], payload)

    if method == "QRIS_AULAA":
        payload = {
            "zenime_code": zenime_code,
            "package_id": package_id,
            "method": "qris",
            "product_type": "coin",
        }
        data = _post(current_app.config["SUPABASE_FN_CREATE_COIN_INVOICE_AULAA"], payload)
        return data

    payload = {
        "zenime_code": zenime_code,
        "package_id": package_id,
        "method": method,
        "product_type": "coin",
    }
    data = _post(current_app.config["SUPABASE_FN_CREATE_COIN_INVOICE"], payload)
    return data


def _mock_create_coin_invoice(zenime_code: str, package: dict) -> dict:
    reference_id = f"ZC-{uuid.uuid4().hex[:10].upper()}"
    now = time.time()
    return {
        "reference_id": reference_id,
        "amount": package["price"],
        "package_id": package["id"],
        "package_label": package["label"],
        "coin_amount": package["coin_amount"] + package.get("bonus_coin", 0),
        "zenime_code": zenime_code,
        "qr_image": None,
        "checkout_url": None,
        "status": "pending",
        "created_at": now,
        "expires_at": now + 15 * 60,
    }


def check_coin_status(reference_id: str) -> dict:
    """
    Sama pola-nya kayak check_status(), tapi lewat SUPABASE_FN_CHECK_COIN_STATUS
    (default-nya sama fungsinya dengan premium: sakurupiah-check-status).
    Return dict diharapkan berisi status ("pending" | "paid"/"berhasil" |
    "expired" | "failed") + coin_amount & balance_after bila sudah berhasil.
    """
    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_check_coin_status(reference_id)

    data = _get(
        current_app.config["SUPABASE_FN_CHECK_COIN_STATUS"],
        params={"reference_id": reference_id, "product_type": "coin"},
    )
    return data


def _mock_check_coin_status(reference_id: str) -> dict:
    return {
        "reference_id": reference_id,
        "status": "pending",
        "amount": 0,
        "package_label": "—",
        "zenime_code": "—",
        "coin_amount": 0,
        "balance_after": None,
    }


# ---------------------------------------------------------------------------
# Status pembayaran — proxy ke sakurupiah-check-status
# ---------------------------------------------------------------------------

def check_status(reference_id: str) -> dict:
    """
    Cek status transaksi berdasarkan reference_id. Return dict diharapkan
    berisi minimal: reference_id, status ("pending" | "paid"/"berhasil" |
    "expired" | "failed"), amount, package_label, zenime_code, dan
    premium_until bila sudah berhasil.
    """
    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_check_status(reference_id)

    data = _get(current_app.config["SUPABASE_FN_CHECK_STATUS"], params={"reference_id": reference_id})
    return data


def _mock_check_status(reference_id: str) -> dict:
    """Mode dev lokal: status tetap 'pending' — sambungkan Edge Function asli untuk hasil nyata."""
    return {
        "reference_id": reference_id,
        "status": "pending",
        "amount": 0,
        "package_label": "—",
        "zenime_code": "—",
        "premium_until": None,
    }


# ---------------------------------------------------------------------------
# Pembayaran manual (QRIS pribadi) — untuk pembeli luar negeri yang tidak
# bisa scan QRIS Sakurupiah. Dua langkah: buat klaim dulu (dapat nominal
# unik buat dicocokkan di mutasi), baru upload bukti transfer setelah bayar.
# Status transaksi tetap dicek lewat check_status() di atas (fungsi yang
# sama dipakai flow Sakurupiah) karena baris klaimnya ada di tabel yang sama.
# ---------------------------------------------------------------------------

def create_manual_claim(zenime_code: str, package_id: str) -> dict:
    """
    Buat klaim pembayaran manual lewat Edge Function `manual-payment-submit`.
    Return dict berisi: claim_id, merchant_ref, package_label, zenime_code,
    unique_amount, expires_at.
    """
    package = get_package_by_id(package_id)
    if package is None:
        raise InvalidPackageError("Paket yang dipilih tidak valid")

    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_create_manual_claim(zenime_code, package)

    payload = {"zenime_code": zenime_code, "package_id": package_id}
    data = _post(current_app.config["SUPABASE_FN_MANUAL_SUBMIT"], payload)
    return data


def _mock_create_manual_claim(zenime_code: str, package: dict) -> dict:
    claim_id = f"mock-{uuid.uuid4().hex[:10]}"
    return {
        "claim_id": claim_id,
        "merchant_ref": f"ZNM-MOCK-{uuid.uuid4().hex[:6]}",
        "package_label": package["label"],
        "zenime_code": zenime_code,
        "unique_amount": package["price"] + 123,
        "expires_at": None,
    }


def create_coin_manual_claim(zenime_code: str, package_id: str) -> dict:
    """
    Sama pola-nya kayak create_manual_claim(), tapi buat ZCoin -- lewat
    Edge Function YANG SAMA (manual-payment-submit), dibedain lewat field
    "product_type":"coin" di payload. Return dict tambahan berisi coin_amount.
    """
    package = get_coin_package_by_id(package_id)
    if package is None:
        raise InvalidPackageError("Paket ZCoin yang dipilih tidak valid")

    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_create_coin_manual_claim(zenime_code, package)

    payload = {
        "zenime_code": zenime_code,
        "package_id": package_id,
        "product_type": "coin",
    }
    data = _post(current_app.config["SUPABASE_FN_MANUAL_SUBMIT"], payload)
    return data


def _mock_create_coin_manual_claim(zenime_code: str, package: dict) -> dict:
    claim_id = f"mock-{uuid.uuid4().hex[:10]}"
    return {
        "claim_id": claim_id,
        "merchant_ref": f"ZNC-MOCK-{uuid.uuid4().hex[:6]}",
        "package_label": package["label"],
        "zenime_code": zenime_code,
        "unique_amount": package["price"] + 123,
        "coin_amount": package["coin_amount"] + package.get("bonus_coin", 0),
        "expires_at": None,
    }


# ---------------------------------------------------------------------------
# Donasi ("Dukung Kami" / /top-support) -- lepas dari akun Zenime manapun,
# lihat supabase/migrations/2026-10-06_donations.sql buat skema tabelnya.
# ---------------------------------------------------------------------------

def create_donation(donor_name: str, message: str, amount: int, zenime_code: str = "") -> dict:
    """
    Minta Edge Function `aulaa-create-donation-invoice` membuat invoice donasi.
    Return dict diharapkan berisi minimal: reference_id, amount, donor_name,
    qr_image, checkout_url, status, created_at, expires_at.
    """
    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return _mock_create_donation(donor_name, amount)

    payload = {"donor_name": donor_name, "message": message, "amount": amount}
    if zenime_code:
        payload["zenime_code"] = zenime_code
    data = _post(current_app.config["SUPABASE_FN_CREATE_DONATION_INVOICE"], payload)
    return data


def _mock_create_donation(donor_name: str, amount: int) -> dict:
    reference_id = f"mock-{uuid.uuid4().hex[:10]}"
    now = time.time()
    return {
        "reference_id": reference_id,
        "amount": amount,
        "donor_name": donor_name or "Anonim",
        "qr_image": None,
        "checkout_url": None,
        "status": "pending",
        "created_at": now,
        "expires_at": now + 15 * 60,
    }


def check_donation_status(reference_id: str) -> dict:
    """Sama pola-nya kayak check_status(), tapi lewat aulaa-check-donation-status."""
    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return {"reference_id": reference_id, "status": "pending", "amount": 0, "donor_name": "—"}

    data = _get(current_app.config["SUPABASE_FN_CHECK_DONATION_STATUS"], params={"reference_id": reference_id})
    return data


def get_top_donors(limit: int = 20) -> list:
    """
    Leaderboard donatur buat /top-support. Dipanggil langsung lewat PostgREST
    RPC (bukan Edge Function) karena cuma baca data agregat publik, gak perlu
    panggil API Aulaa apapun.
    """
    if not _is_configured():
        return []

    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    try:
        response = requests.post(
            _rest_url("rpc/get_top_donors"), json={"p_limit": limit}, headers=_rest_headers(), timeout=timeout
        )
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal ambil leaderboard donasi: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Gagal ambil leaderboard donasi (HTTP {response.status_code}): {response.text[:200]}")

    return response.json()


def get_donation_totals() -> dict:
    """Kartu ringkasan 'Donatur' & 'Total dukungan' di /top-support."""
    if not _is_configured():
        return {"total_donors": 0, "total_amount": 0}

    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]
    try:
        response = requests.post(
            _rest_url("rpc/get_donation_totals"), json={}, headers=_rest_headers(), timeout=timeout
        )
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal ambil ringkasan donasi: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Gagal ambil ringkasan donasi (HTTP {response.status_code}): {response.text[:200]}")

    rows = response.json()
    return rows[0] if rows else {"total_donors": 0, "total_amount": 0}


def upload_manual_proof(claim_id: str, proof_base64: str, proof_filename: str) -> dict:
    """Upload bukti transfer untuk klaim manual yang sudah dibuat sebelumnya."""
    if not _is_configured():
        if not current_app.config["USE_MOCK_DATA_WHEN_UNCONFIGURED"]:
            raise UpstreamError("Supabase belum dikonfigurasi")
        return {"success": True}

    payload = {
        "claim_id": claim_id,
        "proof_base64": proof_base64,
        "proof_filename": proof_filename,
    }
    data = _post(current_app.config["SUPABASE_FN_MANUAL_UPLOAD_PROOF"], payload)
    return data


# ---------------------------------------------------------------------------
# Admin: lihat & proses klaim manual (halaman /admin/manual-payments).
# Dipisah dari _post() karena butuh header x-admin-key, bukan cuma
# Authorization service-role.
# ---------------------------------------------------------------------------

def list_pending_manual_claims() -> list:
    if not _is_configured():
        return []

    url = _edge_function_url(current_app.config["SUPABASE_FN_MANUAL_LIST_PENDING"])
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]

    try:
        response = requests.get(url, headers=_admin_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal menghubungi daftar klaim manual: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Gagal mengambil daftar klaim manual (HTTP {response.status_code})")

    return response.json().get("claims", [])


def list_manual_claim_history(days: int = 30):
    """
    Riwayat klaim manual (approved/rejected) untuk statistik pendapatan.

    Mengembalikan None kalau fitur belum diaktifkan (SUPABASE_FN_MANUAL_LIST_HISTORY
    kosong) atau Supabase belum dikonfigurasi, supaya dashboard bisa
    menampilkan keadaan "belum terhubung" alih-alih error.
    """
    function_name = current_app.config.get("SUPABASE_FN_MANUAL_LIST_HISTORY", "")
    if not function_name or not _is_configured():
        return None

    url = _edge_function_url(function_name)
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]

    try:
        response = requests.get(url, params={"days": days}, headers=_admin_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal menghubungi riwayat klaim manual: {exc}") from exc

    if response.status_code >= 400:
        raise UpstreamError(f"Gagal mengambil riwayat klaim manual (HTTP {response.status_code})")

    try:
        return response.json().get("claims", [])
    except ValueError as exc:
        raise UpstreamError("Respons riwayat klaim manual bukan JSON yang valid") from exc


def approve_manual_claim(claim_id: str) -> dict:
    return _admin_post(current_app.config["SUPABASE_FN_MANUAL_APPROVE"], {"claim_id": claim_id})


def reject_manual_claim(claim_id: str) -> dict:
    return _admin_post(current_app.config["SUPABASE_FN_MANUAL_REJECT"], {"claim_id": claim_id})


def _admin_post(function_name: str, payload: dict) -> dict:
    url = _edge_function_url(function_name)
    timeout = current_app.config["EDGE_FUNCTION_TIMEOUT_SECONDS"]

    try:
        response = requests.post(url, json=payload, headers=_admin_headers(), timeout=timeout)
    except requests.RequestException as exc:
        raise UpstreamError(f"Gagal menghubungi {function_name}: {exc}") from exc

    if response.status_code >= 400:
        try:
            message = response.json().get("message", f"HTTP {response.status_code}")
        except ValueError:
            message = f"HTTP {response.status_code}"
        raise UpstreamError(message)

    return response.json()


# ---------------------------------------------------------------------------
# BuatQris -- logic klaim SAMA PERSIS dengan dayy-create-invoice (RPC
# create_premium_claim / create_coin_claim, tabel premium_claims /
# coin_claims), cuma gateway-nya BuatQris dan jalannya di Flask, bukan
# Edge Function. Webhook: routes/webhooks.py buatqris_webhook().
# ---------------------------------------------------------------------------

def create_buatqris_invoice(zenime_code: str, package_id: str, product_type: str = "premium") -> dict:
    from services import buatqris  # import lokal biar gak circular

    is_coin = product_type == "coin"
    rpc_name = "create_coin_claim" if is_coin else "create_premium_claim"
    table = "coin_claims" if is_coin else "premium_claims"

    rows = rest_rpc_rows(rpc_name, {"p_zenime_code": zenime_code, "p_package_id": package_id})
    if not rows:
        raise UpstreamError(f"RPC {rpc_name} tidak mengembalikan klaim")
    claim = rows[0]
    claim_id = claim.get("claim_id")

    try:
        tx = buatqris.create_qris(int(claim["amount"]), str(claim.get("merchant_ref") or claim_id))
    except buatqris.BuatQrisError as exc:
        try:
            rest_update(table, {"id": claim_id}, {"status": "failed"})
        except UpstreamError:
            pass
        raise UpstreamError(str(exc)) from exc

    final_amount = int(tx.get("total_amount") or claim["amount"])
    qr_image = tx.get("qris_image") or tx.get("qr_url")
    base = {"qr": qr_image, "trx_id": str(tx["transaction_id"])}

    # Sama kayak QRIS Dayy: coba simpan nominal akhir (termasuk kode unik);
    # kalau kolom amount menolak, simpan tanpa amount.
    try:
        rest_update(table, {"id": claim_id}, {**base, "amount": final_amount})
    except UpstreamError:
        rest_update(table, {"id": claim_id}, base)

    result = {
        "reference_id": claim_id,
        "amount": final_amount,
        "package_id": package_id,
        "package_label": claim.get("package_label"),
        "zenime_code": zenime_code,
        "qr_image": qr_image,
        "checkout_url": None,
        "status": "pending",
        "created_at": time.time(),
        "expires_at": claim.get("expires_at"),
    }
    if is_coin:
        result["coin_amount"] = claim.get("coin_amount") or 0
    return result


# ---------------------------------------------------------------------------
# KlikQRIS Pulse -- pola sama dengan BuatQris. order_id KlikQRIS =
# merchant_ref klaim, jadi webhook (routes/webhooks.py klikqris_webhook)
# cari klaim lewat merchant_ref seperti Aulaa.
# ---------------------------------------------------------------------------

def create_klikqris_invoice(zenime_code: str, package_id: str, product_type: str = "premium") -> dict:
    from services import klikqris  # import lokal biar gak circular

    is_coin = product_type == "coin"
    rpc_name = "create_coin_claim" if is_coin else "create_premium_claim"
    table = "coin_claims" if is_coin else "premium_claims"

    rows = rest_rpc_rows(rpc_name, {"p_zenime_code": zenime_code, "p_package_id": package_id})
    if not rows:
        raise UpstreamError(f"RPC {rpc_name} tidak mengembalikan klaim")
    claim = rows[0]
    claim_id = claim.get("claim_id")
    merchant_ref = str(claim.get("merchant_ref") or claim_id)

    try:
        tx = klikqris.create_transaction(
            merchant_ref, int(claim["amount"]), f"Zenime {claim.get('package_label') or ''}".strip()
        )
    except klikqris.KlikQrisError as exc:
        try:
            rest_update(table, {"id": claim_id}, {"status": "failed"})
        except UpstreamError:
            pass
        raise UpstreamError(str(exc)) from exc

    final_amount = int(tx.get("total_amount") or claim["amount"])
    qr_image = tx.get("qris_url")
    base = {"qr": qr_image, "trx_id": str(tx.get("reference_no") or merchant_ref)}
    try:
        rest_update(table, {"id": claim_id}, {**base, "amount": final_amount})
    except UpstreamError:
        rest_update(table, {"id": claim_id}, base)

    result = {
        "reference_id": claim_id,
        "amount": final_amount,
        "package_id": package_id,
        "package_label": claim.get("package_label"),
        "zenime_code": zenime_code,
        "qr_image": qr_image,
        "checkout_url": None,
        "status": "pending",
        "created_at": time.time(),
        "expires_at": claim.get("expires_at"),
    }
    if is_coin:
        result["coin_amount"] = claim.get("coin_amount") or 0
    return result
