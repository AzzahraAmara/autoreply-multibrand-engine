"""Menggabungkan sinyal katalog dari KMS, BigQuery, dan override profil.

Status tidak aktif diprioritaskan; kandidat pengganti dicari dari override
profil lalu dari hasil ekstraksi dan pencarian KMS.
"""

import os
import json
import re
import importlib
import hashlib
import ssl
import time
import logging
import threading
import requests
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import google.auth
from google.cloud import bigquery
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession, Request as GoogleAuthRequest
from google.api_core import exceptions as google_exceptions
from core.config_loader import load_brand_config, load_account_mapping

from core.engine_wrapper import _get_gemini_client, call_gemini_until_success, GEMINI_MODEL_NAME
from core.prompt_cache_service import get_cached_content_name
from services.database_service import insert_to_used_token, TokenAccumulator  

# Sumber knowledge berasal dari hasil sinkronisasi profil.
from services.rag_service import get_paths

logger = logging.getLogger(__name__)

# ===============================
# CONFIG
# ===============================
CATALOG_TTL = int(os.getenv("PRODUCT_CATALOG_TTL_SEC", "172800"))  # 72 jam default

# SWITCH : NON AKTIF FITUR PRODUCT CATALOG GUARD SEMENTARA
PRODUCT_CATALOG_GUARD_ENABLED = os.getenv("PRODUCT_CATALOG_GUARD_ENABLED", "false").lower() == "true"

BQ_CREDENTIALS_PATH = os.getenv("PRODUCT_CATALOG_BQ_CREDENTIALS_PATH")
BQ_PROJECT_ID = os.getenv("PRODUCT_CATALOG_BQ_PROJECT_ID", "your-gcp-project")

# Source tabel katalog produk
BQ_PRODUCT_TABLE = os.getenv(
    "PRODUCT_CATALOG_BQ_TABLE",
    "your-gcp-project.your_dataset.product_catalog"
)

# Brand yang BUKAN produk fisik (aplikasi/platform) -> skip validasi katalog produk
EXCLUDED_FROM_PRODUCT_CATALOG = set(
    b.strip().lower()
    for b in os.getenv("PRODUCT_CATALOG_EXCLUDED_BRANDS", "").split(",")
)

# Batas jumlah nama produk yang dikirim ke prompt per brand
MAX_CATALOG_ITEMS_IN_PROMPT = int(os.getenv("PRODUCT_CATALOG_MAX_PROMPT_ITEMS", "250"))
# Batas katalog family brand. Dipisahkan sebagai nama eksplisit karena dipakai
# pada run_product_guard(); default mengikuti batas katalog utama.
MAX_CATALOG_LABELS = int(
    os.getenv("PRODUCT_CATALOG_MAX_LABELS", str(MAX_CATALOG_ITEMS_IN_PROMPT))
)

# Batas jumlah label brand lain yang dikirim ke prompt 
MAX_OTHER_BRANDS_IN_PROMPT = int(os.getenv("PRODUCT_CATALOG_MAX_OTHER_BRANDS", "150"))

# Berapa kali retry parsing JSON dari response LLM (bukan retry call API --
# itu sudah dihandle di call_gemini_until_success)
MAX_JSON_PARSE_RETRY = 3

# ── PREFILTER ──────────────────────────────────────────────────
# Toggle TERPISAH dari PRODUCT_CATALOG_GUARD_ENABLED -- biar bisa
# dimatikan sendiri kalau ada masalah, tanpa mematikan guard itu sendiri.
# Tujuan: skip run_product_guard() SEBELUM panggilan LLM apa pun, KHUSUS
# untuk komentar yang JELAS-JELAS gak nyinggung produk sama sekali
# (sapaan singkat, emoji, reaksi generik) -- kelas komentar yang
# selama ini tetap bikin guard jalan penuh (baca: bayar 1 call Gemini
# utuh) cuma buat dapat product_related=false, field yang sebenarnya
# bisa dideteksi tanpa LLM. Lihat _is_obviously_non_product_comment().
PRODUCT_CATALOG_PREFILTER_ENABLED = os.getenv(
    "PRODUCT_CATALOG_PREFILTER_ENABLED", "true"
).lower() == "true"

# Batas panjang caption & thread_history yang dikirim ke prompt
MAX_CONTEXT_CHARS = int(os.getenv("PRODUCT_CATALOG_MAX_CONTEXT_CHARS", "1500"))

# --- KMS config ---
PRODUCT_CATALOG_KMS_ENABLED = os.getenv("PRODUCT_CATALOG_KMS_ENABLED", "true").lower() == "true"
KMS_TTL = int(os.getenv("PRODUCT_CATALOG_KMS_TTL_SEC", str(CATALOG_TTL)))
KMS_MAX_ARTICLES_PER_LLM_BATCH = int(os.getenv("PRODUCT_CATALOG_KMS_MAX_ARTICLES_PER_BATCH", "25"))
KMS_MAX_ARTICLE_CHARS = int(os.getenv("PRODUCT_CATALOG_KMS_MAX_ARTICLE_CHARS", "2000"))

# Batas jumlah batch KMS extraction yang boleh jalan PARALEL bersamaan
# (dulu sekuensial satu-satu -- untuk brand dengan artikel banyak, mis.
# brand_13 ~1588 artikel/~64 batch, itu bikin request webhook nge-block
# bermenit-menit sampai worker kena kill oleh platform sebelum sempat
# balas komentar). Nilai default sengaja moderat supaya tidak melebihi
# rate limit Gemini API.
KMS_EXTRACT_MAX_PARALLEL = int(os.getenv("PRODUCT_CATALOG_KMS_MAX_PARALLEL", "8"))

# --- FASE 2: ekstraksi KMS inkremental ---------------------------------
# Hasil ekstraksi disimpan PER ARTIKEL (kunci = hash isi artikel yang dikirim
# ke LLM + versi skema) di file JSON di samping pk.json. Artikel yang tidak
# berubah tidak pernah diekstrak ulang; refresh/cold start tinggal membaca
# file. KMS_CACHE_VERSION=<apa saja> memaksa ekstraksi ulang total (mis. setelah
# prompt ekstraksi diubah atau ganti model).
KMS_PERSIST_ENABLED = os.getenv("KMS_PERSIST_ENABLED", "1") != "0"
KMS_CACHE_DIR = os.getenv("KMS_CACHE_DIR", "").strip()
KMS_EXTRACT_SCHEMA_VERSION = "v2-per-article" + os.getenv("KMS_CACHE_VERSION", "")
# Loop parse-ulang JSON per batch KMS (tiap iterasi = 1 API call penuh)
KMS_PARSE_RETRY = int(os.getenv("KMS_PARSE_RETRY", "2"))
# off     : semua artikel baru dikirim ke LLM
# measure : sama dengan off, tapi LOG berapa % artikel yang tak punya kata kunci
#           discontinued (untuk memutuskan a_only dengan data)
# a_only  : artikel tanpa kata kunci discontinued TIDAK dikirim ke LLM. HATI-HATI:
#           artikel itu juga berhenti menyumbang (B) active_products_mentioned.
KMS_PREFILTER_MODE = os.getenv("KMS_PREFILTER_MODE", "measure").strip().lower()
# Kalau sebagian batch gagal, signals tetap dipakai tapi refresh diulang
# setelah sekian detik (hanya artikel yang gagal yang diekstrak lagi).
KMS_PARTIAL_RETRY_SEC = int(os.getenv("KMS_PARTIAL_RETRY_SEC", "900"))

# --- FASE 3: ekstraksi KMS "slim" (hemat input ~85%) --------------------
# full : perilaku lama (semua artikel baru dikirim utuh, maks KMS_MAX_ARTICLE_CHARS)
# slim : artikel BERKATA KUNCI discontinued -> hanya cuplikan di sekitar kata
#        kunci (+ judul) yang dikirim; artikel TANPA kata kunci -> hanya JUDUL
#        yang dikirim (cukup untuk (B) nama produk aktif). Kunci cache per
#        artikel TIDAK berubah, jadi hasil ekstraksi penuh yang sudah ada di
#        disk tetap dipakai; hanya artikel baru/berubah yang diekstrak slim.
# Ukur dulu dengan scripts/kms_audit_cache.py (tanpa API call) sebelum "slim".
# lean : (DEFAULT) hanya artikel BERKATA KUNCI discontinued yang dikirim ke LLM, itupun
#        sebagai cuplikan. Artikel lain TIDAK dikirim sama sekali (entri kosong "pf"
#        disimpan di cache supaya tidak dihitung ulang). Daftar produk AKTIF diambil
#        dari TOPIK artikel pk (nama produk, lewat kode, tanpa LLM) -- lihat
#        KMS_ACTIVE_FROM_PK. Kembali ke perilaku lama: KMS_EXTRACT_MODE=full / slim.
KMS_EXTRACT_MODE = os.getenv("KMS_EXTRACT_MODE", "lean").strip().lower()
# Topik artikel sumber "pk" = nama produk (Product Knowledge). Dipakai langsung sebagai
# kandidat produk AKTIF (discontinued tetap menang). Topik lebih panjang dari batas ini
# dianggap bukan nama produk dan dilewati. 0 = matikan.
KMS_ACTIVE_FROM_PK = os.getenv("KMS_ACTIVE_FROM_PK", "1") != "0"
# 1 = run ekstraksi KMS tanpa call LLM (semua artikel dari cache) tetap menulis 1 baris 0-token ke
# DS_BOY_AR (jenis=kms) supaya terlihat kapan KMS jalan. 0 = hanya log, tanpa baris DB.
KMS_LOG_ZERO_RUNS = os.getenv("KMS_LOG_ZERO_RUNS", "1") != "0"
KMS_PK_TOPIC_MAX_CHARS = int(os.getenv("KMS_PK_TOPIC_MAX_CHARS", "80"))
# Mode lean = prefilter a_only (artikel tanpa kata kunci tidak dikirim ke LLM)
_KMS_EFFECTIVE_PREFILTER = "a_only" if KMS_EXTRACT_MODE == "lean" else KMS_PREFILTER_MODE
# Batas kandidat produk aktif di prompt pencarian pengganti terfokus
KMS_REPLACEMENT_MAX_CANDIDATES = int(os.getenv("KMS_REPLACEMENT_MAX_CANDIDATES", "40"))
KMS_SNIPPET_RADIUS = int(os.getenv("KMS_SNIPPET_RADIUS", "300"))
KMS_SNIPPET_MAX_CHARS = int(os.getenv("KMS_SNIPPET_MAX_CHARS", "1200"))
KMS_TITLE_BATCH = int(os.getenv("KMS_TITLE_BATCH", "150"))
KMS_TITLE_MAX_CHARS = int(os.getenv("KMS_TITLE_MAX_CHARS", "160"))
# Cache hasil pencarian pengganti terfokus (LLM) per produk discontinued.
KMS_REPL_CACHE_ENABLED = os.getenv("KMS_REPL_CACHE_ENABLED", "1") != "0"

# --- FASE 2: blanket always_avoid & guard prompt ------------------------
# full          : perilaku lama (blanket penuh setiap komentar product_related)
# compact       : kalau TIDAK ada guard relevan (unknown/discontinued/family/
#                 other-brand), kirim versi ringkas (daftar SKU + 1 aturan)
# relevant_only : kalau tidak ada guard relevan, blanket dibuang total
ALWAYS_AVOID_MODE = os.getenv("ALWAYS_AVOID_MODE", "compact").strip().lower()
# Blok HARD_FACT_OVERRIDES di prompt guard HANYA dipakai field search_query
# (yang sudah dibuang). 1 = kirim lagi.
GUARD_BRAND_FACTS_ENABLED = os.getenv("GUARD_BRAND_FACTS_ENABLED", "0") != "0"

# --- FASE 3: lewati LLM guard kalau komentar TIDAK punya kandidat produk ---
# off    : perilaku lama (guard LLM untuk semua komentar yang lolos prefilter)
# shadow : hitung keputusan "tidak ada kandidat produk" di kode, TETAP panggil
#          guard LLM, lalu catat kecocokannya ([GUARD_SHADOW] / [GUARD_SHADOW_MISS]).
#          Tidak mengubah balasan. Pakai ini dulu beberapa hari.
# on     : komentar tanpa kandidat produk dilewati TANPA panggilan LLM guard.
#          Konsekuensi: intent_note (konteks makna) dan deteksi brand lain yang
#          tidak ada di daftar sistem ikut hilang untuk komentar itu.
GUARD_SKIP_MODE = os.getenv("GUARD_SKIP_MODE", "on").strip().lower()
GUARD_SKIP_FUZZY_CUTOFF = float(os.getenv("GUARD_SKIP_FUZZY_CUTOFF", "0.84"))

# --- SHORTLIST katalog di prompt guard (hemat token classify+guard) ---
# 1 = blok discontinued (BQ), discontinued notes, katalog family, dan brand lain dikirim
#     HANYA entri yang mirip komentar/caption/thread (kode, fuzzy yang sama dengan guard-skip).
#     - ada entri mirip            -> kirim entri itu saja (maks GUARD_SHORTLIST_MAX_KEEP)
#     - tak ada, tapi komentar cocok ke katalog AKTIF -> blok dikosongkan (tak relevan)
#     - tak ada kecocokan sama sekali -> daftar PENUH (kemungkinan produk tak dikenal)
#     Katalog aktif TIDAK dipangkas (dipakai untuk saran alternatif).
# 0 = perilaku lama. Catatan: bila prompt cache dinyalakan lagi, shortlist membuat teks statis
# berbeda per komentar (cache tidak akan kena) -> set 0.
GUARD_SHORTLIST = os.getenv("GUARD_SHORTLIST", "1") != "0"
GUARD_SHORTLIST_MIN_LABELS = int(os.getenv("GUARD_SHORTLIST_MIN_LABELS", "15"))
GUARD_SHORTLIST_MAX_KEEP = int(os.getenv("GUARD_SHORTLIST_MAX_KEEP", "40"))
GUARD_SHORTLIST_DF_CUT = float(os.getenv("GUARD_SHORTLIST_DF_CUT", "0.25"))

# Batas jumlah artikel pendukung yang dikirim ke pencarian replacement
# terfokus (_find_kms_based_replacement)
KMS_REPLACEMENT_SEARCH_MAX_ARTICLES = int(
    os.getenv("PRODUCT_CATALOG_KMS_REPLACEMENT_MAX_ARTICLES", "8")
)
# Artikel yang menyebut produk discontinued, dan batas karakter per artikel KHUSUS pencarian pengganti.
KMS_REPLACEMENT_RELEVANT_MAX = int(os.getenv("KMS_REPLACEMENT_RELEVANT_MAX", "3"))
KMS_REPLACEMENT_ARTICLE_CHARS = int(os.getenv("KMS_REPLACEMENT_ARTICLE_CHARS", "1000"))

# Cache sekarang nyimpen SEMUA rows (aktif + tidak aktif/discontinued),
# SUDAH DI-RESOLVE (dedup revisi berdasarkan level5 + Datetime terbaru)
CATALOG_CACHE = {}   # {brand_id: (list_of_resolved_rows, last_synced_ts)}
CATALOG_LOCK  = threading.Lock()

_bq_client = None
_bq_client_lock = threading.Lock()

# Cache hasil ekstraksi LLM atas artikel KMS (per brand). Sekarang nyimpen
# dict {"discontinued": [...], "active_mentioned": [...]} bukan cuma list
# discontinued -- lihat get_kms_product_signals().
KMS_STATUS_CACHE = {}   # {brand_id: (signals_dict, last_synced_ts)}
KMS_STATUS_LOCK = threading.Lock()

# Istilah yang muncul di KMS tetapi bukan produk/varian retail. KMS hanya
# membedakan produk aktif dan discontinued; tanpa daftar ini, nama event menu
# dapat keliru dianggap sebagai produk aktif dan lolos tanpa instruksi khusus.
_EVENT_ONLY_TERM_INSTRUCTIONS = {}


def _event_only_instruction(brand_id: str, text: str) -> str:
    """Instruksi akhir untuk istilah event yang tidak boleh diperlakukan sebagai SKU."""
    normalized_text = " ".join(str(text or "").casefold().split())
    instructions = _EVENT_ONLY_TERM_INSTRUCTIONS.get(str(brand_id or "").casefold(), {})
    return "".join(
        instruction for term, instruction in instructions.items()
        if term in normalized_text
    )

# cache artikel KMS MENTAH (sebelum ekstraksi), terpisah dari cache
# hasil ekstraksi di atas. 
KMS_ARTICLES_CACHE = {}   # {brand_id: (articles_list, last_synced_ts)}
KMS_ARTICLES_LOCK = threading.Lock()


# ===============================
# DISCONTINUED NOTES
# ===============================
# Nilai per profil dapat disimpan di product_catalog_overrides pada config.yaml.
DISCONTINUED_NOTES = {}


def _get_catalog_overrides(brand_id: str) -> dict:
    config = load_brand_config(brand_id.lower()) or {}
    overrides = config.get("product_catalog_overrides") or {}
    return overrides if isinstance(overrides, dict) else {}


_SKU_SIZE_RE = re.compile(
    r"\s+((?:\d+(?:\.\d+)?\s*X\s*)?\d+(?:\.\d+)?\s*(?:G|GR|ML|KG|L))\b(.*)$", re.I
)


def _compact_sku_labels(labels: list) -> str:
    """Kelompokkan SKU discontinued per sub-brand + nama inti, ukuran digabung.
    Info tetap lengkap (nama inti + semua ukuran), tapi ~50% lebih pendek."""
    groups: dict = {}
    plain = []
    for raw in labels:
        raw = (raw or "").strip()
        if not raw:
            continue
        head, sep, name = raw.partition(" - ")
        if not sep:
            head, name = "", raw
        m = _SKU_SIZE_RE.search(name)
        if m:
            stem = name[:m.start()].strip()
            size = re.sub(r"\s+", "", m.group(1)).upper() + (m.group(2) or "").strip()
        else:
            stem, size = name.strip(), ""
        if not head:
            plain.append(raw)
            continue
        sizes = groups.setdefault(head.strip(), {}).setdefault(stem, [])
        if size and size not in sizes:
            sizes.append(size)
    lines = []
    for head, stems in groups.items():
        items = [f"{st} [{'; '.join(sz)}]" if sz else st for st, sz in stems.items()]
        lines.append(f"- {head}: " + " | ".join(items))
    lines.extend(f"- {x}" for x in plain)
    return "\n".join(lines)


def _get_discontinued_notes(brand_id: str) -> list:
    configured = _get_catalog_overrides(brand_id).get("discontinued_notes")
    if configured is not None:
        return configured if isinstance(configured, list) else []
    return DISCONTINUED_NOTES.get(brand_id.lower(), [])


# ===============================
# DISCONTINUED LINE NOTES (generalisasi PENUH satu lini produk)
# ===============================
# BEDA dengan DISCONTINUED_NOTES di atas (yang WAJIB nama SKU/varian
# SPESIFIK -- dipakai untuk kasus satu lini yang CAMPUR aktif+discontinued,
# supaya LLM TIDAK menggeneralisasi): entri di sini justru KEBALIKANNYA --
# nama lini yang SELURUH varian rasa/turunannya (termasuk yang tidak
# disebut eksplisit satu-satu) sudah discontinued.
#
# Konkretnya, untuk entri di sini:
#   - Instruksi anti-generalisasi (yang biasanya bilang "jangan anggap
#     varian lain ikut discontinued cuma karena nama lini sama") DI-OVERRIDE
#     KHUSUS untuk nama-nama ini. LLM classifier & generator WAJIB anggap
#     SEMUA varian rasa di bawah nama lini ini sebagai discontinued juga.
#   - Dipakai juga untuk MENYARING sinyal aktif (current_labels/
#     EXTRA_ACTIVE_PRODUCTS/KMS active_mentioned/family_variants): varian
#     apa pun yang namanya mengandung salah satu entri di sini tidak boleh
#     lolos jadi sinyal aktif, supaya data BQ/KMS yang belum ke-update
#     per-SKU tidak bikin classifier ragu-ragu.
#
# key harus PERSIS sama dengan brand_id.
DISCONTINUED_LINE_NOTES = {}


def _get_discontinued_line_notes(brand_id: str) -> list:
    configured = _get_catalog_overrides(brand_id).get("discontinued_line_notes")
    if configured is not None:
        return configured if isinstance(configured, list) else []
    return DISCONTINUED_LINE_NOTES.get(brand_id.lower(), [])


def _matches_discontinued_line(name: str, line_notes: list) -> bool:
    if not name or not line_notes:
        return False
    name_lower = name.lower()
    return any(ln.lower() in name_lower for ln in line_notes)


# ===============================
# EXTRA ACTIVE PRODUCTS (config override)
# ===============================
EXTRA_ACTIVE_PRODUCTS = {}


def _get_extra_active_products(brand_id: str) -> list:
    configured = _get_catalog_overrides(brand_id).get("extra_active_products")
    if configured is not None:
        return configured if isinstance(configured, list) else []
    return EXTRA_ACTIVE_PRODUCTS.get(brand_id.lower(), [])


# ===============================
# REPLACEMENT NOTES (config override)
# ===============================
# key harus PERSIS sama dengan brand_id. Value: dict {nama_discontinued:
# [daftar_nama_pengganti]}. Hardcode di sini SELALU jadi prioritas tertinggi
# -- kalau KMS juga menemukan pengganti untuk produk yang sama, hasil KMS
# hanya dipakai untuk MELENGKAPI (bukan menimpa) entri yang sudah ada di sini.
REPLACEMENT_NOTES = {}


def _get_replacement_notes(brand_id: str) -> dict:
    # Return copy supaya pemanggil bebas modifikasi (mis. menggabungkan hasil
    # KMS) tanpa mengubah dict module-level.
    configured = _get_catalog_overrides(brand_id).get("replacement_notes")
    if configured is None:
        configured = REPLACEMENT_NOTES.get(brand_id.lower(), {})
    if not isinstance(configured, dict):
        return {}
    return {
        key: list(value)
        for key, value in configured.items()
        if isinstance(value, list)
    }

# ===============================
# PRODUCT ALIAS MAP (sinonim nama SEBAGIAN varian dalam brand yang sama)
# ===============================
# key harus PERSIS sama dengan brand_id. Value: list of dict
# {"aliases": [nama1, nama2, ...], "note": "penjelasan kenapa ini sinonim/beda"}
# Dipakai untuk kasih tau LLM classifier mana nama yang BOLEH dianggap sama
# (sinonim penulisan) vs mana yang MIRIP TAPI SEBENARNYA SKU BERBEDA (harus
# dipisah, jangan disamakan).
PRODUCT_ALIAS_MAP = {}


def _get_product_alias_map(brand_id: str) -> list:
    configured = _get_catalog_overrides(brand_id).get("product_aliases")
    if configured is not None:
        return configured if isinstance(configured, list) else []
    return PRODUCT_ALIAS_MAP.get(brand_id.lower(), [])


def _format_alias_block(brand_id: str) -> str:
    entries = _get_product_alias_map(brand_id)
    if not entries:
        return "(tidak ada catatan alias khusus untuk brand ini)"
    lines = []
    for e in entries:
        alias_str = " = ".join(e["aliases"])
        line = f"- {alias_str}"
        if e.get("distinct_from"):
            line += f" | BUKAN SAMA DENGAN: {', '.join(e['distinct_from'])}"
        line += f" ({e['note']})"
        lines.append(line)
    return "\n".join(lines)

_BQ_FAST_FAIL_RETRY = Retry(total=1, connect=1, read=1, backoff_factor=0.3)
_BQ_REFRESH_TIMEOUT_SEC = 10


def _build_fast_fail_bq_session(credentials):
    inner_session = requests.Session()
    inner_session.mount("https://", HTTPAdapter(max_retries=_BQ_FAST_FAIL_RETRY))
    inner_session.mount("http://", HTTPAdapter(max_retries=_BQ_FAST_FAIL_RETRY))

    authed_session = AuthorizedSession(
        credentials,
        refresh_timeout=_BQ_REFRESH_TIMEOUT_SEC,
        auth_request=GoogleAuthRequest(session=inner_session),
    )
    authed_session.mount("https://", HTTPAdapter(max_retries=_BQ_FAST_FAIL_RETRY))
    authed_session.mount("http://", HTTPAdapter(max_retries=_BQ_FAST_FAIL_RETRY))
    return authed_session


_BQ_SCOPES = ["https://www.googleapis.com/auth/bigquery"]


def _get_bq_client():
    global _bq_client
    if _bq_client is None:
        with _bq_client_lock:
            if _bq_client is None:
                logger.info(
                    f"[ProductCatalog] PRODUCT_CATALOG_BQ_CREDENTIALS_PATH env var = "
                    f"{BQ_CREDENTIALS_PATH!r}"
                )
                if BQ_CREDENTIALS_PATH:
                    file_exists = os.path.exists(BQ_CREDENTIALS_PATH)
                    logger.info(
                        f"[ProductCatalog]File credential {'DITEMUKAN' if file_exists else 'TIDAK DITEMUKAN'} "
                        f"di path: {BQ_CREDENTIALS_PATH}"
                    )
                    if not file_exists:
                        logger.warning(
                            "[ProductCatalog] Env var ke-set TAPI file-nya gak ada di container -> "
                            "kemungkinan besar file JSON key belum ke-bundle/mount ke image, "
                            "atau path-nya salah. Akan tetap dicoba, error asli akan muncul di bawah."
                        )
                else:
                    logger.warning(
                        "[ProductCatalog] PRODUCT_CATALOG_BQ_CREDENTIALS_PATH KOSONG/None -> "
                        "kemungkinan besar .env gak ke-deploy ke Cloud Run. Fallback ke ADC."
                    )

                if BQ_CREDENTIALS_PATH:
                    credentials = service_account.Credentials.from_service_account_file(
                        BQ_CREDENTIALS_PATH,
                        scopes=_BQ_SCOPES,
                    )
                else:
                    credentials, _ = google.auth.default(scopes=_BQ_SCOPES)

                _bq_client = bigquery.Client(
                    credentials=credentials,
                    project=BQ_PROJECT_ID,
                    _http=_build_fast_fail_bq_session(credentials),
                )
                logger.info(
                    f"[ProductCatalog] BQ client dibuat (kredensial="
                    f"{'service account file' if BQ_CREDENTIALS_PATH else 'ADC'}, "
                    f"project={BQ_PROJECT_ID}) dengan fast-fail session "
                    f"(refresh_timeout={_BQ_REFRESH_TIMEOUT_SEC}s, retry dibatasi) "
                    f"biar koneksi basi cepat kedeteksi & diserahkan ke retry wrapper."
                )
    return _bq_client


def _execute_bq_query(query: str, job_config=None):
    """
    Helper terpusat buat semua pemanggilan _get_bq_client().query(...).result().

    KENAPA INI ADA: _bq_client adalah singleton yang dipertahankan lama
    (bukan dibuat ulang tiap request) supaya hemat panggilan /token ke
    Google OAuth. Tapi konsekuensinya, kalau instance Cloud Run kena CPU
    throttling (CPU cuma dialokasikan pas serving request aktif), koneksi
    TLS yang dipegang singleton ini bisa jadi basi saat idle -- request
    berikutnya yang reuse koneksi itu akan gagal dengan SSLError
    (termasuk SSLEOFError) sebelum sempat manggil BigQuery sama sekali.

    sebelumnya cuma nangkep requests.exceptions.SSLError dan
    retry SEKALI. Dari log produksi ketahuan itu gak cukup -- SSLError
    bisa muncul di LEBIH DARI SATU layer berbeda dalam satu window
    kegagalan yang sama: bukan cuma pas query BQ-nya sendiri, tapi juga
    pas proses reset client butuh refresh /token atau cek
    /allowedLocations ke Google, yang exception-nya belum tentu persis
    requests.exceptions.SSLError (bisa juga ssl.SSLError/SSLEOFError
    mentah, atau ConnectionError/TimeoutError tergantung layer transport
    google-auth yang kena). Retry tunggal gampang gagal lagi kalau
    network lagi ada blip beberapa detik (mis. pasca worker cold-start).
    Sekarang: retry sampai 3x total dengan reset client + backoff pendek
    tiap percobaan, dan exception yang ditangkap diperluas ke semua tipe
    error transport/SSL yang relevan supaya percobaan ke-2/ke-3 juga
    kena tangkap kalau gagal lagi (bukan cuma percobaan pertama).
    """
    global _bq_client

    TRANSIENT_ERRORS = (
        requests.exceptions.SSLError,
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        ssl.SSLError,
        ConnectionError,
        TimeoutError,
        OSError,
        # BARU: sebelumnya cuma exception transport/SSL level requests/ssl
        # yang di-retry -- error dari BigQuery API sendiri (dibalikin
        # SETELAH request-nya sukses sampai ke server, jadi TIDAK lewat
        # requests.exceptions apapun) sama sekali tidak pernah di-retry
        # meski sifatnya transient. Ini persis gap yang sama dengan bug
        # 429 yang sudah dibenerin di get_my_ig_username() (services/
        # comment_service.py) -- rate limit/kapasitas sesaat ketelan
        # sebagai "gagal permanen" padahal harusnya cukup di-retry.
        google_exceptions.TooManyRequests,       # 429 quota/rate limit
        google_exceptions.ServiceUnavailable,    # 503
        google_exceptions.InternalServerError,   # 500
        google_exceptions.BadGateway,            # 502
        google_exceptions.DeadlineExceeded,      # 504-equivalent
    )
    # SENGAJA TIDAK termasuk: BadRequest/Forbidden/NotFound/Unauthorized,
    # dll -- itu biasanya config/permission/query salah (mis. kredensial
    # invalid, query malformed, keyword brand kosong), retry 3x TIDAK akan
    # menolong dan cuma nunda kegagalan yang memang harus di-surface segera.

    MAX_ATTEMPTS = 3
    last_exc = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if job_config is not None:
                return _get_bq_client().query(query, job_config=job_config).result()
            return _get_bq_client().query(query).result()
        except TRANSIENT_ERRORS as e:
            last_exc = e
            if attempt < MAX_ATTEMPTS:
                backoff = 0.5 * attempt
                logger.warning(
                    f"[ProductCatalog] Error transient ({type(e).__name__}) percobaan "
                    f"{attempt}/{MAX_ATTEMPTS} (koneksi BQ singleton basi, network blip, "
                    f"atau rate-limit/kapasitas BQ sesaat) -- reset _bq_client, "
                    f"tunggu {backoff}s, retry. error={e!r}"
                )
                with _bq_client_lock:
                    _bq_client = None
                time.sleep(backoff)
            else:
                logger.warning(
                    f"[ProductCatalog] Error transient ({type(e).__name__}) gagal terus "
                    f"setelah {MAX_ATTEMPTS} percobaan -- menyerah, biarkan caller "
                    f"fallback ke cache lama. error={e!r}"
                )
    raise last_exc or RuntimeError("BigQuery query failed without an exception detail")


# ===============================
# EXCLUSION CHECK
# ===============================
def is_product_catalog_applicable(brand_id: str) -> bool:
    return brand_id.lower() not in EXCLUDED_FROM_PRODUCT_CATALOG


# ===============================
# FETCH DARI BIGQUERY
# ===============================
_CONCAT_EXPR = """CONCAT(
    IFNULL(CAST(txtprodukid AS STRING), ''), ' ',
    IFNULL(level1, ''), ' ',
    IFNULL(level2, ''), ' ',
    IFNULL(level3, ''), ' ',
    IFNULL(level4, ''), ' ',
    IFNULL(level5, ''), ' ',
    IFNULL(category, ''), ' ',
    IFNULL(CAST(txtitem_code AS STRING), ''), ' ',
    IFNULL(CAST(gramasi AS STRING), '')
)"""


def _fetch_products(level_brand_keywords: list) -> list:
    conditions = []
    params = []
    for i, kw in enumerate(level_brand_keywords):
        param_name = f"kw{i}"
        conditions.append(f"LOWER({_CONCAT_EXPR}) LIKE @{param_name}")
        params.append(bigquery.ScalarQueryParameter(param_name, "STRING", f"%{kw.lower()}%"))

    where_clause = " AND ".join(conditions)

    # ambil bolaktif '0' DAN '1'. Baris '1' TIDAK dipakai sebagai sinyal
    # produk AKTIF (sumber status aktif tetap hanya PK/FAQ/KMS -- bolaktif='1' di
    # BQ bisa stale). Gunanya SEMATA-MATA untuk membatalkan baris '0' yang
    # ternyata cuma SNAPSHOT REVISI LAMA dari SKU yang sama (mis.
    # "... CHOCOLATE 180 G (R15)" @2019 vs "... CHOCOLATE 180G" @2026):
    # _resolve_latest_status_per_product() memilih Datetime terbaru per identitas
    # SKU, lalu get_products_catalog() membuang sisa baris '1' supaya kontrak
    # "isinya hanya produk discontinued" tetap utuh.
    query = f"""
        SELECT DISTINCT level1, level2, level3, level4, level5, bolaktif, Datetime
        FROM `{BQ_PRODUCT_TABLE}`
        WHERE bolaktif IN ('0', '1') AND {where_clause}
    """

    job_config = bigquery.QueryJobConfig(query_parameters=params)

    # ── FIX: SSL EOF pada koneksi BQ yang stale ──
    # Lihat docstring _execute_bq_query() untuk penjelasan lengkap.
    rows = _execute_bq_query(query, job_config=job_config)

    result = []
    for r in rows:
        row_dt = r.Datetime
        if row_dt is not None and row_dt.tzinfo is None:
            row_dt = row_dt.replace(tzinfo=timezone.utc)

        result.append({
            "level1": (r.level1 or "").strip(),
            "level2": (r.level2 or "").strip(),
            "level3": (r.level3 or "").strip(),
            "level4": (r.level4 or "").strip(),
            "level5": (r.level5 or "").strip(),
            "bolaktif": (str(r.bolaktif).strip() if r.bolaktif is not None else ""),
            "datetime": row_dt,
        })
    return result


# ===============================
# RESOLUSI REVISI SKU (suffix "(R..)") -- level5 sebagai key
# ===============================
_REVISION_SUFFIX_RE = re.compile(r"\s*\(R\d+\)\s*$", re.IGNORECASE)
_SKU_UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(GRAM|GR|G|ML|LT|L)\b", re.IGNORECASE)


def _sku_identity_key(name: str) -> str:
    """Normalize revision suffixes, case, spaces and common size-unit spelling."""
    value = _normalize_sku_name(name).upper()
    def _unit(match):
        unit = match.group(2).upper()
        unit = "G" if unit in ("GRAM", "GR", "G") else ("L" if unit in ("LT", "L") else unit)
        return match.group(1).replace(",", ".") + unit
    value = _SKU_UNIT_RE.sub(_unit, value)
    return re.sub(r"\s+", " ", value).strip()


def _product_match_tokens(value: str) -> set:
    tokens = set(re.findall(r"[a-z]+|\d+", _sku_identity_key(value).casefold()))
    return tokens - {"g", "gr", "gram", "grams", "ml", "l", "lt"}


def _status_name_core_tokens(value: str) -> set:
    """Tokens that identify a product/variant, excluding size numbers and units."""
    return {
        token for token in re.findall(r"[a-z]+", _sku_identity_key(value).casefold())
        if token not in {"g", "gr", "gram", "grams", "ml", "l", "lt"}
    }


# Ukuran/gramasi yang DISEBUT di sebuah teks. _status_name_core_tokens sengaja
# membuang ukuran supaya '180 G' dan '180G' jadi identitas yang sama; di sisi
# lain, ukuran yang disebut user justru bukti bahwa sebutannya SPESIFIK dan
# bukan sebutan tingkat lini. Dipakai sebagai pembuka pagar ambiguitas.
_SKU_SIZE_MENTION_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(GRAM|GR|G|ML|LT|L|KG)\b", re.IGNORECASE
)
_SKU_UNIT_ALIAS = {"gram": "g", "gr": "g", "lt": "l"}


def _sku_size_mentions(value: str) -> set:
    out = set()
    for match in _SKU_SIZE_MENTION_RE.finditer(value or ""):
        unit = match.group(2).casefold()
        out.add((match.group(1).replace(",", "."), _SKU_UNIT_ALIAS.get(unit, unit)))
    return out


def _resolve_explicit_discontinued_match(text: str, discontinued_names: list,
                                          active_names: list,
                                           identity_names: list | None = None) -> str:
    """Resolve an explicit SKU/variant mention; never infer family status.

    KENAPA BUKAN LAGI "cocokkan ke daftar discontinued, lalu batalkan kalau ada
    SKU AKTIF yang superset":

    Aturan superset itu menyamakan "token lebih banyak" dengan "varian turunan
    yang lebih spesifik". Asumsi itu salah DUA ARAH, dan menambal satu arah
    selalu merusak arah lain:

      1. Label luas menelan SKU lain. 'brand_3 ALMOND SOYA' (mati) tokennya
         subset dari 'brand_3 LACTAMOM ALMOND SOYA' (hidup) -> Lactamom ikut
         dicap mati begitu katalog aktif kebetulan kosong.
      2. "Saudara" dianggap turunan lalu membatalkan. 'brand_3 MOMMY UHT
         ALMOND SOYA' (lini UHT) tokennya superset dari 'brand_3 MOMMY ALMOND
         SOYA' (mati) -> status mati ikut dibatalkan walau UHT produk lain.

    Gantinya: cocokkan teks ke SELURUH identitas SKU yang diketahui ADA
    (identity_names: baris BQ '0' MAUPUN '1'), lalu yang PALING SPESIFIK yang
    menentukan status. Tidak ada lagi pembatalan oleh superset, jadi arah 2
    tertutup; dan label luas kalah oleh SKU yang lebih spesifik, jadi arah 1
    tertutup -- keduanya TANPA bergantung pada katalog aktif yang sedang
    bermasalah.

    PENTING: identity_names hanya menjawab "SKU ini ADA", BUKAN "SKU ini
    aktif". Baris BQ bolaktif='1' tetap TIDAK BOLEH jadi bukti aktif; status
    aktif tetap hanya dari PK/KMS/catatan manual. Kalau identity_names tidak
    diisi, fungsi ini memakai active_names sebagai pool supaya pemanggil lama
    tidak berubah perilakunya.
    """
    comment_tokens = _status_name_core_tokens(text or "")
    if not comment_tokens:
        return ""

    def _pairs(names):
        out, seen = [], set()
        for raw in names or []:
            name = str(raw or "").strip()
            if not name:
                continue
            tokens = frozenset(_status_name_core_tokens(name))
            if not tokens:
                continue
            key = (name.casefold(), tokens)
            if key in seen:
                continue
            seen.add(key)
            out.append((name, tokens))
        return out

    disc_pairs = _pairs(discontinued_names)
    disc_idents = {tokens for _n, tokens in disc_pairs}
    pool_pairs = _pairs(identity_names if identity_names is not None else active_names)

    # Kandidat = SKU mana pun yang SELURUH tokennya disebut di teks.
    candidates = [
        (len(tokens), tokens, name)
        for name, tokens in (disc_pairs + pool_pairs)
        if tokens.issubset(comment_tokens)
    ]
    if not candidates:
        return ""

    best_n = max(c[0] for c in candidates)
    best = [c for c in candidates if c[0] == best_n]
    winner_tokens = best[0][1]
    winner_names = sorted({c[2] for c in best}, key=lambda s: s.casefold())
    is_discontinued = winner_tokens in disc_idents

    # Ukuran yang disebut user dan cocok dengan SKU pemenang menandakan sebutan
    # SPESIFIK (mis. "almond soya 200gr"), bukan sebutan tingkat lini -- pagar
    # ambiguitas di bawah tidak boleh menahannya.
    text_sizes = _sku_size_mentions(text)
    size_pinned = bool(text_sizes) and any(
        text_sizes & _sku_size_mentions(name) for name in winner_names
    )

    if not size_pinned:
        # Sebutan tingkat lini: masih ada SKU turunan yang memperpanjang nama
        # pemenang dengan token yang TIDAK disebut user. Kalau turunan itu
        # berbeda-beda statusnya, jangan klaim apa pun secara blanket.
        descendant_states = {
            tokens in disc_idents
            for _name, tokens in pool_pairs
            if tokens > winner_tokens
        }
        if len(descendant_states) > 1:
            return ""

    return winner_names[0] if is_discontinued else ""


def _build_product_status(discontinued_names: list, active_names: list,
                          identity_names: list | None = None) -> dict:
    """
    Rakit paket status produk untuk dioper ke rag_service.search_context().

    Dipakai rag_service untuk MEMBUANG item retrieval yang topiknya milik SKU
    discontinued, lalu mempromosikan item milik SKU aktif sebagai penggantinya
    -- semuanya dari kandidat yang SUDAH ada, tanpa retrieval/embedding tambahan.

    Kenapa dioper sebagai data, bukan rag_service meng-import modul ini:
    menghindari import silang (comment_service sudah memakai keduanya). Fungsi
    tokenizer-nya ikut dititipkan supaya aturan tokenisasi TIDAK terduplikasi di
    dua file dan tidak bisa menyimpang diam-diam.

    Bentuk:
        {"tokenize": callable, "discontinued": [(nama, frozenset)],
         "sizes": callable, "active": [...], "identity": [...]}

    "sizes" dititipkan dengan alasan yang sama seperti "tokenize": aturannya
    tidak boleh terduplikasi di rag_service lalu menyimpang diam-diam.

    "identity" = SELURUH SKU yang diketahui ADA di katalog BQ (baris '0' dan
    '1'). Ini HANYA menjawab "SKU ini ada", BUKAN "SKU ini aktif" -- bolaktif
    ='1' tetap tidak boleh jadi bukti aktif. Gunanya: supaya gerbang status di
    rag_service bisa memilih kecocokan PALING SPESIFIK, sehingga label luas
    yang mati tidak menelan SKU lain dan SKU "saudara" tidak membatalkan status
    mati milik SKU lain (lihat penjelasan dua arah di
    _resolve_explicit_discontinued_match).

    CATATAN CAKUPAN: DISCONTINUED_LINE_NOTES (generalisasi satu lini penuh)
    sengaja TIDAK diikutkan di sini. Bentuknya kalimat/alias (mis. "X / Y"),
    bukan nama SKU -- tokennya tidak akan pernah jadi subset topik mana pun,
    jadi kalau dipaksa masuk hanya akan jadi entri mati yang menyesatkan. Lini
    semacam itu sudah ditangani _matches_discontinued_line(), yang memindahkan
    label aktif yang cocok ke daftar discontinued SEBELUM fungsi ini dipanggil.
    """
    def _entries(names):
        out = []
        seen = set()
        for raw in names or []:
            name = str(raw or "").strip()
            if not name:
                continue
            tokens = frozenset(_status_name_core_tokens(name))
            if not tokens:
                continue
            key = (name.casefold(), tokens)
            if key in seen:
                continue
            seen.add(key)
            out.append((name, tokens))
        return out

    return {
        "tokenize": _status_name_core_tokens,
        "sizes": _sku_size_mentions,
        "discontinued": _entries(discontinued_names),
        "active": _entries(active_names),
        "identity": _entries(identity_names or []),
    }


def _pk_evidence_supersedes_bq_row(product_row: dict, pk_articles: list, active_names: list) -> bool:
    """Only supersede a BQ inactive SKU with newer, explicit PK content evidence."""
    product_name = str(product_row.get("level5") or product_row.get("level4") or "").strip()
    product_tokens = _product_match_tokens(product_name)
    bq_updated = product_row.get("datetime")
    if not product_tokens or not bq_updated:
        return False
    if bq_updated.tzinfo is None:
        bq_updated = bq_updated.replace(tzinfo=timezone.utc)

    active_token_sets = [
        _product_match_tokens(name) for name in (active_names or [])
        if _product_match_tokens(name)
    ]
    if not active_token_sets:
        return False

    for article in pk_articles or []:
        content = str(article.get("content") or "")
        article_updated = _parse_pk_last_update(content)
        if not article_updated or article_updated <= bq_updated:
            continue
        content_tokens = _product_match_tokens(content)
        if not product_tokens.issubset(content_tokens):
            continue
        if any(active_tokens.issubset(product_tokens) and active_tokens.issubset(content_tokens)
               for active_tokens in active_token_sets):
            return True
    return False


# Nama bulan Indonesia + Inggris, bentuk penuh & singkat. Dipakai supaya
# parsing tanggal TIDAK bergantung locale proses: %B/%b pada locale C hanya
# mengenal nama bulan Inggris, sehingga "Juni"/"Agustus"/"Oktober"/"Desember"
# dari isi PK selalu gagal diparse.
_MONTH_NAMES = {
    "januari": 1, "january": 1, "jan": 1,
    "februari": 2, "february": 2, "feb": 2, "peb": 2,
    "maret": 3, "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "mei": 5, "may": 5,
    "juni": 6, "june": 6, "jun": 6,
    "juli": 7, "july": 7, "jul": 7,
    "agustus": 8, "august": 8, "agu": 8, "ags": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9,
    "oktober": 10, "october": 10, "okt": 10, "oct": 10,
    "november": 11, "nopember": 11, "nov": 11,
    "desember": 12, "december": 12, "des": 12, "dec": 12,
}

# TANPA '^'. Lihat penjelasan di _parse_pk_last_update().
_PK_LAST_UPDATE_RE = re.compile(
    r"Last\s+update\s*:\s*(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})"
    r"(?:\s*,\s*(\d{1,2}):(\d{2}))?",
    re.IGNORECASE,
)


def _parse_pk_last_update(content: str):
    """
    Ambil tanggal "Last update" dari isi artikel PK.

    CHANGE -- memperbaiki DUA bug yang membuat fungsi ini SELALU return None,
    sehingga _pk_evidence_supersedes_bq_row() tidak pernah bisa menyala:

      1. Pola lama memakai '^' (awal baris). Tapi isi PK ditulis ke pk.json
         lewat faq_sync.clean_explanation() -> clean_text_structure(), yang
         meratakan SEMUA newline jadi spasi (kecuali sebelum bullet). Jadi
         "Last update" tidak pernah berada di awal baris. '^' dilepas.
      2. Pola lama memakai datetime.strptime dengan %B/%b yang BERGANTUNG
         LOCALE. Pada locale C hanya nama bulan Inggris dikenal, sehingga
         tanggal berbahasa Indonesia selalu ValueError. Nama bulan sekarang
         dipetakan eksplisit lewat _MONTH_NAMES.

    Kalau satu artikel memuat beberapa "Last update", dipakai yang PERTAMA
    yang bisa diparse (sama seperti perilaku lama); kemunculan dengan nama
    bulan/tanggal tidak valid dilewati, bukan membatalkan seluruh pencarian.
    """
    for m in _PK_LAST_UPDATE_RE.finditer(content or ""):
        month = _MONTH_NAMES.get(m.group(2).lower())
        if not month:
            continue
        try:
            return datetime(
                int(m.group(3)), month, int(m.group(1)),
                int(m.group(4) or 0), int(m.group(5) or 0),
                tzinfo=timezone.utc,
            )
        except ValueError:
            continue
    return None


def _normalize_sku_name(name: str) -> str:
    """
    Hapus suffix revisi seperti '(R23)' atau '(R15)' di akhir nama SKU.
    Suffix ini menandakan revisi/perubahan komposisi, BUKAN produk berbeda
    -- jadi SKU sebelum & sesudah revisi harus dikenali sebagai satu
    identitas produk yang sama saat di-group.
    """
    return _REVISION_SUFFIX_RE.sub("", name or "").strip()


def _resolve_latest_status_per_product(rows: list) -> list:
    """
    sejak BQ hanya mengambil baris bolaktif='0', fungsi ini
    sekarang murni untuk dedup ANTAR REVISI DISCONTINUED dari produk yang
    sama (mis. 2 baris discontinued dengan suffix "(R23)" vs "(R24)" di
    level5) -- bukan lagi untuk resolve konflik "aktif vs tidak aktif"
    seperti sebelumnya, karena baris aktif memang tidak diambil lagi dari
    BQ. Tetap dipertahankan: satu produk bisa muncul sebagai beberapa baris
    (versi sebelum & sesudah revisi komposisi, ditandai suffix '(R..)' di
    akhir nama), dengan Datetime yang berbeda-beda tergantung kapan baris
    itu terakhir disinkron ke BQ.

    JANGAN asumsikan versi ber-'(R..)' otomatis lebih baru -- SKU lama
    (tanpa suffix) bisa saja punya Datetime yang justru lebih baru,
    tergantung kapan datanya diproses ulang di sumbernya.

    Key pencocokan pakai level5 SAJA (bukan level4+level5) -- level5 di
    data ini sudah berupa nama lengkap & deskriptif (brand+varian+ukuran),
    jadi sudah unik dengan sendirinya. level4 dipakai HANYA sebagai
    fallback kalau level5 kosong.

    Untuk tiap grup (produk yang sama), ambil HANYA baris dengan Datetime
    TERBARU sebagai representasi tunggal status produk itu -- baris lain
    di grup yang sama (snapshot lama) diabaikan sepenuhnya, supaya bolaktif
    gak konflik antar revisi dari produk yang sebenarnya sama.
    """
    groups = {}
    for r in rows:
        raw_level5 = r.get("level5", "") or r.get("level4", "")
        if not raw_level5:
            continue

        norm_key = _sku_identity_key(raw_level5)
        dt = r.get("datetime")
        existing = groups.get(norm_key)

        if existing is None:
            groups[norm_key] = r
        else:
            existing_dt = existing.get("datetime")
            if dt and (not existing_dt or dt > existing_dt):
                groups[norm_key] = r

    resolved = list(groups.values())

    return resolved


def _catalog_labels(rows: list, limit: int = MAX_CATALOG_ITEMS_IN_PROMPT):
    """
    Ubah raw rows (yang SUDAH di-resolve revisinya) jadi daftar nama produk
    untuk prompt LLM. Prioritas level4+level5, fallback ke level3/2/1.

    level5 sekarang dilewatkan _normalize_sku_name() dulu sebelum
    dijadikan label -- supaya suffix revisi teknis semacam "(R23)" tidak
    ikut jadi noise saat LLM classifier mencocokkan penyebutan customer
    (yang hampir tidak pernah menyebut kode revisi) ke label katalog.

    Return (labels: list[str], truncated: bool)
    """
    labels = set()
    for r in rows:
        level4 = r.get("level4", "")
        level5 = _normalize_sku_name(r.get("level5", ""))
        if level4 and level5:
            labels.add(f"{level4} - {level5}")
        elif level4:
            labels.add(level4)
        elif level5:
            labels.add(level5)
        else:
            for lvl in ("level3", "level2", "level1"):
                v = r.get(lvl, "")
                if v:
                    labels.add(v)
                    break

    sorted_labels = sorted(labels)
    truncated = len(sorted_labels) > limit
    return sorted_labels[:limit], truncated


def _group_variants_by_family(rows: list) -> dict:
    """
    Group rows (SUDAH di-resolve revisinya) berdasarkan level4 (nama lini
    produk), pisahkan level5 mana yang masih aktif vs discontinued dalam
    satu lini yang sama. Dipakai supaya instruksi ke LLM eksplisit: kalau
    satu varian dalam sebuah lini discontinued, varian LAIN dalam lini yang
    sama yang masih aktif TIDAK ikut dianggap discontinued.

    Return: {level4: {"active": [level5,...], "discontinued": [level5,...]}}
    """
    families = {}
    for r in rows:
        level4 = r.get("level4", "")
        level5 = r.get("level5", "") or level4
        if not level4:
            continue
        fam = families.setdefault(level4, {"active": set(), "discontinued": set()})
        key = "active" if r.get("bolaktif") == "1" else "discontinued"
        fam[key].add(level5)

    # set -> sorted list biar deterministik & gampang di-log/format
    return {
        level4: {
            "active": sorted(v["active"]),
            "discontinued": sorted(v["discontinued"]),
        }
        for level4, v in families.items()
        # hanya lini yang PUNYA campuran aktif+discontinued yang relevan
        # untuk instruksi "jangan generalisasi ke seluruh lini"
        if v["active"] and v["discontinued"]
    }


# ===============================
# CACHE GET/REFRESH (BQ) -- sekarang menyimpan rows yang SUDAH di-resolve
# ===============================
def get_products_catalog(brand_id: str) -> list:
    """
    karena _fetch_products() sekarang hanya query bolaktif='0',
    SEMUA rows yang dikembalikan di sini adalah produk DISCONTINUED (sudah
    di-resolve, dedup revisi berdasarkan level5+Datetime terbaru). Nama
    fungsi & cache dipertahankan apa adanya untuk minim perubahan pemanggil,
    tapi secara isi ini sekarang == "katalog discontinued brand_id dari BQ".
    Katalog AKTIF brand_id TIDAK lagi berasal dari sini -- lihat
    get_kms_product_signals() untuk sumber aktif (KMS + hardcode).

    Kalau cache kosong/expired, fetch ulang dari BigQuery lalu resolve.
    Fail-safe: kalau fetch gagal, pakai cache lama (stale) kalau ada, kalau
    gak ada return list kosong (fail-open di caller).
    """
    now_ts = time.time()

    with CATALOG_LOCK:
        cached = CATALOG_CACHE.get(brand_id)
        if cached and (now_ts - cached[1] < CATALOG_TTL):
            return cached[0]

    brand_config = load_brand_config(brand_id) or {}
    level_brand_keywords = brand_config.get("level_brand")

    if not level_brand_keywords:
        logger.warning(f"[ProductCatalog] level_brand tidak diset untuk brand={brand_id}")
        return []

    if isinstance(level_brand_keywords, str):
        level_brand_keywords = [level_brand_keywords]

    try:
        raw_rows = _fetch_products(level_brand_keywords)
        resolved_rows = _resolve_latest_status_per_product(raw_rows)

        # baris yang status TERBARU-nya bukan '0' dibuang di sini.
        # (1) Kontrak fungsi ini tetap "isinya hanya produk discontinued", jadi
        #     pemanggil hilir (current_labels / active_rows dkk) tidak berubah.
        # (2) bolaktif='1' TIDAK boleh jadi sinyal produk aktif karena bisa stale;
        #     perannya hanya mengalahkan snapshot revisi lama di langkah resolve.
        n_superseded = sum(1 for r in resolved_rows if r.get("bolaktif") != "0")
        discontinued_rows = [r for r in resolved_rows if r.get("bolaktif") == "0"]

        with CATALOG_LOCK:
            CATALOG_CACHE[brand_id] = (discontinued_rows, now_ts)

        logger.info(
            f"[ProductCatalog] Synced {len(raw_rows)} raw rows -> {len(resolved_rows)} "
            f"resolved -> {len(discontinued_rows)} discontinued untuk brand={brand_id} "
            f"| {n_superseded} SKU dibatalkan (punya baris lebih baru) "
            f"| keywords={level_brand_keywords}"
        )
        return discontinued_rows
    except Exception as e:
        # NOTE diagnosa: kalau brand ini gagal TERUS di SETIAP percobaan
        # (bukan cuma sesaat) dan exception-nya BUKAN salah satu dari
        # TRANSIENT_ERRORS di atas (jadi gak pernah masuk hitungan retry
        # 3x, langsung gagal di percobaan pertama tiap kali) -- itu tanda
        # kuat masalahnya bukan network/rate-limit, tapi sesuatu yang
        # menetap: kredensial/permission BQ untuk brand ini, atau
        # `level_brand` di config brand ini kosong/salah sehingga query
        # yang dibentuk _fetch_products() malformed. Detail exception di
        # bawah (type + pesan asli dari google-cloud-bigquery) seharusnya
        # cukup untuk membedakan; kalau CATALOG_CACHE brand ini belum
        # pernah terisi sama sekali sebelumnya, TIDAK ADA fallback stale
        # yang bisa dipakai (return [] terus, fail-open di caller).
        cache_state = "ADA (stale)" if CATALOG_CACHE.get(brand_id) else "KOSONG (belum pernah sukses sama sekali)"
        logger.exception(
            f"[ProductCatalog] Fetch gagal untuk brand={brand_id} | keywords={level_brand_keywords} | "
            f"exception_type={type(e).__name__} | cache_lama={cache_state} | fallback ke cache lama"
        )
        with CATALOG_LOCK:
            cached = CATALOG_CACHE.get(brand_id)
        return cached[0] if cached else []


def get_active_products(brand_id: str) -> list:
    """
    DEPRECATED sebagai sumber katalog aktif: BQ tidak lagi mengambil baris
    bolaktif='1', jadi fungsi ini SELALU return list kosong sekarang.
    Dipertahankan (bukan dihapus) supaya pemanggil lama di luar file ini
    (kalau ada) tidak langsung crash dengan AttributeError -- tapi kalau
    ada modul lain yang masih bergantung pada fungsi ini untuk dapat
    katalog aktif, HARUS diganti ke get_kms_product_signals(brand_id,
    api_key)["active_mentioned"] (+ _get_extra_active_products(brand_id)
    kalau perlu hardcode override juga).
    """
    logger.warning(
        f"[ProductCatalog] get_active_products({brand_id!r}) dipanggil tapi sudah "
        f"DEPRECATED -- BQ tidak lagi jadi sumber katalog aktif, selalu return []. "
        f"Gunakan get_kms_product_signals() untuk katalog aktif."
    )
    return []


def get_effective_active_product_names(brand_id: str, api_key: str) -> list:
    """
    Return daftar nama produk aktif efektif untuk brand.

    Sumber aktif:
    - EXTRA_ACTIVE_PRODUCTS manual;
    - KMS active_mentioned.

    Sinyal discontinued selalu menang. Produk yang muncul pada sinyal aktif
    dan discontinued dikeluarkan dari hasil aktif. Fungsi ini menggantikan
    pemakaian get_active_products() pada katalog family, karena sumber BQ
    aktif sudah deprecated dan get_active_products() selalu mengembalikan [].

    Fail-safe: return daftar hardcode aktif yang tersedia bila ekstraksi KMS
    gagal, lalu tetap dedup case-insensitive.
    """
    brand_key = str(brand_id or "").strip()
    if not brand_key:
        return []

    extra_active = list(_get_extra_active_products(brand_key) or [])
    kms_active = []
    kms_discontinued = []

    try:
        signals = get_kms_product_signals(brand_key, api_key) or {}
        kms_active = list(signals.get("active_mentioned") or [])
        kms_discontinued = [
            str(item.get("discontinued_product") or "").strip()
            for item in (signals.get("discontinued") or [])
            if isinstance(item, dict)
            and str(item.get("discontinued_product") or "").strip()
        ]
    except Exception:
        logger.warning(
            f"[ProductCatalog] Gagal mengambil sinyal KMS aktif untuk "
            f"brand={brand_key}; fallback ke EXTRA_ACTIVE_PRODUCTS",
            exc_info=True,
        )

    discontinued_names = list(_get_discontinued_notes(brand_key) or [])
    discontinued_names.extend(kms_discontinued)
    discontinued_keys = {
        name.casefold()
        for name in discontinued_names
        if isinstance(name, str) and name.strip()
    }

    result = []
    seen = set()
    for raw_name in extra_active + kms_active:
        name = str(raw_name or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key in discontinued_keys or key in seen:
            continue
        seen.add(key)
        result.append(name)

    return sorted(result, key=str.casefold)


def get_discontinued_products(brand_id: str) -> list:
    """
    Subset produk discontinued dari katalog brand_id (sudah di-resolve).
    Karena _fetch_products() sekarang hanya query bolaktif='0', ini pada
    praktiknya == get_products_catalog(brand_id) seluruhnya -- filter
    bolaktif=='0' tetap dipertahankan sebagai safety net kalau suatu saat
    query BQ berubah lagi.
    """
    return [r for r in get_products_catalog(brand_id) if r.get("bolaktif") == "0"]


# ===============================
# ALL-BRANDS CACHE (buat "brand lain yang diketahui ada di sistem")
# ===============================
ALL_BRANDS_CACHE = {"labels": [], "ts": 0.0}
ALL_BRANDS_LOCK = threading.Lock()
ALL_BRANDS_TTL = int(os.getenv("PRODUCT_CATALOG_ALL_BRANDS_TTL_SEC", str(CATALOG_TTL)))


def _fetch_all_brand_labels() -> list:
    query = f"""
        SELECT DISTINCT level2 AS label FROM `{BQ_PRODUCT_TABLE}`
        WHERE bolaktif IN ('0', '1') AND level2 IS NOT NULL AND level2 != ''
        UNION DISTINCT
        SELECT DISTINCT level3 AS label FROM `{BQ_PRODUCT_TABLE}`
        WHERE bolaktif IN ('0', '1') AND level3 IS NOT NULL AND level3 != ''
    """
    rows = _execute_bq_query(query)
    return sorted({(r.label or "").strip() for r in rows if (r.label or "").strip()})


def get_all_known_brand_labels() -> list:
    now_ts = time.time()
    with ALL_BRANDS_LOCK:
        if ALL_BRANDS_CACHE["labels"] and (now_ts - ALL_BRANDS_CACHE["ts"] < ALL_BRANDS_TTL):
            return ALL_BRANDS_CACHE["labels"]

    try:
        labels = _fetch_all_brand_labels()
        with ALL_BRANDS_LOCK:
            ALL_BRANDS_CACHE["labels"] = labels
            ALL_BRANDS_CACHE["ts"] = now_ts
        logger.info(f"[ProductCatalog] Synced {len(labels)} distinct brand labels (all brands, level2+level3)")
        return labels
    except Exception:
        logger.warning("[ProductCatalog] Fetch all-brand-labels gagal, fallback ke cache lama", exc_info=True)
        with ALL_BRANDS_LOCK:
            return ALL_BRANDS_CACHE["labels"]


def _get_own_keywords_for_brands(brand_ids: set) -> set:
    own_keywords = set()
    for bid in brand_ids:
        try:
            cfg = load_brand_config(bid) or {}
        except Exception:
            continue
        kw = cfg.get("level_brand")
        if isinstance(kw, str):
            kw = [kw]
        for k in (kw or []):
            if k and k.strip():
                own_keywords.add(k.strip().lower())
    return own_keywords


# [DISCONTINUED-BARE-BRAND] Kata generik yang sering menempel di depan
# sebutan nama brand ("produk chilgo", "merek chilgo") -- dibuang dulu
# sebelum dibandingkan ke own_keywords, supaya "produk chilgo" tetap
# dikenali sebagai sebutan BRAND itu sendiri, bukan SKU spesifik.
_BARE_BRAND_FILLER_WORDS = {"produk", "product", "merk", "merek", "brand"}


def _term_is_bare_brand_mention(term: str, own_keywords: set) -> bool:
    """
    True kalau `term` cuma menyebut NAMA BRAND itu sendiri (dengan/tanpa
    kata generik seperti "produk"/"merek" di depannya) -- BUKAN SKU/varian
    spesifik apa pun. Brand tidak pernah "discontinued" dirinya sendiri
    secara keseluruhan (yang discontinued selalu SKU/varian tertentu), jadi
    match seperti ini tidak boleh dipercaya sebagai sinyal discontinued.

    Dipakai sebagai grounding check post-processing atas hasil classifier
    LLM (bukan panggilan LLM tambahan) -- terutama untuk menutup celah saat
    katalog aktif brand ini kosong (cold start / cache KMS belum sempat
    ter-refresh di request ini), yang membuat classifier tidak punya data
    pembanding aktif dan rawan menggeneralisasi sebutan brand-level ke
    salah satu entri discontinued yang kebetulan ada di daftar.
    """
    if not term or not own_keywords:
        return False
    words = [
        w for w in re.split(r"\s+", term.strip().lower())
        if w and w not in _BARE_BRAND_FILLER_WORDS
    ]
    cleaned = " ".join(words)
    return bool(cleaned) and cleaned in own_keywords


def _get_other_known_brand_labels(brand_id: str, limit: int = MAX_OTHER_BRANDS_IN_PROMPT) -> list:
    all_labels = get_all_known_brand_labels()
    if not all_labels:
        return []

    own_keywords = _get_own_keywords_for_brands({brand_id})
    others = []
    for label in all_labels:
        label_lower = label.lower()
        if any(kw and kw in label_lower for kw in own_keywords):
            continue
        others.append(label)
    return others[:limit]


_GENERIC_CATEGORY_TERMS = {
    "cereal", "oat", "oatmeal", "susu", "milk", "snack", "minuman", "drink",
    "bubuk", "powder", "sereal", "biskuit", "wafer", "coklat", "chocolate",
    "vanilla", "strawberry", "stroberi", "original", "sachet", "kaleng",
}


def _verify_term_belongs_to_other_brand(term: str, exclude_keywords: set) -> str | None:
    if not term or not term.strip():
        return None

    # Kalau term-nya cuma kata kategori generik (bukan nama produk/brand
    # spesifik), JANGAN diverifikasi ke BQ sebagai "milik brand lain" --
    # biarkan tetap dianggap unknown_product biasa (brand ini gak punya
    # varian tersebut), bukan direklasifikasi jadi other_brand_mention.
    term_words = set(term.strip().lower().split())
    if term_words and term_words.issubset(_GENERIC_CATEGORY_TERMS):
        logger.info(
            f"[ProductCatalog] Skip other-brand verification untuk term generik: "
            f"{term!r}"
        )
        return None

    query = f"""
        SELECT DISTINCT level1, level2, level3
        FROM `{BQ_PRODUCT_TABLE}`
        WHERE bolaktif IN ('0','1')
          AND (
            LOWER(level1) LIKE @term OR LOWER(level2) LIKE @term OR
            LOWER(level3) LIKE @term OR LOWER(level4) LIKE @term OR
            LOWER(level5) LIKE @term
          )
        LIMIT 10
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("term", "STRING", f"%{term.strip().lower()}%")
    ])

    try:
        rows = list(_execute_bq_query(query, job_config=job_config))
    except Exception:
        logger.warning(f"[ProductCatalog] Gagal verifikasi other-brand term={term!r}", exc_info=True)
        return None

    for r in rows:
        row_values = [
            (getattr(r, f"level{i}", None) or "").strip()
            for i in range(1, 6)
        ]
        row_text_lower = " ".join(v.lower() for v in row_values if v)
        if any(kw and kw in row_text_lower for kw in exclude_keywords):
            continue

        for lvl_val in (r.level2, r.level3, r.level1):
            val = (lvl_val or "").strip()
            if val:
                return val
    return None


# ===============================
# BRAND HIERARCHY HELPERS (baca YAML langsung)
# ===============================
def _get_brand_hierarchy() -> dict:
    mapping = load_account_mapping()
    return mapping.get("brand_hierarchy", {}) or {}


def _get_parent_of(brand_id: str):
    hierarchy = _get_brand_hierarchy()
    for parent, cfg in hierarchy.items():
        if brand_id in (cfg.get("children", []) or []):
            return parent
    return None


def _get_children_of(brand_id: str):
    hierarchy = _get_brand_hierarchy()
    return hierarchy.get(brand_id, {}).get("children", []) or []


def _get_family_brand_ids(current_brand_id: str) -> set:
    family = {current_brand_id}
    parent = _get_parent_of(current_brand_id)
    if parent:
        family.add(parent)
        family.update(_get_children_of(parent))
    else:
        family.update(_get_children_of(current_brand_id))
    return family


# ===============================
# HELPER: potong teks konteks tambahan (caption / thread_history)
# ===============================
def _truncate_context(text: str, limit: int = MAX_CONTEXT_CHARS) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit] + " (...dipotong)"
    return text


# ===============================
# KMS -- FETCH ARTIKEL (dengan cache mentah, BARU)
# ===============================
def _fetch_kms_articles_raw(brand_id: str) -> list:
    """
    Baca artikel KMS dari DUA sumber -- `pk.json` DAN `faq.json` -- file
    yang sama dibaca rag_service.get_pk_product_names().

    Ini fungsi FETCH MENTAH tanpa cache -- dipanggil lewat
    get_kms_articles_cached() di bawah untuk pemakaian normal (supaya
    tidak fetch/parse file berulang-ulang). Dipisah dari nama lama
    _fetch_kms_articles supaya jelas bedanya dengan versi ber-cache.

    Return list of dict {"topic": str, "content": str, "source": "pk"|"faq"}.
    Fail-safe PER FILE: kalau salah satu file gagal/tidak ada, yang lain
    tetap diproses -- caller WAJIB tetap fail-open kalau hasil akhirnya
    tetap kosong.
    """
    articles = []

    for kms_type in ("pk", "faq"):
        try:
            _, json_path, _ = get_paths(brand_id, kms_type)
        except Exception:
            logger.warning(
                f"[ProductCatalog][KMS] Gagal resolve path {kms_type}.json untuk brand={brand_id}",
                exc_info=True,
            )
            continue

        if not os.path.exists(json_path):
            logger.info(
                f"[ProductCatalog][KMS] {kms_type}.json tidak ditemukan untuk brand={brand_id} "
                f"({json_path}), skip."
            )
            continue

        try:
            with open(json_path, "r", encoding="utf-8") as f:
                kms_data = json.load(f)
        except Exception:
            logger.warning(
                f"[ProductCatalog][KMS] Gagal parse {kms_type}.json untuk brand={brand_id} ({json_path})",
                exc_info=True,
            )
            continue

        count_before = len(articles)
        for item in kms_data:
            topic = str(item.get("Topic") or "").strip()
            content = str(item.get("Explanation") or "").strip()
            if content:
                articles.append({"topic": topic, "content": content, "source": kms_type})

        logger.info(
            f"[ProductCatalog][KMS] {kms_type}.json untuk brand={brand_id}: "
            f"{len(articles) - count_before} artikel dibaca."
        )

    return articles


def get_kms_articles_cached(brand_id: str) -> list:
    """
    wrapper cache (TTL = KMS_TTL, sama seperti cache sinyal ekstraksi)
    di atas _fetch_kms_articles_raw(). Dipisah dari KMS_STATUS_CACHE karena
    yang disimpan di sini adalah artikel MENTAH (belum diekstrak LLM) --
    dipakai ulang oleh get_kms_product_signals() (ekstraksi batch) MAUPUN
    _find_kms_based_replacement() (pencarian terfokus per-produk), supaya
    kedua proses itu tidak fetch/parse file JSON dua kali dalam TTL yang
    sama.
    """
    now_ts = time.time()
    with KMS_ARTICLES_LOCK:
        cached = KMS_ARTICLES_CACHE.get(brand_id)
        if cached and (now_ts - cached[1] < KMS_TTL):
            return cached[0]

    articles = _fetch_kms_articles_raw(brand_id)
    with KMS_ARTICLES_LOCK:
        KMS_ARTICLES_CACHE[brand_id] = (articles, now_ts)
    return articles


def invalidate_kms_signals_cache(brand_id: str | None = None, hard: bool = False):
    """
    Dipanggil dari faq_sync.py setelah pk.json ATAU faq.json benar-benar berubah.

    FASE 2 (soft, default): cache artikel mentah dibuang (supaya file JSON baru
    dibaca ulang) dan sinyal KMS yang sudah ada hanya DITANDAI basi -- tetap
    dipakai sambil refresh berjalan di background. Refresh itu hanya
    mengekstrak artikel yang isinya berubah (cache per artikel di disk).
    Dulu cache sinyal di-pop total, sehingga komentar yang masuk selama
    ekstraksi ulang melihat katalog aktif KOSONG (is_cold_start).

    hard=True: perilaku lama (buang sinyal sama sekali). Cache per artikel di
    disk TIDAK ikut dihapus; pakai purge_kms_disk_cache() untuk itu.
    """
    with KMS_STATUS_LOCK:
        targets = [brand_id] if brand_id else list(KMS_STATUS_CACHE.keys())
        for b in targets:
            if hard:
                KMS_STATUS_CACHE.pop(b, None)
            else:
                entry = KMS_STATUS_CACHE.get(b)
                if entry:
                    KMS_STATUS_CACHE[b] = (entry[0], 0.0)
    with KMS_ARTICLES_LOCK:
        if brand_id:
            KMS_ARTICLES_CACHE.pop(brand_id, None)
        else:
            KMS_ARTICLES_CACHE.clear()


# ===============================
# KMS -- EKSTRAKSI STATUS PRODUK VIA LLM (batch, semua artikel)
# ===============================
_KMS_EXTRACT_PROMPT_TEMPLATE = """Kamu diberi kumpulan artikel knowledge base (KMS) milik brand_id="{brand_id}". Baca semua artikel lalu identifikasi:

(A) PRODUK/VARIAN MILIK BRAND INI yang EKSPLISIT disebut SUDAH TIDAK DIPRODUKSI/DIJUAL LAGI. Wording bebas ("discontinued", "delisting", "sudah tidak diproduksi", "stop produksi", "tidak tersedia lagi", "sudah tidak ada di pasaran", atau variasi makna serupa) -- kenali makna, jangan cuma cocokkan kata kunci baku.
(B) PRODUK/VARIAN SPESIFIK MILIK BRAND INI apa saja yang muncul/dibahas di artikel -- TIDAK perlu pernyataan eksplisit "masih aktif". Nama produk disebut sebagai entitas nyata (komposisi, gizi, cara saji, manfaat, klaim, harga, cara pakai, atau info apapun TENTANG produk itu) -> otomatis AKTIF, KECUALI dinyatakan discontinued di (A). Termasuk produk yang disebut sebagai alternatif/pengganti produk discontinued lain.

BATASAN BRAND: KMS kadang membahas produk BRAND LAIN (perbandingan/kompetitor/referensi). JANGAN masukkan produk brand lain ke (A)/(B) walau dibahas detail -- HANYA produk yang jelas milik brand_id="{brand_id}". Tidak yakin brand-nya -> JANGAN dimasukkan (lewatkan daripada salah atribusi).

ATURAN:
1. (A): HANYA ekstrak yang eksplisit "sudah tidak diproduksi/dijual" (permanen, bukan stok kosong sementara) -- jangan simpulkan produk lain ikut discontinued hanya karena disebut di artikel yang sama tanpa pernyataan eksplisit. (B): tidak perlu pernyataan eksplisit aktif, cukup disebut/dibahas sebagai produk nyata. Tidak boleh dimasukkan ke (B): kategori umum ("susu formula","produk kami"), brand/lini besar tanpa varian jelas, atau produk brand lain.
2. Produk pengganti/alternatif MILIK BRAND INI yang disebut artikel untuk produk discontinued -> catat nama persis, otomatis masuk (B) juga.
3. Ragu apakah pernyataan di (A) benar-benar permanen (mis. cuma "stok kosong"/"proses produksi ulang" yang SEMENTARA) -> JANGAN masukkan ke (A), lebih baik lewatkan kasus ambigu.
4. Nama produk diekstrak PERSIS seperti tertulis di artikel (jangan disingkat/parafrase).
5. Satu produk TIDAK boleh muncul di (A) dan (B) sekaligus -- kena (A) -> jangan masuk (B) walau artikel yang sama bahas detailnya.

ARTIKEL:
{articles_block}

Jawab HANYA JSON valid, tanpa teks lain/markdown fence. Hanya tulis artikel yang PUNYA temuan (artikel tanpa temuan JANGAN ditulis). "n" = nomor artikel persis seperti pada header "Artikel n". Format:
{{
  "hasil": [
    {{
      "n": 1,
      "discontinued_products": [
        {{"discontinued_product": "nama produk persis seperti di artikel", "evidence_phrase": "potongan singkat kalimat yang jadi dasar", "suggested_replacements": ["nama produk pengganti"]}}
      ],
      "active_products_mentioned": ["nama produk persis seperti di artikel"]
    }}
  ]
}}
Kalau tidak ada temuan sama sekali: {{"hasil": []}}
"""


def _kms_repl_trim(articles: list) -> list:
    """Salinan artikel dengan isi dipotong ke KMS_REPLACEMENT_ARTICLE_CHARS (khusus pencarian pengganti)."""
    if KMS_REPLACEMENT_ARTICLE_CHARS <= 0:
        return articles
    out = []
    for a in articles:
        b = dict(a)
        txt = b.get("content") or ""
        if len(txt) > KMS_REPLACEMENT_ARTICLE_CHARS:
            b["content"] = txt[:KMS_REPLACEMENT_ARTICLE_CHARS] + " (...dipotong)"
        out.append(b)
    return out


def _format_articles_block(articles: list) -> str:
    parts = []
    for i, art in enumerate(articles, 1):
        content = art["content"]
        if len(content) > KMS_MAX_ARTICLE_CHARS:
            content = content[:KMS_MAX_ARTICLE_CHARS] + " (...dipotong)"
        source_label = art.get("source", "").upper() or "?"
        parts.append(f'--- Artikel {i} [{source_label}]: "{art["topic"]}" ---\n{content}')
    return "\n\n".join(parts)


def _chunk_list(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _call_llm_json(
    prompt: str, api_key: str, cached_content: str | None = None, static_fallback_text: str | None = None,
    brand_id: str | None = None, username: str | None = None, tracking_id: str | None = None, stage: str = "guard",
    token_acc=None, max_parse_retry: int | None = None,
):
    """
    Generic caller: kirim prompt ke LLM, retry parsing JSON (bukan retry
    API call -- itu sudah dihandle di call_gemini_until_success). Return
    parsed JSON (dict atau list), atau None kalau gagal total.

    cached_content / static_fallback_text: opsional, diteruskan apa
    adanya ke call_gemini_until_success, dipakai supaya blok statis besar tidak perlu dikirim ulang
    penuh di setiap panggilan, cukup direferensikan lewat nama cache
    Gemini. Fail-open sepenuhnya ditangani di call_gemini_until_success.

    brand_id/username/tracking_id: opsional -- kalau brand_id diisi,
    token usage call ini di-log. token_acc (instance TokenAccumulator,
    lihat database_service.py) kalau diisi -> DIAKUMULASI ke situ (jalur
    yang BENAR, jadi 1 baris gabungan per komentar). Kalau token_acc None
    tapi brand_id diisi -> fallback insert 1 baris langsung khusus stage
    guard (perilaku versi sebelumnya).
    """
    client = _get_gemini_client(api_key)

    def _on_token_usage(info):
        # OBSERVABILITY (BARU): TokenAccumulator.flush() hardcode
        # stage=None saat insert ke DB (lihat database_service.py
        # insert_to_used_token), jadi cached_token/non_cached_token yang
        # tersimpan itu GABUNGAN semua stage (guard+classify+generate+
        # compliance+fallback) per komentar -- gak bisa diisolasi per
        # stage dari DB. Baris log ini satu-satunya cara lihat
        # cache-hit-rate KHUSUS guard tanpa ubah skema DB. Cek Cloud Run
        # logs, grep "[GUARD_CACHE_HIT]".
        cached = info.get("cached_tokens") or 0
        prompt_t = info.get("prompt_tokens") or 0
        logger.info(
            f"[GUARD_CACHE_HIT] brand={brand_id} | tracking_id={tracking_id} | "
            f"hit={cached > 0} | cached_tokens={cached} | prompt_tokens={prompt_t} | "
            f"non_cached_tokens={info.get('non_cached_tokens')}"
        )
        if token_acc is not None:
            token_acc.add(info)
            return
        insert_to_used_token(
            "instagram", brand_id, username or "",
            prompt, "",  # prompt_output gak relevan buat guard (bukan reply user)
            info.get("prompt_tokens") or 0,
            info.get("output_tokens") or 0,
            "guard",
            tracking_id=tracking_id,
            cached_token=info.get("cached_tokens"),
            non_cached_token=info.get("non_cached_tokens"),
            stage=stage,
        )

    for attempt in range(max_parse_retry or MAX_JSON_PARSE_RETRY):
        try:
            raw_text = call_gemini_until_success(
                client, prompt, temperature=0.1,
                cached_content=cached_content or "", static_fallback_text=static_fallback_text or "",
                on_token_usage=_on_token_usage if brand_id else None,
                stage=stage, comment_id=tracking_id or "",
            )
            match = re.search(r"[\{\[].*[\}\]]", raw_text, re.DOTALL)
            if not match:
                logger.warning(
                    f"[ProductCatalog][LLM] Attempt {attempt+1}: tidak ada JSON "
                    f"ditemukan. raw preview: {raw_text[:200]}"
                )
                continue
            return json.loads(match.group(0))
        except RuntimeError as exc:
            logger.error(f"[ProductCatalog][LLM] LLM tidak tersedia: {exc}")
            return None
        except json.JSONDecodeError as exc:
            logger.warning(f"[ProductCatalog][LLM] Attempt {attempt+1} JSONDecodeError: {exc}")
            time.sleep(1)
        except Exception as exc:
            logger.warning(
                f"[ProductCatalog][LLM] Attempt {attempt+1} unexpected error: {exc}",
                exc_info=True,
            )
            time.sleep(1)

    logger.error("[ProductCatalog][LLM] Parsing gagal setelah semua attempt.")
    return None


# ===============================
# KMS -- CACHE PER ARTIKEL (disk) + MERGE
# ===============================
_KMS_DISK_LOCK = threading.Lock()

# Kata kunci wording discontinued. Dipakai hanya untuk PENGUKURAN
# (KMS_PREFILTER_MODE=measure) atau penyaringan opsional (a_only).
_KMS_DISC_HINT_BASE = (
    r"dihentikan|diberhentikan|penghentian|tidak\s+(lagi\s+)?(di)?(produksi|jual|edar|pasarkan)|"
    r"sudah\s+tidak\s+(ada|dijual|diproduksi|beredar|tersedia|dipasarkan)|tidak\s+tersedia\s+lagi|"
    r"tidak\s+ada\s+lagi|tidak\s+di\s*pasaran|ditiadakan|"
    r"discontinu|diskontinu|delist|stop\s+(produksi|beredar)|phase\s*-?\s*out|end\s+of\s+life|"
    r"ditarik|diganti|digantikan|pengganti|varian\s+baru|kemasan\s+baru"
)
# Tambahan kata kunci per lingkungan tanpa ubah kode (alternasi regex, mis. "tutup\s+produksi|off\s*market")
_KMS_DISC_HINT_EXTRA = os.getenv("KMS_HINT_EXTRA", "").strip()
_KMS_DISC_HINT_RE = re.compile(
    "(" + _KMS_DISC_HINT_BASE + (("|" + _KMS_DISC_HINT_EXTRA) if _KMS_DISC_HINT_EXTRA else "") + ")",
    re.IGNORECASE,
)


def _kms_has_disc_hint(art: dict) -> bool:
    text = f"{art.get('topic', '')} {(art.get('content') or '')[:KMS_MAX_ARTICLE_CHARS]}"
    return bool(_KMS_DISC_HINT_RE.search(text))


def _kms_hint_windows(art: dict) -> str:
    """
    Cuplikan isi artikel di sekitar kata kunci discontinued (radius
    KMS_SNIPPET_RADIUS, window yang bertumpuk digabung, total maks
    KMS_SNIPPET_MAX_CHARS). Kata kunci hanya di JUDUL -> awal isi saja.
    """
    content = (art.get("content") or "")[:KMS_MAX_ARTICLE_CHARS]
    spans = []
    for m in _KMS_DISC_HINT_RE.finditer(content):
        spans.append((max(0, m.start() - KMS_SNIPPET_RADIUS), min(len(content), m.end() + KMS_SNIPPET_RADIUS)))
    if not spans:
        return content[: max(200, KMS_SNIPPET_RADIUS)]
    spans.sort()
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    pieces, used = [], 0
    for a, b in merged:
        piece = content[a:b].strip()
        room = KMS_SNIPPET_MAX_CHARS - used
        if room <= 0:
            break
        pieces.append(piece[:room])
        used += len(pieces[-1])
    return " [...] ".join(pieces)


def _format_articles_block_slim(articles: list) -> str:
    parts = []
    for i, art in enumerate(articles, 1):
        source_label = art.get("source", "").upper() or "?"
        parts.append(
            f'--- Artikel {i} [{source_label}]: "{art["topic"]}" (cuplikan) ---\n{_kms_hint_windows(art)}'
        )
    return "\n\n".join(parts)


def _format_titles_block(articles: list) -> str:
    lines = []
    for i, art in enumerate(articles, 1):
        title = " ".join(str(art.get("topic", "")).split())[:KMS_TITLE_MAX_CHARS]
        lines.append(f"{i}. {title}")
    return "\n".join(lines)


_KMS_TITLE_PROMPT_TEMPLATE = """Kamu diberi daftar JUDUL artikel knowledge base (KMS) milik brand_id="{brand_id}". Dari JUDUL SAJA, ekstrak nama PRODUK/VARIAN SPESIFIK milik brand ini yang disebut sebagai entitas nyata, PERSIS seperti tertulis di judul.

JANGAN masukkan: kategori umum ("susu formula", "produk kami"), brand/lini besar tanpa varian jelas, produk brand lain, atau tebakan. Judul tanpa produk spesifik: lewatkan. Tidak yakin brand-nya milik brand_id ini: lewatkan.

JUDUL:
{titles_block}

Jawab HANYA JSON valid, tanpa teks lain/markdown fence. Hanya tulis judul yang PUNYA temuan. "n" = nomor judul. Format:
{{"hasil": [{{"n": 1, "active_products_mentioned": ["nama produk persis"]}}]}}
Kalau tidak ada temuan sama sekali: {{"hasil": []}}
"""


def _kms_article_key(brand_id: str, art: dict) -> str:
    # Hash dari persis apa yang dikirim ke LLM (konten sudah dipotong), plus versi skema.
    content = (art.get("content") or "")[:KMS_MAX_ARTICLE_CHARS]
    raw = f"{KMS_EXTRACT_SCHEMA_VERSION}|{brand_id}|{art.get('source', '')}|{art.get('topic', '')}|{content}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _kms_cache_file(brand_id: str) -> str:
    if KMS_CACHE_DIR:
        base = KMS_CACHE_DIR
    else:
        try:
            _, json_path, _ = get_paths(brand_id, "pk")
            base = os.path.dirname(json_path)
        except Exception:
            base = os.path.join("brands", brand_id, "rag")
    return os.path.join(base, f"kms_extract_{brand_id}.json")


def _kms_disk_load(brand_id: str) -> dict:
    if not KMS_PERSIST_ENABLED:
        return {}
    path = _kms_cache_file(brand_id)
    try:
        with _KMS_DISK_LOCK:
            if not os.path.exists(path):
                return {}
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        if not isinstance(data, dict) or data.get("version") != KMS_EXTRACT_SCHEMA_VERSION:
            return {}
        entries = data.get("entries")
        return entries if isinstance(entries, dict) else {}
    except Exception:
        logger.warning(f"[ProductCatalog][KMS] Gagal baca cache ekstraksi {path}, dianggap kosong.", exc_info=True)
        return {}


def _kms_disk_save(brand_id: str, entries: dict):
    if not KMS_PERSIST_ENABLED:
        return
    path = _kms_cache_file(brand_id)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with _KMS_DISK_LOCK:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {"version": KMS_EXTRACT_SCHEMA_VERSION, "saved_at": int(time.time()), "entries": entries},
                    f, ensure_ascii=False,
                )
            os.replace(tmp, path)
    except Exception:
        logger.warning(f"[ProductCatalog][KMS] Gagal simpan cache ekstraksi {path} (tidak fatal).", exc_info=True)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def purge_kms_disk_cache(brand_id: str):
    """Hapus cache ekstraksi per artikel di disk (paksa ekstraksi ulang total)."""
    try:
        path = _kms_cache_file(brand_id)
        with _KMS_DISK_LOCK:
            if os.path.exists(path):
                os.remove(path)
    except Exception:
        logger.warning(f"[ProductCatalog][KMS] Gagal purge cache ekstraksi brand={brand_id}", exc_info=True)


def _kms_entry_usable(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    # entri hasil prefilter a_only tidak valid kalau mode sudah bukan a_only
    if entry.get("pf") and _KMS_EFFECTIVE_PREFILTER != "a_only":
        return False
    return True


def _parse_kms_batch(parsed, batch_keys: list):
    """
    Petakan output LLM per-artikel ke {key: {"d": [...], "a": [...]}} untuk SEMUA
    key dalam batch (artikel tanpa temuan = entri kosong, tetap di-cache).
    Return None kalau bentuk output tidak valid -> batch dianggap gagal dan
    TIDAK di-cache (akan dicoba lagi pada refresh berikutnya).
    """
    if not isinstance(parsed, dict) or not isinstance(parsed.get("hasil"), list):
        return None
    out = {k: {"d": [], "a": []} for k in batch_keys}
    for item in parsed["hasil"]:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("n", 0)) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= idx < len(batch_keys):
            continue
        ent = out[batch_keys[idx]]
        for d in (item.get("discontinued_products") or []):
            if not isinstance(d, dict):
                continue
            name = (d.get("discontinued_product") or "").strip()
            if not name:
                continue
            ent["d"].append({
                "discontinued_product": name,
                "evidence_phrase": (d.get("evidence_phrase") or "").strip(),
                "suggested_replacements": [
                    r.strip() for r in (d.get("suggested_replacements") or [])
                    if isinstance(r, str) and r.strip()
                ],
            })
        for nm in (item.get("active_products_mentioned") or []):
            if isinstance(nm, str) and nm.strip():
                ent["a"].append(nm.strip())
    return out


def _kms_pk_topic_names(articles: list) -> list:
    """
    Nama produk aktif dari TOPIK artikel sumber "pk" (kode, tanpa LLM).
    Dipakai sebagai tambahan produk aktif di _merge_kms_entries; produk yang
    ternyata discontinued tetap dikeluarkan di sana (discontinued menang).
    """
    if not KMS_ACTIVE_FROM_PK:
        return []
    out, seen = [], set()
    for a in articles or []:
        if a.get("source") != "pk":
            continue
        name = " ".join(str(a.get("topic") or "").split())
        if not name or len(name) > KMS_PK_TOPIC_MAX_CHARS:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _merge_kms_entries(entries: list, extra_active: list | None = None) -> dict:
    """Gabungkan entri per artikel -> signals (aturan merge identik dengan versi lama).
    extra_active: nama produk aktif tambahan dari kode (mis. topik pk); discontinued tetap menang."""
    merged_discontinued = {}
    merged_active = {}

    def _add_active(name: str):
        name = (name or "").strip()
        if name and name.lower() not in merged_active:
            merged_active[name.lower()] = name

    for ent in entries:
        for item in ent.get("d", []):
            name = item["discontinued_product"]
            key = name.lower()
            replacements = list(item.get("suggested_replacements") or [])
            if key in merged_discontinued:
                existing_repl = merged_discontinued[key]["suggested_replacements"]
                for r in replacements:
                    if r not in existing_repl:
                        existing_repl.append(r)
            else:
                merged_discontinued[key] = {
                    "discontinued_product": name,
                    "evidence_phrase": item.get("evidence_phrase", ""),
                    "suggested_replacements": replacements,
                }
            for r in replacements:
                _add_active(r)
        for nm in ent.get("a", []):
            _add_active(nm)

    for nm in (extra_active or []):
        _add_active(nm)

    # discontinued menang atas active (aturan precedence global)
    for disc_key in merged_discontinued.keys():
        merged_active.pop(disc_key, None)

    return {
        "discontinued": list(merged_discontinued.values()),
        "active_mentioned": list(merged_active.values()),
    }


def _kms_signals_from_disk(brand_id: str):
    """
    Bangun signals dari cache disk TANPA LLM. Return (signals, coverage 0..1),
    atau (None, 0.0) kalau tidak ada yang bisa dipakai.
    """
    if not KMS_PERSIST_ENABLED:
        return None, 0.0
    try:
        articles = get_kms_articles_cached(brand_id)
        if not articles:
            return None, 0.0
        disk = _kms_disk_load(brand_id)
        if not disk:
            return None, 0.0
        entries, total = [], 0
        for a in articles:
            total += 1
            e = disk.get(_kms_article_key(brand_id, a))
            if _kms_entry_usable(e):
                entries.append(e)
        if not entries:
            return None, 0.0
        return _merge_kms_entries(entries, _kms_pk_topic_names(articles)), len(entries) / total
    except Exception:
        logger.warning(f"[ProductCatalog][KMS] Gagal bangun signals dari cache disk brand={brand_id}", exc_info=True)
        return None, 0.0


def _kms_status_ts(signals: dict) -> float:
    """Timestamp untuk KMS_STATUS_CACHE: kalau ada batch gagal, jadwalkan refresh lebih cepat."""
    if signals.get("_partial"):
        return time.time() - KMS_TTL + KMS_PARTIAL_RETRY_SEC
    return time.time()


def _extract_kms_product_signals(brand_id: str, articles: list, api_key: str,
                                 reason: str = "unspecified") -> dict:
    """
    FASE 2 -- inkremental: hanya artikel yang isinya (atau versi skema) berubah
    yang dikirim ke LLM; sisanya dibaca dari cache per artikel di disk.

    Return dict:
    {
      "discontinued": [{"discontinued_product", "evidence_phrase", "suggested_replacements"}...],
      "active_mentioned": [str, ...],
      "_partial": bool   # True kalau ada batch gagal (jangan di-cache penuh selama TTL)
    }
    """
    t0 = time.time()
    keys = [_kms_article_key(brand_id, a) for a in articles]
    disk = _kms_disk_load(brand_id)

    entries = {}
    todo = []
    seen = set()
    for k, a in zip(keys, articles):
        if k in seen:
            continue
        seen.add(k)
        if k in disk and _kms_entry_usable(disk[k]):
            entries[k] = disk[k]
        else:
            todo.append((k, a))
    n_cached = len(entries)

    n_nohint = 0
    n_prefiltered = 0
    n_slim_hint = 0
    n_slim_title = 0
    _pf = _KMS_EFFECTIVE_PREFILTER
    if todo and _pf in ("measure", "a_only") and KMS_EXTRACT_MODE != "slim":
        keep = []
        for k, a in todo:
            if _kms_has_disc_hint(a):
                keep.append((k, a))
                continue
            n_nohint += 1
            if _pf == "a_only":
                entries[k] = {"d": [], "a": [], "pf": 1}
                n_prefiltered += 1
            else:
                keep.append((k, a))
        todo = keep

    n_batches = 0
    failed_batches = 0
    n_extracted = 0
    kms_acc = None
    kms_tracking_id = f"KMS-{brand_id}-{int(time.time())}"
    if todo:
        if KMS_EXTRACT_MODE in ("slim", "lean"):
            hint_items = [(k, a) for k, a in todo if _kms_has_disc_hint(a)]
            title_items = [(k, a) for k, a in todo if not _kms_has_disc_hint(a)]
            n_slim_hint, n_slim_title = len(hint_items), len(title_items)
            batches = (
                [("snip", b) for b in _chunk_list(hint_items, KMS_MAX_ARTICLES_PER_LLM_BATCH)]
                + [("title", b) for b in _chunk_list(title_items, KMS_TITLE_BATCH)]
            )
        else:
            batches = [("full", b) for b in _chunk_list(todo, KMS_MAX_ARTICLES_PER_LLM_BATCH)]
        n_batches = len(batches)

        kms_acc = TokenAccumulator(
            tracking_id=kms_tracking_id,
            brand_id=brand_id, username="SYSTEM_KMS",
        )

        def _run_batch(job):
            kind, batch = job
            if kind == "title":
                prompt = _KMS_TITLE_PROMPT_TEMPLATE.format(
                    brand_id=brand_id,
                    titles_block=_format_titles_block([a for _, a in batch]),
                )
            else:
                _fmt = _format_articles_block_slim if kind == "snip" else _format_articles_block
                prompt = _KMS_EXTRACT_PROMPT_TEMPLATE.format(
                    brand_id=brand_id,
                    articles_block=_fmt([a for _, a in batch]),
                )
            parsed = _call_llm_json(
                prompt, api_key,
                brand_id=brand_id, username="SYSTEM_KMS", tracking_id=kms_acc.tracking_id or "",
                stage="kms_extract", token_acc=kms_acc, max_parse_retry=KMS_PARSE_RETRY,
            )
            return _parse_kms_batch(parsed, [k for k, _ in batch])

        results: list[dict | None] = [None] * n_batches
        max_workers = max(1, min(n_batches, KMS_EXTRACT_MAX_PARALLEL))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_idx = {executor.submit(_run_batch, b): i for i, b in enumerate(batches)}
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    results[idx] = future.result()
                except Exception:
                    logger.warning(
                        f"[ProductCatalog][KMS] Batch gagal untuk brand={brand_id}, di-skip.",
                        exc_info=True,
                    )

        try:
            if kms_acc.has_usage:
                kms_acc.flush(
                    jenis="kms",
                    prompt_input=f"{reason} | {len(todo)}/{len(articles)} artikel / {n_batches} batch (inkremental)",
                    prompt_output="",
                )
        except Exception:
            logger.warning(f"[ProductCatalog][KMS] gagal flush token KMS brand={brand_id}", exc_info=True)

        for res in results:
            if res is None:
                failed_batches += 1
                continue
            entries.update(res)
            n_extracted += len(res)

    live = {k: entries[k] for k in keys if k in entries}
    if n_extracted or n_prefiltered or len(live) != len(disk):
        _kms_disk_save(brand_id, live)

    pk_names = _kms_pk_topic_names(articles)
    signals = _merge_kms_entries([entries[k] for k in keys if k in entries], pk_names)
    signals["_partial"] = failed_batches > 0

    logger.info(
        f"[ProductCatalog][KMS_EXTRACT_STATS] brand={brand_id} | artikel={len(articles)} | "
        f"unik={len(seen)} | dari_cache={n_cached} | diekstrak={n_extracted} | "
        f"prefilter_skip={n_prefiltered} | tanpa_kata_kunci_discontinued={n_nohint} | "
        f"mode_ekstraksi={KMS_EXTRACT_MODE} | slim_cuplikan={n_slim_hint} | slim_judul={n_slim_title} | "
        f"batch={n_batches} | batch_gagal={failed_batches} | mode_prefilter={_pf} | "
        f"aktif_dari_pk={len(pk_names)} | "
        f"durasi={time.time() - t0:.1f}s"
    )

    # Ringkasan SATU BARIS per ekstraksi KMS (selalu tercetak, juga saat 0 call ke LLM) supaya
    # grep "[KMS_EXTRACT]" di Cloud Run logs menjawab: kapan jalan, kenapa, berapa call/token.
    _tok_in = int(getattr(kms_acc, "prompt_tokens", 0) or 0) if kms_acc else 0
    _tok_out = int(getattr(kms_acc, "output_tokens", 0) or 0) if kms_acc else 0
    _tok_think = int(getattr(kms_acc, "thinking_tokens", 0) or 0) if kms_acc else 0
    _tok_cached = int(getattr(kms_acc, "cached_tokens", 0) or 0) if kms_acc else 0
    _calls = len(getattr(kms_acc, "stages_hit", []) or []) if kms_acc else 0
    _status = "PARTIAL" if failed_batches else ("OK" if n_batches else "NO_LLM_CALL")
    logger.info(
        f"[KMS_EXTRACT] status={_status} | brand={brand_id} | reason={reason} | mode={KMS_EXTRACT_MODE} | "
        f"artikel={len(articles)} | dari_cache={n_cached} | diekstrak={n_extracted} | batch={n_batches} | "
        f"batch_gagal={failed_batches} | llm_calls={_calls} | token_in={_tok_in} | token_out={_tok_out} | "
        f"token_thinking={_tok_think} | token_cached={_tok_cached} | tracking_id={kms_tracking_id} | "
        f"durasi={time.time() - t0:.1f}s"
    )
    # Baris DS_BOY_AR untuk run TANPA panggilan LLM (semua artikel dari cache): tanpa ini run itu
    # tidak meninggalkan jejak di DB sama sekali. Matikan dengan KMS_LOG_ZERO_RUNS=0.
    if KMS_LOG_ZERO_RUNS and not (kms_acc is not None and kms_acc.has_usage):
        try:
            insert_to_used_token(
                "instagram", brand_id, "SYSTEM_KMS",
                f"{reason} | 0/{len(articles)} artikel diekstrak (semua dari cache) | mode={KMS_EXTRACT_MODE}", "",
                0, 0, "kms",
                tracking_id=kms_tracking_id, cached_token=None, non_cached_token=None,
                stage="kms_extract = 0",
            )
        except Exception:
            logger.warning(f"[KMS_EXTRACT] gagal tulis baris DB run tanpa LLM brand={brand_id}", exc_info=True)
    return signals


# Brand yang sedang di-refresh di background -- mencegah dogpile (banyak
# komentar masuk bersamaan semua nyoba trigger refresh KMS yang sama).
_KMS_REFRESH_IN_PROGRESS = set()
_KMS_REFRESH_LOCK = threading.Lock()


def _refresh_kms_signals_background(brand_id: str, api_key: str, reason: str = "ttl_or_cold"):
    """
    Jalan di thread terpisah, TIDAK PERNAH dipanggil langsung dari jalur
    webhook. Melakukan ekstraksi KMS (bisa makan puluhan detik untuk brand
    dengan ribuan artikel seperti brand_13) lalu update cache untuk
    dipakai request BERIKUTNYA. Request yang SEDANG jalan tidak pernah
    menunggu fungsi ini.
    """
    logger.info(f"[KMS_EXTRACT][START] brand={brand_id} | reason={reason} | mode={KMS_EXTRACT_MODE}")
    try:
        articles = get_kms_articles_cached(brand_id)
        if not articles:
            logger.info(f"[KMS_EXTRACT] status=NO_ARTICLES | brand={brand_id} | reason={reason} | artikel=0 | llm_calls=0")
            with KMS_STATUS_LOCK:
                KMS_STATUS_CACHE[brand_id] = (
                    {"discontinued": [], "active_mentioned": []}, time.time()
                )
            return

        signals = _extract_kms_product_signals(brand_id, articles, api_key, reason=reason)
        with KMS_STATUS_LOCK:
            KMS_STATUS_CACHE[brand_id] = (signals, _kms_status_ts(signals))

        logger.info(
            f"[ProductCatalog][KMS][BG_REFRESH] Ekstraksi selesai untuk brand={brand_id} | "
            f"{len(articles)} artikel dibaca -> {len(signals['discontinued'])} produk discontinued, "
            f"{len(signals['active_mentioned'])} produk aktif ditemukan"
        )
    except Exception:
        logger.warning(
            f"[KMS_EXTRACT] status=FAILED | brand={brand_id} | reason={reason} | "
            f"[ProductCatalog][KMS][BG_REFRESH] Gagal refresh KMS, cache lama "
            f"(atau kosong) tetap dipakai sampai refresh berikutnya.",
            exc_info=True,
        )
    finally:
        with _KMS_REFRESH_LOCK:
            _KMS_REFRESH_IN_PROGRESS.discard(brand_id)


def get_kms_product_signals(brand_id: str, api_key: str) -> dict:
    """
    Cache wrapper (TTL) untuk hasil ekstraksi LLM atas artikel KMS brand
    ini. Fail-safe di semua tahap: kalau KMS disabled, artikel kosong,
    atau LLM gagal -> return {"discontinued": [], "active_mentioned": []}
    (fail-open, guard tetap jalan pakai BQ + hardcode saja).

    [FIX-WEBHOOK-BLOCKING] SEBELUMNYA: begitu cache TTL habis, komentar
    PERTAMA yang masuk setelah itu harus nunggu ekstraksi ulang SELESAI
    (blocking) sebelum bisa dibalas. Untuk brand dengan artikel KMS
    banyak (brand_13 ~1588 artikel/~64 batch), ini bisa makan puluhan
    detik bahkan dengan batch paralel -- cukup lama untuk request itu
    "nyangkut" bertepatan dengan restart/scale-down Cloud Run, sehingga
    balasan ke komentar itu hilang total (worker keburu di-kill).

    SEKARANG: stale-while-revalidate. Cache basi TETAP dipakai langsung
    (nggak nunggu), sambil refresh jalan di background thread terpisah
    untuk dipakai request-request berikutnya. Webhook TIDAK PERNAH lagi
    menunggu ekstraksi KMS selesai. Kalau belum pernah ada cache sama
    sekali (cold start brand ini), fail-open: return kosong dulu (guard
    tetap jalan pakai BQ+hardcode saja) sambil background refresh jalan
    untuk komentar berikutnya.
    """
    # [FIX-KMS-COLD-START] "is_cold_start" DITAMBAHKAN ke return value --
    # bukan cache/panggilan baru, cuma expose sinyal yang SUDAH ADA di
    # sini (cached is None) yang sebelumnya dibuang begitu saja. Caller
    # (run_product_guard) pakai ini untuk bedakan "brand ini memang gak
    # ada sinyal KMS apa-apa" (aman) vs "sinyal KMS BELUM SEMPAT didapat
    # sama sekali krn baru pertama kali direfresh, background thread
    # masih jalan" (TIDAK aman dipakai dasar kesimpulan "tidak dikenal").
    empty_signals = {"discontinued": [], "active_mentioned": [], "is_cold_start": False}

    if not PRODUCT_CATALOG_KMS_ENABLED:
        return empty_signals

    now_ts = time.time()
    with KMS_STATUS_LOCK:
        cached = KMS_STATUS_CACHE.get(brand_id)

    # FASE 2: cold start tidak lagi berarti "katalog aktif kosong" kalau cache
    # ekstraksi per artikel ada di disk -- bangun signals dari situ (tanpa LLM,
    # tanpa nunggu). Coverage penuh -> dianggap segar; sebagian -> dipakai tapi
    # ditandai basi (refresh mengekstrak hanya artikel yang kurang) dan tetap
    # is_cold_start=True karena daftar produk aktif belum lengkap.
    partial_cold = False
    if cached is None:
        disk_signals, coverage = _kms_signals_from_disk(brand_id)
        if disk_signals is not None:
            ts = now_ts if coverage >= 1.0 else 0.0
            with KMS_STATUS_LOCK:
                cached = KMS_STATUS_CACHE.setdefault(brand_id, (disk_signals, ts))
            partial_cold = coverage < 1.0
            logger.info(
                f"[ProductCatalog][KMS] Cold start brand={brand_id}: signals dimuat dari cache disk "
                f"(coverage={coverage:.0%}), tanpa panggilan LLM."
            )

    is_never_cached = cached is None
    is_stale = is_never_cached or (now_ts - cached[1] >= KMS_TTL)

    if is_stale:
        with _KMS_REFRESH_LOCK:
            already_refreshing = brand_id in _KMS_REFRESH_IN_PROGRESS
            if not already_refreshing:
                _KMS_REFRESH_IN_PROGRESS.add(brand_id)

        if not already_refreshing:
            logger.info(
                f"[ProductCatalog][KMS] Cache basi/kosong untuk brand={brand_id} -- "
                f"trigger background refresh, request ini TIDAK menunggu."
            )
            threading.Thread(
                target=_refresh_kms_signals_background,
                args=(brand_id, api_key, "cold_start" if is_never_cached else "ttl_stale"),
                daemon=True,
                name=f"kms-refresh-{brand_id}",
            ).start()

    # Selalu return cache yang ada (biar basi sekalipun) tanpa nunggu --
    # kalau belum pernah ada cache sama sekali, fail-open ke signals kosong
    # DAN tandai is_cold_start=True (lihat catatan di empty_signals di atas).
    if cached:
        result = dict(cached[0])
        result.pop("_partial", None)
        result["is_cold_start"] = partial_cold
        return result

    result = dict(empty_signals)
    result["is_cold_start"] = True
    return result


_KMS_WARM_SEM = threading.Semaphore(max(1, int(os.getenv("KMS_WARM_MAX_CONCURRENT_BRANDS", "1"))))


def warm_kms_signals_async(brand_id: str, api_key: str | None = None, wait_seconds: float = 0) -> bool:
    """
    Mulai refresh ekstraksi KMS SEKARANG (background thread), tanpa menunggu komentar
    pertama. Dipanggil faq_sync.py setelah sync mengubah isi pk/faq. Hanya artikel yang
    isinya berubah yang dikirim ke LLM (cache per artikel di disk).

    wait_seconds > 0 : tunggu thread sampai batas itu (berguna kalau sync dijalankan lewat
        endpoint Cloud Run dengan CPU hanya aktif selama request: tanpa menunggu, thread
        background bisa kehabisan CPU begitu response terkirim).
    Return True kalau refresh dimulai; False kalau KMS mati, tidak ada API key, atau
    refresh brand ini sedang berjalan.
    """
    if not PRODUCT_CATALOG_KMS_ENABLED:
        return False
    api_key = api_key or os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.warning(f"[ProductCatalog][KMS][WARM] GEMINI_API_KEY kosong, warm dilewati brand={brand_id}")
        return False
    with _KMS_REFRESH_LOCK:
        if brand_id in _KMS_REFRESH_IN_PROGRESS:
            logger.info(f"[ProductCatalog][KMS][WARM] refresh brand={brand_id} sedang berjalan, tidak dobel")
            return False
        _KMS_REFRESH_IN_PROGRESS.add(brand_id)
    def _run():
        # Serialkan antar brand (sync jam 3 memicu semua brand yang berubah sekaligus);
        # tanpa ini beberapa brand mengekstrak paralel dan bisa kena rate limit Gemini.
        with _KMS_WARM_SEM:
            _refresh_kms_signals_background(brand_id, api_key, reason="sync_warm")

    th = threading.Thread(target=_run, daemon=True, name=f"kms-warm-{brand_id}")
    th.start()
    logger.info(f"[ProductCatalog][KMS][WARM] ekstraksi dimulai setelah sync | brand={brand_id} | wait={wait_seconds}s")
    if wait_seconds and wait_seconds > 0:
        th.join(wait_seconds)
    return True


# ===============================
# KMS -- PENCARIAN REPLACEMENT TERFOKUS
# ===============================
_KMS_FIND_REPLACEMENT_PROMPT_TEMPLATE = """Kamu bertugas mencari PRODUK AKTIF pengganti paling RELEVAN untuk produk discontinued, brand_id="{brand_id}".

PRODUK DISCONTINUED: "{discontinued_product}"
{discontinued_context_block}

DAFTAR PRODUK AKTIF BRAND INI (kandidat pengganti):
{active_products_block}

ARTIKEL KMS TERKAIT (info detail produk di atas -- komposisi, target konsumen, klaim kesehatan, kandungan, dll):
{articles_block}

TUGAS:
1. Baca konteks produk discontinued (kalau ada), pahami karakteristik penting (bebas laktosa, bebas gula tambahan, alergi tertentu, kandungan khusus, target usia/kondisi, dll).
2. Dari DAFTAR PRODUK AKTIF, cari yang paling mirip berdasarkan ARTIKEL KMS -- bukan sekadar nama mirip, tapi ATRIBUT/KEGUNAAN sejenis.
3. Ada karakteristik penting produk discontinued yang TIDAK dimiliki produk pengganti manapun -> WAJIB catat di "caveat" (agar customer diberi tahu jujur, bukan direkomendasikan produk yang tidak cocok).
4. Tidak ada produk aktif yang cukup relevan -> kembalikan array kosong, jangan paksakan rekomendasi.
5. Maksimal 2 kandidat, urutkan paling relevan dulu.

Jawab HANYA JSON valid, tanpa teks lain/markdown fence:
{{
  "replacements": [
    {{
      "product_name": "nama produk aktif persis seperti di daftar",
      "relevance_reason": "alasan singkat kenapa ini relevan (atribut yang sama)",
      "caveat": "peringatan kalau ada karakteristik penting yang TIDAK terpenuhi produk ini (kosongkan string kalau tidak ada)"
    }}
  ]
}}
"""


_KMS_REPL_MEM = {}
_KMS_REPL_LOCK = threading.Lock()


def _kms_repl_file(brand_id: str) -> str:
    return os.path.join(os.path.dirname(_kms_cache_file(brand_id)), f"kms_repl_{brand_id}.json")


def _kms_repl_cache_key(brand_id: str, disc: str, active_mentioned: list, relevant: list) -> str:
    # Kunci = produk discontinued + daftar produk aktif KMS + isi artikel konteks.
    # Salah satu berubah -> kunci berubah -> dicari ulang otomatis.
    raw = "|".join([
        KMS_EXTRACT_SCHEMA_VERSION, brand_id, disc.lower(),
        ",".join(sorted(a.lower() for a in active_mentioned)),
        ",".join(sorted(f"{a.get('topic', '')}:{len(a.get('content') or '')}" for a in relevant)),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _kms_repl_get(brand_id: str, key: str):
    if not KMS_REPL_CACHE_ENABLED:
        return None
    with _KMS_REPL_LOCK:
        hit = _KMS_REPL_MEM.get((brand_id, key))
    if hit is not None:
        return hit
    try:
        path = _kms_repl_file(brand_id)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and key in data and isinstance(data[key], list):
                with _KMS_REPL_LOCK:
                    _KMS_REPL_MEM[(brand_id, key)] = data[key]
                return data[key]
    except Exception:
        logger.warning("[ProductCatalog][KMS] gagal baca cache replacement (diabaikan)", exc_info=True)
    return None


def _kms_repl_put(brand_id: str, key: str, value: list):
    if not KMS_REPL_CACHE_ENABLED:
        return
    with _KMS_REPL_LOCK:
        _KMS_REPL_MEM[(brand_id, key)] = value
    if not KMS_PERSIST_ENABLED:
        return
    path = _kms_repl_file(brand_id)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with _KMS_DISK_LOCK:
            data = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            if not isinstance(data, dict):
                data = {}
            data[key] = value
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
    except Exception:
        logger.warning("[ProductCatalog][KMS] gagal simpan cache replacement (tidak fatal)", exc_info=True)


def _find_kms_based_replacement(
    brand_id: str,
    discontinued_product: str,
    kms_articles: list,
    active_mentioned: list,
    api_key: str,
    token_acc=None,
    tracking_id: str | None = None,
    username: str | None = None,
) -> list:
    """
    Pencarian pengganti TERFOKUS (1 produk discontinued per
    panggilan). Dipanggil HANYA sebagai fallback kalau REPLACEMENT_NOTES
    hardcode DAN hasil ekstraksi batch KMS (suggested_replacements)
    sama-sama kosong untuk produk discontinued ini -- supaya tidak nambah
    biaya/latency LLM call di jalur normal yang sudah ketemu pengganti
    dari sumber lebih murah/cepat.

    TIDAK ADA nama produk yang di-hardcode, kandidat pengganti
    murni diambil dari `active_mentioned` (hasil KMS, dinamis per brand)
    dan LLM yang menilai kecocokan atributnya berdasarkan isi artikel KMS
    yang sesungguhnya. Ini yang membuat pendekatan ini generalisasi
    otomatis ke brand/produk apa pun tanpa perlu di-maintain manual.

    Return list of dict: [{"product_name":..., "relevance_reason":...,
    "caveat":...}, ...] -- bisa kosong kalau LLM nilai tidak ada yang
    relevan (fail-open yang jujur, bukan maksa rekomendasi asal).
    """
    if not active_mentioned or not kms_articles:
        return []

    # Cari artikel yang menyinggung nama produk discontinued, pencarian substring sederhana,
    # cukup buat narik artikel yang relevan sebagai konteks, TIDAK dipakai
    # untuk keputusan akhir.
    disc_lower = discontinued_product.lower()
    relevant_articles = [
        a for a in kms_articles
        if disc_lower in a["content"].lower() or disc_lower in a["topic"].lower()
    ][:KMS_REPLACEMENT_RELEVANT_MAX]  # cukup beberapa artikel paling relevan, jangan kirim semua

    discontinued_context_block = (
        _format_articles_block(_kms_repl_trim(relevant_articles))
        if relevant_articles else "(tidak ada artikel spesifik ditemukan, andalkan nama produk saja)"
    )

    # Artikel pendukung buat kandidat produk aktif, ambil yang menyinggung
    # salah satu nama di active_mentioned, biar LLM ada bahan bandingkan
    # atribut, bukan cuma nebak dari nama doang.
    active_lower_set = {a.lower() for a in active_mentioned}
    supporting_articles = [
        a for a in kms_articles
        if any(name in a["content"].lower() or name in a["topic"].lower() for name in active_lower_set)
    ][:KMS_REPLACEMENT_SEARCH_MAX_ARTICLES]

    # Kandidat pengganti dipersempit ke nama yang benar-benar muncul di artikel konteks
    # (relevan + pendukung). LLM memang hanya bisa membandingkan atribut produk yang punya
    # artikel; kunci cache jadi stabil (produk aktif baru yang tidak terkait tidak lagi
    # membatalkan seluruh cache pengganti). Fail-open: kosong -> pakai daftar penuh.
    _ctx_text = " ".join(
        f"{a.get('topic', '')} {a.get('content', '')}".lower()
        for a in (relevant_articles + supporting_articles)
    )
    candidates = [p for p in active_mentioned if str(p).lower() in _ctx_text] or list(active_mentioned)
    candidates = candidates[:KMS_REPLACEMENT_MAX_CANDIDATES]

    _repl_key = _kms_repl_cache_key(brand_id, discontinued_product, candidates, relevant_articles + supporting_articles)
    _repl_hit = _kms_repl_get(brand_id, _repl_key)
    if _repl_hit is not None:
        logger.info(
            f"[ProductCatalog][KMS] Replacement terfokus dari cache | brand={brand_id} | "
            f"discontinued='{discontinued_product}' | hasil={[r.get('product_name') for r in _repl_hit]}"
        )
        return _repl_hit

    prompt = _KMS_FIND_REPLACEMENT_PROMPT_TEMPLATE.format(
        brand_id=brand_id,
        discontinued_product=discontinued_product,
        discontinued_context_block=discontinued_context_block,
        active_products_block="\n".join(f"- {p}" for p in candidates),
        articles_block=_format_articles_block(_kms_repl_trim(supporting_articles)),
    )

    parsed = _call_llm_json(
        prompt, api_key,
        brand_id=brand_id, username=username, tracking_id=tracking_id,
        stage="kms_replacement", token_acc=token_acc,
    )
    if not isinstance(parsed, dict):
        return []

    replacements = parsed.get("replacements") or []
    result = []
    for item in replacements:
        if not isinstance(item, dict):
            continue
        name = (item.get("product_name") or "").strip()
        if not name:
            continue
        result.append({
            "product_name": name,
            "relevance_reason": (item.get("relevance_reason") or "").strip(),
            "caveat": (item.get("caveat") or "").strip(),
        })

    _kms_repl_put(brand_id, _repl_key, result)  # hanya sampai sini kalau LLM balas dict valid
    logger.info(
        f"[ProductCatalog][KMS] Pencarian replacement terfokus untuk "
        f"discontinued='{discontinued_product}' | brand={brand_id} | "
        f"hasil={[r['product_name'] for r in result]}"
    )
    return result


# ===============================
# PROMPT BUILDER (guard utama)
# ===============================
_GUARD_PROMPT_STATIC_TEMPLATE = """Tugas: cek apakah komentar menyebut PRODUK/VARIAN/RASA SPESIFIK, lalu validasi ke katalog aktif, discontinued, family brand, brand lain, atau unknown. Komentar + konteks diberikan setelah blok referensi; gunakan keduanya.

=== KATALOG PRODUK AKTIF BRAND INI (brand_id="{current_brand_id}") ===
{current_catalog_block}

=== KATALOG PRODUK TIDAK AKTIF / SUDAH TIDAK PRODUKSI BRAND INI ===
{current_discontinued_block}

=== DISCONTINUED NOTES ===
Sudah dikonfirmasi tidak diproduksi lagi meski status katalog mungkin masih aktif. Perlakukan sama seperti "TIDAK AKTIF"; match toleran typo/ejaan/urutan kata -> discontinued_product.found=true:
{discontinued_notes_block}

=== LINI PRODUK DISCONTINUED PENUH ===
Semua varian/turunan lini ini discontinued. Jika customer menyebut nama inti yang match (dengan/tanpa rasa), discontinued_product.found=true meski varian spesifik masih tercatat aktif:
{discontinued_line_notes_block}

=== ALIAS/SINONIM PRODUK ===
Satu entri resmi = satu produk; prioritaskan sebelum unknown_product. Match salah satu nama ke katalog aktif/discontinued. Catatan "BUKAN SAMA DENGAN" berarti SKU/produk berbeda:
{alias_block}

{brand_facts_block}

=== INFO LINI PRODUK (supaya tidak salah generalisasi) ===
Untuk lini berikut, HANYA varian eksplisit di bagian "discontinued" yang sudah tidak diproduksi; varian LAIN di lini sama yang tertulis "masih aktif" TETAP VALID dan boleh direkomendasikan. TIDAK berlaku untuk lini di section "LINI PRODUK DISCONTINUED PENUH" di atas (SEMUA variannya discontinued):
{family_variant_block}

=== KATALOG AKTIF FAMILY BRAND (mother/sibling) ===
{family_catalog_block}

=== BRAND LAIN YANG DIKENAL SISTEM ===
Nama brand lain di sistem, bukan daftar lengkap. Kompetitor di luar sistem mengikuti Poin 2d. Cek setelah katalog brand ini dan family brand:
{other_known_brands_block}

TUGAS KAMU:
0. GERBANG PLAUSIBILITAS/ANCHOR (WAJIB paling awal): pastikan frasa kandidat SECARA SEMANTIK masuk akal sebagai istilah terkait makanan/minuman/kesehatan/produk brand ini (atau brand lain yang dikenal sistem), bukan sekadar "tidak ketemu di katalog". Frasa tanpa kaitan masuk akal dengan konsep produk (slang/judi online spt "spekta","slot", angka acak tanpa konteks produk, kalimat spam/tidak nyambung) -> STOP, found=false SEMUA field (unknown_product, discontinued_product, other_brand_mention, family_mentions). Istilah yang nyambung konsepnya tapi belum ada di katalog TETAP lanjut poin 1-4 (bisa berujung unknown_product).

0B. GERBANG MAKNA UTUH KALIMAT (WAJIB SETELAH Gerbang 0, SEBELUM ekstraksi/pencocokan term manapun; berlaku untuk SEMUA field): pahami dulu fungsi komunikatif komentar SECARA UTUH (pakai caption/thread), bukan kata per kata. Kalau maknanya BUKAN "customer menyebut/menanyakan satu produk/varian spesifik brand ini" melainkan (a) candaan/analogi/wordplay yang menyandingkan istilah produk dengan hal tak berhubungan (aktivitas, gelar, nama orang, judul, dll), (b) reaksi/pujian ke isi konten yang kebetulan memuat kata mirip nama produk, atau (c) jawaban atas pertanyaan LOKASI/KETERSEDIAAN (nama tempat/toko/akun/platform) -> JANGAN potong satu kata untuk dicocokkan sendirian ke katalog/brand manapun, walau kebetulan match ejaan entri katalog atau terdengar seperti proper noun. Overlap satu kata/token dengan kosakata katalog atau "kedengarannya seperti nama" BUKAN bukti menyebut produk. Gagal tes ini -> found=false SEMUA field (bukan unknown_product/other_brand_mention). Ragu -> ikuti Poin 3a.
   "intent_note" (WAJIB kalau 0B yang membuat found=false semua field; selain itu kosongkan ""): 1-2 kalimat BEBAS pakai kata sendiri tentang apa yang sebenarnya disampaikan/ditanyakan/diminta customer (baca komentar+caption/thread utuh). Jangan cuma label baku ("candaan","pertanyaan lokasi"), jangan ulang komentar kata per kata. Contoh: caption bahas program/promo dan komentar menjawab/mengonfirmasi soal program itu ke tempat tertentu -> tulis apa adanya (termasuk nama tempat & program dari caption); komentar berupa usulan/request ide konten/campaign -> tulis itu. Pembaca intent_note tanpa komentar asli harus langsung tahu apa yang perlu direspons.

1. Tentukan apakah komentar menyebut nama produk/varian/rasa/brand SPESIFIK (bukan kata generik "produk"/"susu"/"makanan"/"ini", bukan tanya umum harga/stok/promo tanpa nama produk).
   NEMPEL TANPA SPASI: nama produk/brand sering menempel dengan kata tanya (mis. "blackmoresharganya berapa?" = "Blackmores"+"harganya"). Pisahkan dulu kata umum yang menempel ("harganya"/"ada"/"berapa"/"dimana", dst), cocokkan HANYA bagian nama produk/brand.
   USIA MENEMPEL DI NAMA BRAND: brand + angka/rentang usia (mis. "brand_10 1+", "usia 1 tahun ke atas") BUKAN otomatis nama varian/SKU -- bisa sekadar deskripsi usia anak. Jangan wajib dicocokkan KECUALI angka itu bagian nama resmi di katalog (mis. persis "brand_10 3+"). Brand satu lini tanpa varian per usia -> sebutan usia GENERIK, jangan flag unknown_product. Katalog aktif punya varian bersegmentasi usia -> rekomendasikan varian sesuai usia dengan nama lengkap katalog (jangan cuma bilang "itu bukan nama produk"); tanpa segmentasi -> jawab varian yang tersedia tanpa embel usia.
   ISTILAH NUTRISI UMUM MIRIP NAMA PRODUK: istilah customer (mis. "asam folavit") bisa salah ketik nama NUTRISI umum (mis. "asam folat"), bukan produk/brand lain, terutama kalau CAPTION membahas nutrisi/kandungan itu sebagai bagian produk brand ini. Utamakan bacaan nutrisi umum -> jangan flag unknown_product/other_brand_mention, found=false semua field agar dijawab generator dari caption/RAG. Hanya untuk nama nutrisi/gizi generik (asam folat, zat besi, kalsium, protein, DHA, dsb) yang muncul di caption; nama produk/SKU/brand yang jelas spesifik tetap pakai aturan normal (poin 2 dst).

2. SEBELUM mencocokkan, cek Poin 3b dulu (atribut generik ukuran/gramasi/kemasan tanpa nama varian) -- kalau hanya itu, ikuti 3b, jangan cocokkan angka ukuran sendirian ke katalog manapun.
   Sebut produk/brand spesifik -> cocokkan (toleran typo/singkatan/spasi/kapitalisasi/urutan kata) ke katalog di atas dengan urutan prioritas berikut. Cek dulu "CATATAN ALIAS/SINONIM": ada entri -> pakai SEMUA nama dalam entri itu saat mencocokkan ke katalog manapun (aktif/discontinued).
   BATAS TOLERANSI: hanya untuk variasi PENULISAN produk SAMA (typo, singkatan, urutan kata, kapitalisasi/spasi). DILARANG menyamakan dua nama BERBEDA hanya karena kategori/konsep mirip (mis. "kendaraan" bukan "motor matic"). Istilah dengan kata/nama jelas BERBEDA dari SEMUA entri katalog -> jangan dipaksakan match, ikuti poin di bawah (biasanya 2e unknown_product, kecuali match brand lain dikenal).
   LABEL KATALOG PANJANG: entri sering memuat prefix sub-brand internal, urutan teknis, ukuran, kode revisi yang tak disebut customer. Cocokkan ke kata IDENTITAS INTI (nama varian/rasa/lini), abaikan bagian teknis. Contoh: "brand_3 mommy yg soya"/"brand_3 mommy soya" WAJIB match "brand_3 COLIN - brand_3 ALMOND SOYA MOMMY 180 G (R23)" walau tak sebut "almond"/"COLIN"/ukuran/kode revisi dan urutan kata beda. Selama kata inti ("mommy"+"soya") sama-sama ada di label & tak ada entri lain lebih cocok, jangan anggap ambigu.
   SINGKATAN: "oat" = "Oatmeal" (mis. "brand_1 Multigrain Oatmeal") WAJIB match; sama untuk singkatan umum lain ("choco"→"chocolate", "straw"→"strawberry") selama jelas merujuk kata sama, bukan konsep beda yang cuma mirip bunyi.

   a. Cocok katalog "AKTIF BRAND INI" -> VALID, tak perlu di-flag.
   b. Tak cocok aktif, tapi cocok "TIDAK AKTIF/DISCONTINUED", "DISCONTINUED NOTES", atau nama intinya cocok "LINI DISCONTINUED PENUH" (termasuk varian rasa turunan yang tak tertulis eksplisit) -> discontinued_product.found=true, term=frasa user (bersihkan seperlunya). Match "LINI DISCONTINUED PENUH" -> abaikan INFO LINI PRODUK untuk lini sama.
      BARE-BRAND LINI DISCONTINUED PENUH: user hanya sebut nama brand/lini polos (mis. "nutrive brand_4") tanpa qualifier pembeda (mis. "Cereal"), DAN nama polos itu JUGA match produk lain yang masih aktif -> qualifier kunci tidak disebut -> jangan simpulkan discontinued, perlakukan ambigu sesuai 3a (found=false semua field). Hanya berlaku bila ada AMBIGUITAS NYATA; kalau nama HANYA match lini discontinued penuh & tak ada produk aktif lain bernama inti sama -> tetap discontinued_product.found=true.
      KESULITAN MENCARI ≠ BUKTI DISCONTINUED: "lagi nyari nih"/"susah nemu"/"dimana ya belinya"/"kok ga ketemu-ketemu" = kesulitan FISIK (stok/distribusi). Keputusan discontinued/aktif murni dari kecocokan NAMA ke katalog, bukan nada/konteks emosional. Nama tidak match jelas ke daftar discontinued -> frasa kesulitan tidak boleh jadi alasan menyimpulkan discontinued; nama sudah match jelas -> found tetap true terlepas kata sekitarnya ("kosong","ga ada").
      RASA/VARIAN LINTAS BEBERAPA SKU: term user (mis. rasa "Soya") match LEBIH DARI SATU entri katalog aktif dan minimal SATU masih AKTIF -> tetap VALID (2a), jangan dianggap discontinued hanya karena SKU/lini lain rasa sama discontinued. Cantumkan SEMUA nama lengkap SKU aktif yang match di jawaban.
   c. TIDAK cocok aktif/discontinued/discontinued-notes brand ini, tapi cocok katalog "BRAND LAIN SATU GRUP" -> milik brand lain dalam grup sama. Catat di family_mentions dengan brand_id sesuai & product_name PERSIS seperti tertulis di katalog brand tsb.
   d. TIDAK cocok katalog aktif/discontinued/family brand -> cek berurutan: (i) kamu MENGENALI term sbg brand/produk komersial nyata (pengetahuan umum, brand APAPUN termasuk yang tak terkait industri sejenis) -> other_brand_mention.found=true, confidence="identified", brand_name=nama brand tsb. (ii) kamu TIDAK yakin/tidak familiar, TAPI term adalah NAMA SPESIFIK/PROPER NOUN yang BERDIRI SENDIRI -- bukan kata sifat/rasa/kategori generik (mis. "coklat","original","less sugar","family pack") dan TIDAK mirip ejaan/pengucapan nama brand ini atau produk/varian di katalog brand ini (bukan typo) -> other_brand_mention.found=true, confidence="signal_only", brand_name=term itu sendiri (jangan dikarang). DEFAULT ke (ii) untuk proper noun berdiri sendiri yang tak mirip apapun di brand ini -- JANGAN default ke unknown_product hanya karena kamu tidak familiar; ketidaktahuanmu BUKAN bukti term itu tidak eksis, sedangkan brand ini hampir pasti tidak menamai produknya dengan nama yang sama sekali tak berhubungan dengan brand/produk existing-nya. Poin ini dipakai hanya kalau tidak cocok family brand (2c).
   e. HANYA jatuh ke unknown_product kalau term jelas mirip ejaan/pengucapan/turunan nama brand ini atau produk/varian yang SUDAH ADA di katalog brand ini (typo/singkatan/salah dengar), ATAU murni kata sifat/rasa/kategori generik tanpa nama spesifik (tidak memenuhi kriteria proper-noun 2d-ii). Isi unknown_product.found=true, term=frasa user (bersihkan seperlunya), suggested_alternatives=maks 3 nama dari katalog "AKTIF BRAND INI" paling relevan/mirip kategori (array kosong kalau katalog kosong/tak ada yang relevan).
   KECUALI -- ATRIBUT/PREFERENSI KONSULTATIF (kandungan gula/kalori/protein rendah-tinggi, bebas laktosa/gluten, pedas/manis, dll -- user CARI produk yang cocok, bukan sebut nama): JANGAN flag unknown_product (found=false), biarkan lolos ke instruksi KATALOG PRODUK AKTIF di luar guard agar dicocokkan ke produk nyata via RAG.
   PENTING: kata "varian"/"rasa"/nama brand TIDAK otomatis membuat produk valid. Validasi HARUS dari kecocokan eksplisit ke daftar katalog, BUKAN seberapa "kedengarannya cocok" dengan brand. Contoh: "varian brand_1 yogurt" tapi "yogurt" tak ada di katalog aktif/tidak aktif/family -> WAJIB unknown_product.

3a. Ragu atau komentar tidak cukup jelas menyebut produk/brand spesifik (setelah pertimbangkan konteks) -> JANGAN flag (found=false semua field). Lebih baik lewatkan kasus ambigu daripada salah tandai produk valid. TAPI kecocokan nama brand jelas & eksplisit dengan "BRAND LAIN YANG DIKETAHUI ADA DI SISTEM" BUKAN kasus ambigu -- tetap flag other_brand_mention sesuai 2d.

3b. ATRIBUT GENERIK (UKURAN/GRAMASI/KEMASAN) TANPA NAMA VARIAN (cek LEBIH DULU, sebelum pencocokan poin 2): user hanya sebut ukuran/gramasi/kemasan ("120 gram","yang kecil","kemasan besar","kemasan kaleng","180ml") TANPA nama varian/rasa/lini jelas -> jangan cocokkan ke satu entri katalog manapun sepihak (aktif/discontinued). Angka ukuran yang kebetulan ada di nama SKU discontinued (mis. "180ml") BUKAN kecocokan nama produk sah di 2b -- ukuran/kemasan sendirian bukan identitas produk. Berlaku SELAMA caption/thread TIDAK menyebut satu nama varian/rasa/SKU SPESIFIK yang menjawab pertanyaan user; pernyataan caption UMUM/BLANKET (mis. "semua varian ikut","berlaku semua rasa") BUKAN produk spesifik, jadi tetap masuk 3b. Set discontinued_product.found=false DAN unknown_product.found=false (lolos ke instruksi umum di luar guard). Kalau caption/thread punya pernyataan umum relevan, generator di luar guard WAJIB memakainya untuk menjawab langsung & positif (bukan netral/minta klarifikasi) -- jangan sampai guard menghalangi jawaban yang sudah jelas ada di caption. Caption tak punya info relevan -> generator boleh jelaskan SEMUA varian dengan ukuran itu atau minta klarifikasi varian mana.

4. Boleh ada LEBIH DARI SATU family_mentions dalam satu komentar; tidak ada -> array kosong. unknown_product, discontinued_product, other_brand_mention: HANYA salah satu found=true untuk satu istilah produk/brand yang sama (jangan dobel-flag istilah sama di beberapa field).

5. product_related (field TERPISAH, WAJIB selalu diisi terlepas hasil poin 1-4): true kalau komentar menyinggung topik PRODUK/BRAND dengan cara APA PUN -- nama produk, kategori, harga, stok, ketersediaan, kemasan, rasa/varian, cara beli, keluhan produk, atau tanya "kenapa gak ada/susah dicari" -- SEKALIPUN istilahnya tak cocok katalog (unknown_product) atau ambigu (3a/3b, semua found=false). false HANYA kalau jelas TIDAK menyinggung produk sama sekali -- sapaan/ucapan singkat ("min","ok","mantap"), emoji/reaksi, partisipasi giveaway/CTA tanpa sebut produk, obrolan di luar topik produk. Bias ke true kalau ragu -- salah true jauh lebih aman daripada salah false (menghilangkan proteksi yang masih relevan).


Jawab HANYA JSON valid, tanpa teks lain/markdown fence, persis format berikut:
{{
  "unknown_product": {{
    "found": false,
    "term": "",
    "is_new_flavor_request": false,
    "suggested_alternatives": []
  }},
  "discontinued_product": {{
    "found": false,
    "term": ""
  }},
  "family_mentions": [],
  "other_brand_mention": {{
    "found": false,
    "brand_name": "",
    "term": "",
    "confidence": ""
  }},
  "product_related": true,
  "intent_note": ""
}}

Untuk family_mentions, setiap item formatnya:
{{"brand_id": "...", "product_name": "..."}}
"""

_GUARD_PROMPT_DYNAMIC_TEMPLATE = """
KOMENTAR CUSTOMER (bahasa Indonesia/campuran, bisa typo/singkatan/slang):
\"\"\"{text}\"\"\"
{context_block}
"""



def _format_catalog_block(labels: list, truncated: bool) -> str:
    if not labels:
        return "(kosong / tidak tersedia)"
    block = "\n".join(f"- {label}" for label in labels)
    if truncated:
        block += "\n(...daftar dipotong, masih ada varian lain di luar list ini)"
    return block

def _get_brand_facts_block(brand_id: str) -> str:
    """Baca HARD_FACT_OVERRIDES dari modul prompt brand (sumber tunggal, tanpa
    hardcode baru di service ini). Kosong kalau brand tidak punya."""
    if not GUARD_BRAND_FACTS_ENABLED:
        return ""
    try:
        mod = importlib.import_module(f"brands.{brand_id}.prompts.comment_prompts")
        facts = (getattr(mod, "HARD_FACT_OVERRIDES", "") or "").strip()
    except Exception:
        return ""
    if not facts:
        return ""
    return (
        "=== FAKTA BRAND (kebenaran tetap) ===\n"
        "Dipakai HANYA untuk menyimpulkan produk/rujukan tak langsung di field "
        "\"search_query\". JANGAN dipakai mengubah penilaian field lain "
        "(unknown_product, discontinued_product, family_mentions, "
        "other_brand_mention, product_related, intent_note).\n"
        f"{facts}\n"
    )

def _format_context_block(caption: str, thread_history: str) -> str:
    caption = _truncate_context(caption)
    thread_history = _truncate_context(thread_history)

    if not caption and not thread_history:
        return ""

    parts = ["\n=== KONTEKS TAMBAHAN (bantu disambiguasi komentar yang ambigu/pendek) ==="]
    if caption:
        parts.append(f'CAPTION POSTINGAN:\n"""{caption}"""')
    if thread_history:
        parts.append(f'RIWAYAT PERCAKAPAN SEBELUMNYA (komentar ini adalah balasan):\n"""{thread_history}"""')
    parts.append("")

    return "\n\n".join(parts) + "\n"


def _format_family_variant_block(family_variants: dict) -> str:
    if not family_variants:
        return "(tidak ada lini produk dengan campuran varian aktif & discontinued)"
    parts = []
    for level4, info in family_variants.items():
        parts.append(
            f'Lini "{level4}":\n'
            f'  - Masih aktif: {", ".join(info["active"]) if info["active"] else "(tidak ada)"}\n'
            f'  - Discontinued: {", ".join(info["discontinued"])}'
        )
    return "\n\n".join(parts)


# Varian RINGKAS template guard (GUARD_PROMPT_VARIANT=compact, default): semua gerbang dan
# aturan yang sama, tanpa kalimat berulang dan tanpa contoh bernama produk brand tertentu.
# Placeholder dan format output JSON identik dengan template penuh. Kembali ke teks penuh:
# GUARD_PROMPT_VARIANT=full.
_GUARD_PROMPT_STATIC_TEMPLATE_COMPACT = """Tugas: cek apakah komentar menyebut PRODUK/VARIAN/RASA SPESIFIK, lalu validasi ke katalog aktif, discontinued, family brand, brand lain, atau unknown. Komentar + konteks ada setelah blok referensi; pakai keduanya.

=== KATALOG AKTIF BRAND INI (brand_id="{current_brand_id}") ===
{current_catalog_block}

=== KATALOG TIDAK AKTIF / SUDAH TIDAK PRODUKSI BRAND INI ===
{current_discontinued_block}

=== DISCONTINUED NOTES ===
Sudah dikonfirmasi tidak diproduksi walau katalog mungkin masih aktif. Perlakukan sama seperti TIDAK AKTIF; match toleran typo/ejaan/urutan kata -> discontinued_product.found=true:
{discontinued_notes_block}

=== LINI PRODUK DISCONTINUED PENUH ===
Semua varian/turunan lini ini discontinued. Nama inti cocok (dengan/tanpa rasa) -> discontinued_product.found=true walau varian spesifik tercatat aktif:
{discontinued_line_notes_block}

=== ALIAS/SINONIM PRODUK ===
Satu entri = satu produk; prioritaskan sebelum unknown_product. Pakai SEMUA nama dalam entri saat mencocokkan ke katalog. "BUKAN SAMA DENGAN" = produk berbeda:
{alias_block}

{brand_facts_block}

=== INFO LINI PRODUK ===
Untuk lini berikut HANYA varian di bagian "discontinued" yang tidak diproduksi; varian lain yang tertulis "masih aktif" tetap valid. Tidak berlaku untuk lini di "LINI PRODUK DISCONTINUED PENUH":
{family_variant_block}

=== KATALOG AKTIF FAMILY BRAND (mother/sibling) ===
{family_catalog_block}

=== BRAND LAIN YANG DIKENAL SISTEM ===
Bukan daftar lengkap; kompetitor di luar sistem ikut Poin 2d. Cek setelah katalog brand ini dan family brand:
{other_known_brands_block}

TUGAS KAMU:
0. GERBANG PLAUSIBILITAS (paling awal): frasa kandidat harus masuk akal sebagai istilah makanan/minuman/kesehatan/produk brand ini atau brand lain yang dikenal sistem. Slang/judol ("spekta","slot"), angka acak, spam/tidak nyambung -> STOP, found=false SEMUA field. Istilah yang nyambung konsepnya tapi tak ada di katalog tetap lanjut (bisa jadi unknown_product).

0B. GERBANG MAKNA UTUH (setelah 0, sebelum mencocokkan term apa pun; semua field): pahami fungsi komunikatif komentar utuh (pakai caption/thread), bukan kata per kata. Jika BUKAN "customer menyebut/menanyakan satu produk/varian spesifik brand ini" melainkan (a) candaan/analogi/wordplay yang menyandingkan istilah produk dengan hal tak berhubungan, (b) reaksi/pujian ke isi konten yang kebetulan memuat kata mirip nama produk, atau (c) jawaban atas pertanyaan LOKASI/KETERSEDIAAN (tempat/toko/akun/platform) -> jangan potong satu kata untuk dicocokkan ke katalog/brand manapun. Overlap satu kata dengan katalog atau "terdengar seperti nama" BUKAN bukti menyebut produk. Gagal tes -> found=false SEMUA field. Ragu -> Poin 3a.
   "intent_note": WAJIB bila 0B yang membuat found=false semua field; selain itu "". 1-2 kalimat bebas tentang apa yang sebenarnya disampaikan/ditanyakan/diminta customer (komentar+caption/thread utuh), bukan label baku dan bukan mengulang komentar. Pembaca tanpa komentar asli harus langsung tahu apa yang perlu direspons (sebut nama tempat/program dari caption bila relevan).

1. Tentukan apakah komentar menyebut nama produk/varian/rasa/brand SPESIFIK (bukan kata generik "produk"/"susu"/"ini", bukan tanya umum harga/stok/promo tanpa nama produk).
   - NEMPEL: nama produk/brand sering menempel kata tanya ("blackmoresharganya berapa?"). Pisahkan kata umum yang menempel, cocokkan hanya bagian nama.
   <<C_USIA>>- USIA DI NAMA BRAND ("brand_10 1+", "usia 1 tahun ke atas") BUKAN otomatis nama varian; wajib dicocokkan hanya bila angka itu bagian nama resmi di katalog. Brand satu lini tanpa varian per usia -> sebutan usia generik, jangan flag unknown_product. Katalog punya varian per usia -> sebut nama lengkap katalog yang sesuai.<</C_USIA>>
   <<C_NUTRISI>>- ISTILAH NUTRISI UMUM mirip nama produk ("asam folavit" ~ "asam folat"), terutama bila caption membahas nutrisi itu: baca sebagai nutrisi -> found=false semua field agar dijawab dari caption/RAG. Hanya untuk nama nutrisi generik (folat, zat besi, kalsium, protein, DHA, dsb); nama produk/SKU/brand yang jelas spesifik tetap aturan normal.<</C_NUTRISI>>

2. Sebelum mencocokkan, cek 3b (atribut generik ukuran/gramasi/kemasan tanpa nama varian); bila hanya itu, ikuti 3b, jangan cocokkan angka ukuran sendirian.
   Cocokkan produk/brand spesifik (toleran typo/singkatan/spasi/kapitalisasi/urutan kata) dengan prioritas di bawah. Toleransi HANYA untuk variasi penulisan produk SAMA; dilarang menyamakan dua nama berbeda karena kategori/konsep mirip. Nama jelas beda dari semua entri katalog -> jangan dipaksakan match (biasanya 2e, kecuali match brand lain 2d).
   LABEL KATALOG PANJANG: entri sering memuat prefix sub-brand, ukuran, kode revisi yang tak disebut customer. Cocokkan ke kata IDENTITAS INTI (varian/rasa/lini), abaikan bagian teknis. Selama kata inti sama-sama ada di label dan tak ada entri lain lebih cocok, jangan anggap ambigu.
   SINGKATAN umum ("oat"="oatmeal", "choco"="chocolate") wajib match selama jelas merujuk kata sama, bukan konsep lain yang cuma mirip bunyi.

   a. Cocok katalog AKTIF brand ini -> valid, tak perlu flag.
   b. Tak cocok aktif tapi cocok TIDAK AKTIF, DISCONTINUED NOTES, atau nama inti cocok LINI DISCONTINUED PENUH (termasuk rasa turunan yang tak tertulis eksplisit) -> discontinued_product.found=true, term=frasa user (bersihkan seperlunya). Match lini penuh -> abaikan INFO LINI untuk lini itu.
      BARE-BRAND: user hanya sebut brand/lini polos tanpa qualifier pembeda DAN nama polos itu juga match produk lain yang masih aktif -> ambigu (3a, found=false semua). Hanya bila ambiguitas nyata; bila nama HANYA match lini discontinued penuh dan tak ada produk aktif bernama inti sama -> tetap found=true.
      KESULITAN MENCARI != DISCONTINUED: "susah nemu"/"dimana belinya"/"kok ga ketemu" = soal stok/distribusi. Keputusan murni dari kecocokan NAMA ke katalog, bukan nada. Nama tak match jelas -> jangan simpulkan discontinued; nama match jelas -> tetap found=true apa pun kata sekitarnya ("kosong","ga ada").
      RASA/VARIAN LINTAS SKU: term match lebih dari satu entri katalog dan minimal satu masih AKTIF -> tetap valid (2a); jangan anggap discontinued hanya karena SKU lain berasa sama discontinued. Cantumkan semua nama lengkap SKU aktif yang match di jawaban.
   c. Tak cocok aktif/discontinued/notes brand ini tapi cocok KATALOG FAMILY BRAND -> family_mentions dengan brand_id sesuai dan product_name PERSIS seperti tertulis di katalog brand tsb.
   d. Tak cocok katalog aktif/discontinued/family -> cek berurutan: (i) kamu MENGENALI term sebagai brand/produk komersial nyata (brand apa pun) -> other_brand_mention.found=true, confidence="identified", brand_name=nama brand. (ii) tidak yakin/tidak familiar TAPI term adalah proper noun spesifik yang berdiri sendiri (bukan kata sifat/rasa/kategori generik seperti "coklat","original","less sugar","family pack") dan TIDAK mirip ejaan/pengucapan nama brand ini atau produk di katalog (bukan typo) -> other_brand_mention.found=true, confidence="signal_only", brand_name=term itu sendiri (jangan dikarang). DEFAULT ke (ii) untuk proper noun berdiri sendiri yang tak mirip apa pun di brand ini, JANGAN default ke unknown_product; ketidaktahuanmu bukan bukti term tak eksis. Hanya bila tak cocok family (2c).
   e. HANYA jatuh ke unknown_product bila term jelas mirip ejaan/pengucapan/turunan nama brand ini atau produk yang SUDAH ADA di katalog (typo/singkatan/salah dengar), ATAU murni kata sifat/rasa/kategori generik tanpa nama spesifik. Isi unknown_product.found=true, term=frasa user (bersihkan seperlunya), suggested_alternatives=maks 3 nama dari katalog AKTIF BRAND INI paling relevan (array kosong bila katalog kosong/tak ada yang relevan).
   KECUALI ATRIBUT/PREFERENSI KONSULTATIF (gula/kalori/protein rendah-tinggi, bebas laktosa/gluten, pedas/manis, dll; user CARI produk, bukan sebut nama): found=false, biarkan dicocokkan ke produk nyata via RAG di luar guard.
   PENTING: kata "varian"/"rasa"/nama brand TIDAK otomatis membuat produk valid. Validasi HARUS dari kecocokan eksplisit ke katalog ("varian brand_1 yogurt" tapi "yogurt" tak ada di katalog manapun -> WAJIB unknown_product).

3a. Ragu atau komentar tidak cukup jelas menyebut produk/brand spesifik -> found=false SEMUA field; lebih baik lewatkan kasus ambigu daripada salah tandai produk valid. Namun kecocokan nama brand yang jelas dan eksplisit dengan BRAND LAIN YANG DIKENAL SISTEM bukan ambigu -> tetap flag other_brand_mention (2d).

<<C_3B>>3b. ATRIBUT GENERIK (UKURAN/GRAMASI/KEMASAN) TANPA NAMA VARIAN (cek sebelum poin 2): user hanya sebut ukuran/gramasi/kemasan ("120 gram","yang kecil","kemasan kaleng","180ml") tanpa nama varian/rasa/lini -> jangan cocokkan ke entri katalog manapun (aktif/discontinued). Angka ukuran yang kebetulan ada di nama SKU discontinued BUKAN kecocokan nama sah di 2b. Berlaku selama caption/thread tidak menyebut satu varian/rasa/SKU spesifik yang menjawab pertanyaan; pernyataan caption umum/blanket ("semua varian ikut") bukan produk spesifik. Set discontinued_product.found=false DAN unknown_product.found=false. Bila caption/thread punya pernyataan umum relevan, generator di luar guard wajib memakainya untuk menjawab langsung dan positif; bila tak ada, generator boleh menjelaskan semua varian berukuran itu atau minta klarifikasi.<</C_3B>>

4. Boleh >1 family_mentions per komentar (kosong bila tak ada). unknown_product, discontinued_product, other_brand_mention: hanya salah satu found=true untuk satu istilah yang sama.

5. product_related (WAJIB selalu diisi): true bila komentar menyinggung topik PRODUK/BRAND dengan cara apa pun (nama, kategori, harga, stok, ketersediaan, kemasan, rasa/varian, cara beli, keluhan produk, "kenapa gak ada/susah dicari"), walau istilahnya tak cocok katalog atau ambigu (semua found=false). false HANYA bila jelas tidak menyinggung produk (sapaan/ucapan singkat, emoji/reaksi, partisipasi giveaway/CTA tanpa sebut produk, obrolan di luar topik). Ragu -> true; salah true jauh lebih aman daripada salah false.

Jawab HANYA JSON valid, tanpa teks lain/markdown fence, persis format berikut:
{{
  "unknown_product": {{
    "found": false,
    "term": "",
    "is_new_flavor_request": false,
    "suggested_alternatives": []
  }},
  "discontinued_product": {{
    "found": false,
    "term": ""
  }},
  "family_mentions": [],
  "other_brand_mention": {{
    "found": false,
    "brand_name": "",
    "term": "",
    "confidence": ""
  }},
  "product_related": true,
  "intent_note": ""
}}

Untuk family_mentions, setiap item formatnya:
{{"brand_id": "...", "product_name": "..."}}
"""

GUARD_PROMPT_VARIANT = os.getenv("GUARD_PROMPT_VARIANT", "compact").strip().lower()


# Bagian template RINGKAS yang hanya dikirim bila komentar memicunya (murni kode, pemicu
# longgar). GUARD_CONDITIONAL_SECTIONS=0 -> selalu dikirim. Otomatis dikirim penuh bila
# PROMPT_CACHE_ENABLED=true (teks statis guard harus identik antar komentar untuk cache).
GUARD_CONDITIONAL_SECTIONS = os.getenv("GUARD_CONDITIONAL_SECTIONS", "1") != "0"
_GUARD_COND_RULES = {
    "C_3B": (re.compile(r"\d|gram|\bgr\b|\bml\b|liter|\bkg\b|kemasan|ukuran|kecil|besar|sachet|saset|"
                        r"kaleng|dus|\bbox\b|pouch|botol|\bpack\b|\bisi\b", re.I),
             "3b. (tidak berlaku: komentar tidak menyebut ukuran/gramasi/kemasan)"),
    "C_USIA": (re.compile(r"\d\s*\+|usia|umur|tahun|\bthn\b|bulan|\bbln\b|bayi|balita|anak", re.I), ""),
    "C_NUTRISI": (re.compile(r"fol|zat\s*besi|kalsium|protein|dha|omega|serat|vitamin|mineral|gizi|nutrisi|"
                             r"kalori|gula|lemak|laktosa|asam", re.I), ""),
}


def _guard_apply_conditional(static_prompt: str, text: str) -> str:
    enabled = GUARD_CONDITIONAL_SECTIONS and os.getenv("PROMPT_CACHE_ENABLED", "false").strip().lower() not in ("1", "true", "yes", "on")
    for tag, (rx, placeholder) in _GUARD_COND_RULES.items():
        open_t, close_t = f"<<{tag}>>", f"<</{tag}>>"
        i = static_prompt.find(open_t)
        j = static_prompt.find(close_t, i + 1) if i != -1 else -1
        if i == -1 or j == -1:
            static_prompt = static_prompt.replace(open_t, "").replace(close_t, "")
            continue
        if not enabled or rx.search(text or ""):
            static_prompt = static_prompt[:i] + static_prompt[i + len(open_t):j] + static_prompt[j + len(close_t):]
        else:
            static_prompt = static_prompt[:i] + placeholder + static_prompt[j + len(close_t):]
    return static_prompt


def _guard_static_template() -> str:
    return _GUARD_PROMPT_STATIC_TEMPLATE if GUARD_PROMPT_VARIANT == "full" else _GUARD_PROMPT_STATIC_TEMPLATE_COMPACT


def _build_guard_prompt(text: str, current_brand_id: str, current_labels: list,
                         current_truncated: bool, current_discontinued_labels: list,
                         current_discontinued_truncated: bool, discontinued_notes: list,
                         family_blocks: list, other_known_brands: list,
                         family_variants: dict, alias_block: str,
                         discontinued_line_notes: list | None = None,
                         caption: str = "", thread_history: str = "", brand_facts_block: str = "") -> tuple:
    """
    Return tuple (static_prompt, dynamic_prompt):

    - static_prompt: seluruh instruksi + SEMUA blok katalog (aktif,
      discontinued, alias, family brand, brand lain) untuk brand_id ini.
      HANYA berubah kalau data katalog brand ini berubah (refresh
      BQ/KMS) -- TIDAK berubah antar-komentar. Ini yang dimaksudkan
      untuk di-cache (lihat run_product_guard() -> get_cached_content_name()),
      supaya tidak dikirim ulang penuh di SETIAP komentar.
    - dynamic_prompt: HANYA komentar customer + context tambahan
      (caption/thread history) -- BENAR-BENAR beda tiap request, tidak
      di-cache.

    Caller LAMA yang cuma butuh 1 string utuh (mis. kalau caching
    dimatikan/gagal) tinggal gabung `static_prompt + dynamic_prompt`
    (urutan tidak masalah untuk Gemini selama semantiknya lengkap).
    """
    current_catalog_block = _format_catalog_block(current_labels, current_truncated)
    current_discontinued_block = _format_catalog_block(
        current_discontinued_labels, current_discontinued_truncated
    )
    discontinued_notes_block = _format_catalog_block(discontinued_notes, False)
    discontinued_line_notes_block = _format_catalog_block(discontinued_line_notes or [], False)
    context_block = _format_context_block(caption, thread_history)
    other_known_brands_block = _format_catalog_block(other_known_brands, False)
    family_variant_block = _format_family_variant_block(family_variants)

    if not family_blocks:
        family_catalog_block = "(tidak ada brand lain satu grup / tidak relevan)"
    else:
        parts = []
        for fam in family_blocks:
            parts.append(
                f'brand_id="{fam["brand_id"]}":\n' +
                _format_catalog_block(fam["labels"], fam["truncated"])
            )
        family_catalog_block = "\n\n".join(parts)

    static_prompt = _guard_static_template().format(
        current_brand_id=current_brand_id,
        current_catalog_block=current_catalog_block,
        current_discontinued_block=current_discontinued_block,
        discontinued_notes_block=discontinued_notes_block,
        discontinued_line_notes_block=discontinued_line_notes_block,
        family_variant_block=family_variant_block,
        family_catalog_block=family_catalog_block,
        other_known_brands_block=other_known_brands_block,
        alias_block=alias_block,
        brand_facts_block=brand_facts_block,
    )
    static_prompt = _guard_apply_conditional(static_prompt, text)
    dynamic_prompt = _GUARD_PROMPT_DYNAMIC_TEMPLATE.format(
        text=text,
        context_block=context_block,
    )
    return static_prompt, dynamic_prompt

# ===============================
# HELPER: bangun replacement_lines + replacement_candidates (BARU,
# menggabungkan 3 lapis sumber: hardcode -> ekstraksi batch KMS ->
# pencarian terfokus KMS)
# ===============================
def _customer_facing_replacement_names(replacement_candidates: list, text: str,
                                        term: str = "") -> tuple:
    """
    Ambil nama produk pengganti yang aman disebut LANGSUNG di
    customer_message_template (reply DETERMINISTIK/guarded, tanpa lewat LLM
    generator) -- beda dengan replacement_hint yang dikirim ke LLM generator
    (LLM masih bisa baca anotasi/caveat mentah dan menalar sendiri, tapi
    reply deterministik harus SUDAH final teksnya, jadi kondisinya harus
    di-resolve di sini):

      - anotasi "(rekomendasi default/utama)" / "(rekomendasi jika ...)" ->
        tetap tampil, anotasinya dibuang dari teks customer.
      - anotasi "(HANYA rekomendasikan ini kalau ...)" -> syarat KETAT,
        3 tingkat sinyal:
          1. Teks customer mengandung keyword alergi susu sapi/CMPA eksplisit
             -> produk ikut ditampilkan, TANPA disclaimer tambahan (customer
             sudah eksplisit menyebut kondisi medisnya sendiri).
          2. Customer menyebut nama variannya sendiri (mis. "soya") tapi
             TANPA menyebut kata alergi/CMPA -> produk TETAP ditampilkan
             (kemungkinan besar dia memang butuh varian itu), TAPI kasih
             flag supaya caller menambahkan disclaimer bahwa ini formula
             khusus kondisi alergi -- return kedua (soya_disclaimer_needed).
          3. Tidak ada sinyal sama sekali -> produk DIBUANG SELURUHNYA dari
             daftar.

    Return: (names: list[str], soya_disclaimer_needed: bool)
    """
    cmpa_keywords = [
        "alergi susu sapi", "alergi sapi", "cow's milk allergy",
        "cows milk allergy", "cmpa", "alergi susu", "alergi supi", "alergi susap",
    ]
    soya_mention_keywords = ["soya", "soy"]
    text_lower = (text or "").lower()
    term_lower = (term or "").lower()
    has_cmpa_signal = any(kw in text_lower for kw in cmpa_keywords)
    has_soya_mention = (
        any(kw in text_lower for kw in soya_mention_keywords)
        or any(kw in term_lower for kw in soya_mention_keywords)
    )

    names = []
    seen_lower = set()
    soya_disclaimer_needed = False
    for cand in replacement_candidates or []:
        raw = (cand.get("product_name") or "").strip()
        if not raw:
            continue
        m = re.search(r"\(([^)]*)\)\s*$", raw)
        annotation = m.group(1).strip() if m else ""
        base_name = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
        if not base_name:
            continue
        if annotation.upper().startswith("HANYA REKOMENDASIKAN"):
            if has_cmpa_signal:
                pass
            elif has_soya_mention:
                soya_disclaimer_needed = True
            else:
                continue
        if base_name.lower() not in seen_lower:
            seen_lower.add(base_name.lower())
            names.append(base_name)
    return names, soya_disclaimer_needed


def _build_replacement_info(
    brand_id: str,
    discontinued_term: str,
    replacement_notes: dict,
    kms_articles: list,
    kms_active_mentioned: list,
    api_key: str,
    token_acc=None,
    tracking_id: str | None = None,
    username: str | None = None,
) -> tuple:
    """
    Cari info replacement untuk SATU produk discontinued (`discontinued_term`
    -- ini istilah yang dikonfirmasi match, bisa dari nama katalog resmi
    ATAU dari salah satu key di replacement_notes), coba berurutan:
      1. replacement_notes (hardcode + hasil ekstraksi batch KMS yang
         sudah digabung sebelumnya di run_product_guard())
      2. Kalau (1) kosong untuk term ini -> _find_kms_based_replacement()
         (pencarian dinamis dari artikel KMS, TANPA hardcode nama produk).

    Return tuple (replacement_lines: list[str], replacement_candidates: list[dict])
    -- replacement_lines dipakai untuk teks instruksi ke LLM generator,
    replacement_candidates dipakai untuk data terstruktur yang bisa
    dipakai caller (mis. untuk re-query RAG per produk pengganti).
    """
    replacement_lines = []
    replacement_candidates = []

    # --- Coba cari entri yang cocok di replacement_notes untuk term ini ---
    # (pencocokan case-insensitive exact/substring sederhana -- term yang
    # masuk sini biasanya sudah "term" hasil LLM classifier / nama katalog,
    # bukan comment mentah, jadi variasinya lebih terbatas)
    term_lower = discontinued_term.lower()
    matched_hardcode_key = None
    for old_name in replacement_notes.keys():
        if old_name.lower() == term_lower or term_lower in old_name.lower() or old_name.lower() in term_lower:
            matched_hardcode_key = old_name
            break

    if matched_hardcode_key:
        clean_names = [n for n in (replacement_notes[matched_hardcode_key] or []) if n and n.strip()]
        if clean_names:
            replacement_lines.append(
                f'- Pengganti untuk "{matched_hardcode_key}": {", ".join(clean_names)}'
            )
            for n in clean_names:
                replacement_candidates.append({
                    "product_name": n,
                    "relevance_reason": "",
                    "caveat": "",
                    "source": "hardcode_or_kms_batch",
                })

    # --- Fallback: pencarian terfokus via KMS kalau masih kosong ---
    if not replacement_candidates:
        kms_found = _find_kms_based_replacement(
            brand_id, discontinued_term, kms_articles, kms_active_mentioned, api_key,
            token_acc=token_acc, tracking_id=tracking_id, username=username,
        )
        for r in kms_found:
            line = f'- Pengganti untuk "{discontinued_term}": {r["product_name"]}'
            if r["relevance_reason"]:
                line += f' ({r["relevance_reason"]})'
            if r["caveat"]:
                line += f' [PERHATIAN: {r["caveat"]}]'
            replacement_lines.append(line)
            replacement_candidates.append({
                "product_name": r["product_name"],
                "relevance_reason": r["relevance_reason"],
                "caveat": r["caveat"],
                "source": "kms_focused_search",
            })

    return replacement_lines, replacement_candidates


# ===============================
# GERBANG UTAMA
# ===============================
# ===============================
# PREFILTER (BARU): deteksi komentar TANPA sinyal produk sama sekali,
# SEBELUM run_product_guard() bikin prompt/panggil LLM apa pun.
# ===============================
#
# DASAR: field product_related (hasil LLM guard sendiri, lihat poin 5 di
# _GUARD_PROMPT_STATIC_TEMPLATE) definisinya SEMPIT & eksplisit -- false
# HANYA utk sapaan singkat ("min","ok","mantap"), emoji/reaksi,
# partisipasi giveaway/CTA tanpa sebut produk, atau obrolan di luar
# topik. Kelas komentar ini TIDAK butuh LLM buat dideteksi -- beda dari
# soal "apakah nama produk X cocok ke katalog" (itu tetap wajib lewat
# LLM krn rawan typo/singkatan/nempel-tanpa-spasi). Yang dicek di sini
# cuma "komentar ini punya kata substantif apa pun atau tidak".
#
# BIAS SENGAJA KONSERVATIF (sama seperti instruksi ke LLM di poin 5):
# ragu -> JANGAN skip, biarkan lewat run_product_guard() normal. Salah
# skip (padahal ada sinyal produk tersembunyi) jauh lebih mahal
# (berpotensi lolosin discontinued/unknown product tanpa proteksi)
# daripada gagal skip (cuma buang kesempatan hemat, guard tetap jalan
# benar seperti sebelum ada prefilter ini).

_GENERIC_NO_PRODUCT_TOKENS = {
    "min", "kak", "ka", "kk", "sis", "gan", "bang", "bro", "sist",
    "ok", "oke", "okay", "sip", "siap", "mantap", "mantul", "keren",
    "wow", "top", "topp", "good", "nice", "gg", "wkwk", "wkwkwk",
    "haha", "hehe", "hehehe", "makasih", "thanks", "thx", "terimakasih",
    "yah", "yaa", "ya", "iya", "noted", "oks", "wah", "asik", "asyik",
    "seru", "gas", "gaskeun", "ikutan", "ikut", "semangat", "amin",
    "aamiin", "cantik", "ganteng", "lucu", "cakep",
}

# Komentar yang SELURUHNYA emoji/simbol (gak ada huruf/angka sama
# sekali) -- gak mungkin nyebut nama produk.
_HAS_ALNUM_RE = re.compile(r"[a-zA-Z0-9]")
_MENTION_RE = re.compile(r"@\w+")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def _is_obviously_non_product_comment(text: str) -> bool:
    """
    True HANYA kalau komentar SANGAT jelas gak nyinggung produk apa pun.
    Dipakai run_product_guard() buat skip SEBELUM bikin prompt/panggil
    LLM. Konservatif: ragu -> return False (tetap lewat guard normal).
    """
    if not text:
        return True

    stripped = text.strip()
    if not _HAS_ALNUM_RE.search(stripped):
        # cuma emoji/simbol, gak ada huruf/angka sama sekali
        return True

    # buang @mention, buang tanda baca, lowercase
    no_mention = _MENTION_RE.sub(" ", stripped)
    no_punct = _PUNCT_RE.sub(" ", no_mention).lower()
    tokens = [t for t in no_punct.split() if t]

    if not tokens:
        # abis @mention/emoji dibuang, gak nyisa apa2 -> aman
        return True

    if len(tokens) > 4:
        # komentar "panjang" -- terlalu beresiko ada produk kesisip,
        # jangan coba-coba skip.
        return False

    if any(ch.isdigit() for ch in no_punct):
        # ada angka -> bisa jadi ukuran/kode produk ("180ml","250gr")
        # -- jangan skip.
        return False

    return all(t in _GENERIC_NO_PRODUCT_TOKENS for t in tokens)


_GUARD_STOPWORDS = _GENERIC_NO_PRODUCT_TOKENS | {
    "yang", "dan", "di", "ke", "dari", "untuk", "buat", "aku", "saya", "kamu", "anda", "ini", "itu",
    "dong", "deh", "sih", "kok", "kan", "aja", "saja", "banget", "bgt", "udah", "sudah", "belum", "gak",
    "ga", "nggak", "tidak", "tdk", "apa", "apakah", "gimana", "bagaimana", "kapan", "dimana", "mana",
    "berapa", "bisa", "boleh", "mau", "lagi", "juga", "sama", "atau", "dengan", "pada", "ada", "jadi",
    "yg", "dg", "utk", "krn", "karena", "nih", "tuh", "yuk", "ayo", "kalo", "kalau", "klo", "mah", "lah",
    "pun", "nya", "pake", "pakai", "minum", "makan", "beli", "cari", "dapat", "dapet", "hari", "kemarin",
    "tadi", "nanti", "sekarang", "banyak", "sedikit", "sangat", "sekali", "semua", "setiap", "masih",
    "kenapa", "mengapa", "siapa", "gimana", "begini", "begitu", "seperti", "kayak", "kaya", "emang",
    "memang", "terus", "lalu", "habis", "abis", "tapi", "tetapi", "namun", "soalnya", "biar", "supaya",
}

# Kata yang menandai rujukan ke produk/varian walau namanya tidak ada di katalog
# (rasa, ukuran, kemasan, kategori). Sengaja sempit: hanya penanda varian/kemasan.
_GUARD_PRODUCTISH = {
    "rasa", "varian", "variant", "flavor", "flavour", "kemasan", "ukuran", "sachet", "stick", "kaleng",
    "dus", "box", "pack", "bubuk", "powder", "uht", "botol", "tahap", "step", "stage", "edisi", "versi",
    "coklat", "cokelat", "choco", "chocolate", "vanila", "vanilla", "stroberi", "strawberry", "mocha",
    "moka", "mocca", "kopi", "pisang", "madu", "jeruk", "melon", "susu", "sufor", "formula", "produk",
    "product", "merk", "merek", "brand",
}
_GUARD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_GUARD_NUMERIC_TOKEN_RE = re.compile(r"^\d+(x\d+)?(g|gr|gram|ml|l|lt|liter|kg|pcs|pack|sachet|x)?$")
_GUARD_REPEAT3_RE = re.compile(r"(.)\1{2,}")   # "prenageeen" -> "brand_3"
_GUARD_REPEAT2_RE = re.compile(r"(.)\1+")      # "moccha"     -> "mocha"


def _guard_tokens(text: str) -> list:
    t = _MENTION_RE.sub(" ", (text or "")).lower()
    return _GUARD_TOKEN_RE.findall(t)


def _within_edit1(a: str, b: str) -> bool:
    """Jarak edit <= 1 (ganti 1 huruf, sisip/hapus 1 huruf, atau tukar 2 huruf bersebelahan)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        return (
            len(diffs) == 2 and diffs[1] == diffs[0] + 1
            and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]
        )
    if la > lb:
        a, b = b, a
    i = j = 0
    skipped = False
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def _guard_spelling_variants(tok: str) -> list:
    """Varian ejaan satu token (asli, huruf berulang 3+ jadi 1, huruf ganda jadi 1)."""
    out = [tok]
    for v in (_GUARD_REPEAT3_RE.sub(r"\1", tok), _GUARD_REPEAT2_RE.sub(r"\1", tok)):
        if v and v not in out:
            out.append(v)
    return out


def _guard_candidate_detail(text: str, vocab_sources: list, alias_text: str = ""):
    """
    Return (ada_kandidat: bool, alasan: str). Murni kode, tanpa LLM, konservatif
    (ragu -> True). Kandidat = komentar berpotensi menyebut produk/varian/brand:

      1. token berisi angka (ukuran/kode)
      2. penanda rasa/ukuran/kemasan (_GUARD_PRODUCTISH)
      3. cocok dengan kosakata katalog (aktif, discontinued, catatan, brand lain,
         family, alias): persis, atau mirip >= GUARD_SKIP_FUZZY_CUTOFF
      Tahan salah ketik umum, tanpa daftar kata tambahan (semua dari katalog):
      4. huruf berulang ("prenageeen", "moccha")
      5. kata terpisah/tersambung ("pre nagen" <-> "brand_3", "almondsoya")
      6. token pendek 4 huruf: toleransi 1 edit (huruf pertama sama)
      7. potongan awalan >= 5 huruf ("prenag", "lactamo")
    """
    import difflib

    vocab = set()

    def _add_tokens(toks, joined):
        for tok in toks:
            if len(tok) >= 3 and tok not in _GUARD_STOPWORDS:
                vocab.add(tok)
        if joined:
            for a, b in zip(toks, toks[1:]):
                if a in _GUARD_STOPWORDS or b in _GUARD_STOPWORDS:
                    continue
                j = a + b
                if len(j) >= 5:
                    vocab.add(j)

    for src in vocab_sources:
        for item in (src or []):
            _add_tokens(_guard_tokens(str(item)), joined=True)
    _add_tokens(_guard_tokens(alias_text), joined=False)

    vocab_list = sorted(vocab)
    vocab_short = [w for w in vocab_list if 4 <= len(w) <= 6]

    def _match(s, allow_loose=True):
        if s in _GUARD_PRODUCTISH or s in vocab:
            return "exact"
        n = len(s)
        if n >= 5:
            if difflib.get_close_matches(s, vocab_list, n=1, cutoff=GUARD_SKIP_FUZZY_CUTOFF):
                return "fuzzy"
            if allow_loose and any(w.startswith(s) and len(w) >= n + 2 for w in vocab_list):
                return "prefix"
        if allow_loose and 4 <= n <= 5:
            for w in vocab_short:
                if w[0] == s[0] and abs(len(w) - n) <= 1 and _within_edit1(s, w):
                    return "edit1"
        return ""

    toks = _guard_tokens(text)
    for tok in toks:
        if tok in _GUARD_STOPWORDS:
            continue
        if any(ch.isdigit() for ch in tok) and _GUARD_NUMERIC_TOKEN_RE.match(tok):
            # Angka murni / angka+satuan ("120", "180ml", "4x43") = ukuran/kode produk.
            # Huruf+angka seperti "bos88"/"juragan99" bukan kandidat, kecuali memang ada di
            # kosakata katalog (mis. kode revisi), yang tetap dicek di bawah.
            return True, f"digit:{tok}"
        for v in _guard_spelling_variants(tok):
            kind = _match(v)
            if kind:
                return True, f"{kind}:{tok}"

    # kata terpisah/tersambung: gabung 2-3 token bersebelahan (minimal 1 bukan stopword)
    for size in (2, 3):
        for i in range(len(toks) - size + 1):
            grp = toks[i:i + size]
            if all(g in _GUARD_STOPWORDS for g in grp):
                continue
            joined = "".join(grp)
            if len(joined) < 5:
                continue
            for v in _guard_spelling_variants(joined):
                kind = _match(v, allow_loose=False)
                if kind:
                    return True, f"join-{kind}:{' '.join(grp)}"
    return False, ""


def _guard_label_tokens(label: str) -> set:
    return {t for t in _guard_tokens(str(label)) if len(t) >= 3 and t not in _GUARD_STOPWORDS}


def _guard_token_match(v: str, lt: str) -> bool:
    """Token query v vs token label lt: persis, awalan >=5 huruf, mirip >= cutoff, atau 1 edit (4-5 huruf)."""
    if v == lt:
        return True
    nv, nl = len(v), len(lt)
    if v[0] != lt[0]:
        return False
    if nv >= 5 and nl >= 5:
        if lt.startswith(v) or v.startswith(lt):
            return True
        if abs(nv - nl) <= 3:
            import difflib
            return difflib.SequenceMatcher(None, v, lt).ratio() >= GUARD_SKIP_FUZZY_CUTOFF
        return False
    if 4 <= nv <= 5 and 4 <= nl <= 6 and abs(nv - nl) <= 1:
        return _within_edit1(v, lt)
    return False


def _guard_query_variants(query_text: str) -> set:
    out = set()
    for tok in _guard_tokens(query_text):
        if len(tok) < 3 or tok in _GUARD_STOPWORDS:
            continue
        out.update(_guard_spelling_variants(tok))
    return out


def _guard_label_scores(labels: list, qvars: set) -> list:
    """Skor per label = jumlah token DISKRIMINATIF label yang cocok dengan query.
    Token yang muncul di banyak label (nama brand/lini umum) tidak dihitung."""
    n = len(labels)
    toks = [_guard_label_tokens(l) for l in labels]
    df = {}
    for ts in toks:
        for t in ts:
            df[t] = df.get(t, 0) + 1
    limit = max(2, GUARD_SHORTLIST_DF_CUT * n)
    scores = []
    for ts in toks:
        sc = 0
        for lt in ts:
            if df.get(lt, 0) > limit:
                continue
            if any(_guard_token_match(v, lt) for v in qvars):
                sc += 1
        scores.append(sc)
    return scores


def _guard_shortlist_labels(labels: list, qvars: set, active_hit: bool):
    """Return (labels_terpilih, mode) dengan mode: 'all' | 'hits' | 'empty'."""
    labels = list(labels or [])
    if len(labels) < GUARD_SHORTLIST_MIN_LABELS or not qvars:
        return labels, "all"
    scores = _guard_label_scores(labels, qvars)
    order = sorted(range(len(labels)), key=lambda i: (-scores[i], i))
    hit_idx = [i for i in order if scores[i] > 0][:GUARD_SHORTLIST_MAX_KEEP]
    if hit_idx:
        keep = sorted(hit_idx)   # pertahankan urutan asli
        return [labels[i] for i in keep], "hits"
    if active_hit:
        return [], "empty"
    return labels, "all"


def _guard_shortlist_blocks(text, caption, thread_history, active_labels,
                            disc_labels, disc_notes, other_brands, family_blocks):
    """Pangkas blok referensi guard sesuai komentar. Return (disc, notes, others, family, stat)."""
    query = " ".join([str(text or ""), _truncate_context(caption or ""), _truncate_context(thread_history or "")])
    qvars = _guard_query_variants(query)
    stat: dict[str, object] = {"qvars": len(qvars)}
    if not qvars:
        return disc_labels, disc_notes, other_brands, family_blocks, stat
    active_hit = False
    if len(active_labels or []) >= 4:
        sc = _guard_label_scores(list(active_labels), qvars)
        active_hit = any(x > 0 for x in sc)
    stat["active_hit"] = active_hit

    disc2, m1 = _guard_shortlist_labels(disc_labels, qvars, active_hit)
    notes2, m2 = _guard_shortlist_labels(disc_notes, qvars, active_hit)
    oth2, m3 = _guard_shortlist_labels(other_brands, qvars, active_hit)
    fam2, fam_modes = [], []
    for fam in (family_blocks or []):
        lab2, mf = _guard_shortlist_labels(fam.get("labels", []), qvars, active_hit)
        fam_modes.append(mf)
        if lab2:
            f2 = dict(fam)
            f2["labels"] = lab2
            if mf == "hits":
                f2["truncated"] = False
            fam2.append(f2)
    stat.update({
        "disc": f"{len(disc_labels or [])}->{len(disc2)}({m1})",
        "notes": f"{len(disc_notes or [])}->{len(notes2)}({m2})",
        "other": f"{len(other_brands or [])}->{len(oth2)}({m3})",
        "family": fam_modes,
    })
    return disc2, notes2, oth2, fam2, stat


def _guard_has_product_candidate(text: str, vocab_sources: list, alias_text: str = "") -> bool:
    """Versi bool dari _guard_candidate_detail (kompatibel dengan pemanggil lama)."""
    return _guard_candidate_detail(text, vocab_sources, alias_text)[0]


def run_product_guard(text: str, brand_id: str, api_key: str,
                       caption: str = "", thread_history: str = "",
                       username: str | None = None, tracking_id: str | None = None,
                       token_acc=None, prepare_only: bool = False,
                       parsed_override: dict | None = None,
                       classifier_needs_guard=None, force_llm: bool = False) -> dict:
    """
    prepare_only=True : jalankan semua gerbang kode + bangun prompt, TANPA call LLM.
        Return {"_guard_prepared": True, "static_prompt", "dynamic_prompt"} kalau LLM
        memang dibutuhkan; kalau tidak (prefilter/skip/katalog kosong) return hasil
        guard biasa tanpa key "_guard_prepared".
    classifier_needs_guard : nilai needs_product_guard dari classifier (hanya untuk
        LOG perbandingan [GUARD_UNION] di mode shadow; tidak mengubah hasil).
    force_llm : abaikan GUARD_SKIP_MODE=on (dipakai fail-open di processor).
    parsed_override : JSON guard yang SUDAH dihasilkan call gabungan classify+guard
        (engine_wrapper.detect_complaint). Kalau diisi, call LLM guard dilewati dan
        seluruh pasca-proses (KMS, pengganti, template) jalan seperti biasa.

    Gerbang gabungan (LLM-based). Menggabungkan 3 sumber data dengan aturan
    precedence:

      - BQ bolaktif=0 tetap sumber discontinued, kecuali row lama yang
        dibuktikan superseded oleh artikel PK lebih baru: tanggal Last update
        harus melewati Datetime BQ, isi artikel harus mencocokkan SKU secara
        eksplisit, dan nama itu harus muncul pada sinyal aktif KMS.
      - Sinyal AKTIF berasal dari EXTRA_ACTIVE_PRODUCTS dan KMS active_mentioned
        (ekstraksi isi PK/FAQ), bukan dari baris BQ bolaktif=1.
      - Sumber PENGGANTI dicoba berlapis (lihat _build_replacement_info):
        REPLACEMENT_NOTES hardcode -> suggested_replacements dari
        ekstraksi batch KMS -> pencarian terfokus dinamis dari artikel
        KMS (_find_kms_based_replacement, TANPA hardcode nama produk apa
        pun).

    discontinued_guard["instruction"] dan ["customer_message_template"]
    sekarang mengikuti pola: (1) konfirmasi discontinued, (2) jelaskan
    kalau yang beredar di pasaran kemungkinan sisa stok, (3) WAJIB
    tawarkan produk pengganti yang relevan (bukan produk acak), (4) jawab
    pertanyaan ASLI user tapi soal produk pengganti tsb -- bukan pakai
    data RAG produk yang sudah discontinued.
    discontinued_guard["replacement_candidates"] berisi data
    terstruktur produk pengganti -- kalau layer di luar file ini (yang
    generate jawaban akhir) punya kemampuan re-query RAG, field ini bisa
    dipakai untuk itu supaya jawaban soal produk pengganti tetap akurat
    (bukan hasil karangan LLM generator).

    return dict SEKARANG JUGA punya key top-level
    "active_catalog" -- list nama produk AKTIF brand ini (current_labels,
    sudah termasuk EXTRA_ACTIVE_PRODUCTS + KMS active_mentioned, sudah
    di-dedup terhadap sinyal discontinued). Field ini murni tambahan data
    untuk caller fallback_service.py. Selalu list, bisa kosong kalau
    brand tidak applicable atau katalog memang kosong.
    """
    empty_product_guard = {
        "has_unknown_product": False,
        "unknown_terms": [],
        "instruction": "",
        "customer_message_template": None,
        "suggested_alternatives": [],
    }
    empty_discontinued_guard = {
        "has_discontinued_product": False,
        "discontinued_terms": [],
        "instruction": "",
        "customer_message_template": None,
        "replacement_candidates": [],
    }
    empty_family_guard = {
        "has_family_mention": False,
        "matches": [],
        "instruction": "",
    }
    empty_other_brand_guard = {
        "has_other_brand_mention": False,
        "brand_name": None,
        "term": None,
        "instruction": "",
        "customer_message_template": None,
    }
    empty_result = {
        "instruction": "",
        "has_guard": False,
        "has_relevant_guard": False,
        "product_guard": empty_product_guard,
        "discontinued_guard": empty_discontinued_guard,
        "family_guard": empty_family_guard,
        "other_brand_guard": empty_other_brand_guard,
        "active_catalog": [],
        "product_related": False,
        "intent_note": "",
        "catalog_cold_start": False,
        # paket status produk untuk gerbang status di rag_service.
        # None = gerbang MATI (perilaku lama persis). Default-nya None di sini
        # karena semua jalur yang memakai empty_result memang jalur skip:
        # guard dinonaktifkan, komentar kosong, prefilter non-produk, atau
        # katalog brand kosong -- tidak ada sinyal produk untuk dinilai.
        "product_status": None,
    }

    if not PRODUCT_CATALOG_GUARD_ENABLED:
        return empty_result

    if not text or not text.strip():
        return empty_result

    # --- PREFILTER (BARU): skip TANPA panggilan LLM utk komentar yang
    # jelas-jelas gak nyinggung produk sama sekali (lihat penjelasan
    # lengkap di docstring _is_obviously_non_product_comment di atas).
    # Ini terjadi SEBELUM build katalog/cache/prompt apa pun -- hemat
    # penuh 1 call Gemini (bukan cuma token cached), bukan cuma
    # ngecilin ukuran prompt seperti optimasi2 lain di file ini.
    if PRODUCT_CATALOG_PREFILTER_ENABLED and _is_obviously_non_product_comment(text):
        logger.info(
            f"[ProductCatalog][PREFILTER_SKIP] brand={brand_id} | "
            f"tracking_id={tracking_id} | text={text[:80]!r} | "
            f"skip run_product_guard tanpa panggilan LLM"
        )
        result = dict(empty_result)
        result["product_related"] = False
        return result

    # --- Siapkan katalog brand ini (aktif & discontinued, sudah di-resolve) ---
    current_applicable = is_product_catalog_applicable(brand_id)
    kms_articles = get_kms_articles_cached(brand_id) if current_applicable else []
    kms_signals = get_kms_product_signals(brand_id, api_key) if current_applicable else {
        "discontinued": [], "active_mentioned": [], "is_cold_start": False
    }
    kms_discontinued_info = kms_signals["discontinued"]
    kms_discontinued_names = [item["discontinued_product"] for item in kms_discontinued_info]
    kms_active_mentioned = kms_signals["active_mentioned"]
    catalog_cold_start = current_applicable and bool(kms_signals.get("is_cold_start"))

    current_labels, current_truncated = [], False
    current_discontinued_labels, current_discontinued_truncated = [], False
    current_all_rows = []
    sku_identity_labels = []
    if current_applicable:
        current_all_rows = get_products_catalog(brand_id)
        pk_articles = [a for a in kms_articles if str(a.get("source") or "").lower() == "pk"]
        original_discontinued_count = sum(1 for r in current_all_rows if r.get("bolaktif") == "0")
        current_all_rows = [
            r for r in current_all_rows
            if r.get("bolaktif") != "0"
            or not _pk_evidence_supersedes_bq_row(r, pk_articles, kms_active_mentioned)
        ]
        suppressed_count = original_discontinued_count - sum(
            1 for r in current_all_rows if r.get("bolaktif") == "0"
        )
        if suppressed_count:
            logger.info(
                f"[ProductCatalog] BQ discontinued rows superseded by newer explicit PK evidence="
                f"{suppressed_count} | brand={brand_id}"
            )
        active_rows = [r for r in current_all_rows if r.get("bolaktif") == "1"]
        discontinued_rows = [r for r in current_all_rows if r.get("bolaktif") == "0"]
        current_labels, current_truncated = _catalog_labels(active_rows)
        current_discontinued_labels, current_discontinued_truncated = _catalog_labels(discontinued_rows)
        # KATALOG IDENTITAS: nama SKU dari SEMUA baris ('0' dan '1'). Ini
        # menjawab "SKU ini ADA", BUKAN "SKU ini aktif" -- bolaktif='1' tetap
        # tidak pernah jadi bukti aktif, dan daftar ini TIDAK ikut dikirim ke
        # prompt mana pun (nol tambahan token). Dipakai murni di kode supaya
        # resolusi status bisa memilih kecocokan PALING SPESIFIK; tanpa ini,
        # label mati yang luas menelan SKU lain begitu katalog aktif kosong.
        sku_identity_labels, _ = _catalog_labels(current_all_rows)

    # --- Info lini produk (variant grouping) untuk instruksi anti-generalisasi ---
    family_variants = _group_variants_by_family(current_all_rows) if current_applicable else {}

    # --- Discontinued notes hardcode ---
    hardcode_discontinued_notes = _get_discontinued_notes(brand_id) if current_applicable else []

    # --- Discontinued LINE notes hardcode (generalisasi PENUH satu lini,
    #     kebalikan dari hardcode_discontinued_notes di atas) ---
    hardcode_line_notes = _get_discontinued_line_notes(brand_id) if current_applicable else []

    # Buang varian apa pun yang match salah satu line note dari sinyal AKTIF
    # (current_labels hasil BQ) -- data BQ per-SKU/flavor kemungkinan belum
    # ter-update, JANGAN biarkan itu bikin classifier ragu soal lini yang
    # sudah dikonfirmasi discontinued penuh. Pindahkan ke discontinued.
    if hardcode_line_notes and current_labels:
        line_matched_active = [
            l for l in current_labels if _matches_discontinued_line(l, hardcode_line_notes)
        ]
        if line_matched_active:
            current_labels = [l for l in current_labels if l not in line_matched_active]
            current_discontinued_labels = sorted(
                set(current_discontinued_labels) | set(line_matched_active)
            )

    # Buang juga entri lini yang sama dari family_variants -- section "INFO
    # LINI PRODUK" di prompt tidak boleh bilang varian-varian lini ini
    # "masih aktif", karena sudah di-cover section line-notes yang lebih
    # tinggi prioritasnya.
    if hardcode_line_notes and family_variants:
        family_variants = {
            level4: info for level4, info in family_variants.items()
            if not _matches_discontinued_line(level4, hardcode_line_notes)
        }

    # --- Replacement notes hardcode (prioritas tertinggi) ---
    replacement_notes = _get_replacement_notes(brand_id) if current_applicable else {}

    # --- KMS: artikel mentah (di-cache, dipakai ulang utk pencarian
    #     replacement terfokus) + ekstraksi sinyal (discontinued & active) ---

    # Lengkapi replacement_notes dengan hasil KMS TANPA menimpa entri hardcode
    # yang sudah ada untuk nama produk yang sama.
    for item in kms_discontinued_info:
        name = item["discontinued_product"]
        if name not in replacement_notes and item["suggested_replacements"]:
            replacement_notes[name] = item["suggested_replacements"]

    # --- Gabungkan SEMUA sinyal discontinued (BQ + hardcode + KMS), dedup ---
    # Dipakai baik sebagai daftar yang di-feed ke LLM classifier (discontinued
    # notes) MAUPUN sebagai blanket "always avoid" instruction.
    merged_discontinued_notes = list(dict.fromkeys(
        hardcode_discontinued_notes + kms_discontinued_names
    ))

    # --- Gabungkan SEMUA sinyal aktif tambahan (hardcode EXTRA_ACTIVE +
    # KMS active_mentioned) ke katalog aktif brand ini. Dedup case-
    # insensitive terhadap merged_discontinued_notes: discontinued SELALU
    # menang, jadi buang dulu overlap-nya dari sisi aktif sebelum digabung.
    if current_applicable:
        extra_active = _get_extra_active_products(brand_id)
        discontinued_keys_lower = {d.lower() for d in merged_discontinued_notes}

        # Buang dulu sinyal aktif KMS yang sebenarnya sudah discontinued
        # (hardcode notes / line notes) SEBELUM dipakai di mana pun
        kms_active_mentioned = [
            name for name in kms_active_mentioned
            if name
            and name.lower() not in discontinued_keys_lower
            and not _matches_discontinued_line(name, hardcode_line_notes)
        ]

        extra_active_signals = [
            name for name in (list(extra_active) + list(kms_active_mentioned))
            if name
            and name.lower() not in discontinued_keys_lower
            and not _matches_discontinued_line(name, hardcode_line_notes)
        ]
        if extra_active_signals:
            current_labels = sorted(set(current_labels) | set(extra_active_signals))

    always_avoid_labels = list(dict.fromkeys(
        (current_discontinued_labels if current_applicable else [])
        + merged_discontinued_notes
    ))

    always_avoid_instruction = ""
    _aa_empty_note = (
                "\n\nKATALOG AKTIF BRAND INI KOSONG (data belum tersinkron): tanpa "
                "pembanding varian aktif, JANGAN klaim blanket 'sudah tidak diproduksi' "
                "untuk pertanyaan yang hanya sebut ukuran/kategori umum. Sampaikan "
                "ketersediaan bisa beda per varian, minta varian spesifik, atau arahkan "
                "DM/CS resmi."
                if not current_labels else ""
            )
    _aa_line_note = (
                (
                    "\n\nPENGECUALIAN: SEMUA varian rasa/turunan lini berikut WAJIB "
                    "dianggap discontinued juga, walau tak tertulis persis di daftar atau "
                    "masih terlihat aktif di katalog/RAG:\n"
                    + "\n".join(f"- {l}" for l in hardcode_line_notes)
                )
                if hardcode_line_notes else ""
            )
    always_avoid_compact = ""
    if always_avoid_labels:
        listed = _compact_sku_labels(always_avoid_labels)

        always_avoid_instruction = (
            "\n\nATURAN WAJIB (berlaku selalu): SKU berikut SUDAH DISCONTINUED "
            "(sumber BQ/KMS/catatan manual). JANGAN rekomendasikan/sebut tersedia, "
            "meski RAG menyebutnya. Rekomendasi HANYA dari produk di luar daftar "
            "(format: sub-brand: nama inti [ukuran]):\n"
            f"{listed}\n\n"
            "SYARAT sebelum menyebut discontinued: nama/varian yang disebut customer "
            "(atau jelas dari thread/caption) HARUS match jelas ke satu entri. Tidak "
            "yakin (\"produk ini\"/\"yang itu\", hanya brand/kategori/ukuran, atau >1 "
            "kemungkinan) -> DILARANG menyebut/menyiratkan discontinued/sisa stok; "
            "jawab dari produk di caption/katalog aktif, minta varian spesifik, atau "
            "arahkan DM.\n"
            "Kalau customer JELAS merujuk satu produk di daftar (apa pun "
            "pertanyaannya: harga/stok/promo/cara beli/susah dicari): jangan diam-diam "
            "alihkan. WAJIB: 1) konfirmasi sudah discontinued (bukan masalah "
            "distribusi sementara) SEBELUM/SEBAGAI GANTI jawaban; 2) kalau masih "
            "ditemukan, kemungkinan sisa stok lama; 3) tawarkan pengganti relevan dari "
            "katalog aktif bila ada; 4) jawab pertanyaan asli untuk produk pengganti. "
            "Berlaku SELALU, termasuk bila ini satu-satunya sinyal produk (mis. "
            "classifier detail gagal).\n"
            "Daftar = nama SKU spesifik, BUKAN kategori: jangan simpulkan seluruh lini "
            "(mis. 'UHT','Soya','Chocolate') atau semua rasa di satu ukuran ikut "
            "discontinued; cek match persis, kalau hanya kategori/rasa/ukuran umum "
            "jawab pakai varian yang aktif. Satuan HARUS persis sama (g vs ml vs L = "
            "produk beda)."
            + _aa_empty_note
            + _aa_line_note
        )

        always_avoid_compact = (
            "\n\nATURAN WAJIB: SKU berikut SUDAH DISCONTINUED (sumber BQ/KMS/catatan manual). "
            "JANGAN rekomendasikan/sebut tersedia, meski RAG menyebutnya. Daftar = nama SKU "
            "spesifik, BUKAN kategori/lini/ukuran umum; satuan harus persis sama. "
            "(format: sub-brand: nama inti [ukuran]):\n"
            f"{listed}"
            + _aa_empty_note
            + _aa_line_note
        )

    # --- Siapkan katalog brand-brand satu keluarga (parent/sibling) ---
    family_ids = _get_family_brand_ids(brand_id) - {brand_id}
    family_blocks = []
    for fam_id in sorted(family_ids):
        if not is_product_catalog_applicable(fam_id):
            continue
        try:
            fam_names = get_effective_active_product_names(fam_id, api_key)
        except Exception:
            logger.warning(
                f"[ProductCatalog] Gagal ambil katalog aktif efektif "
                f"family brand={fam_id}",
                exc_info=True,
            )
            continue

        fam_labels = sorted(
            {str(name).strip() for name in fam_names if str(name).strip()},
            key=str.casefold,
        )
        fam_truncated = len(fam_labels) > MAX_CATALOG_LABELS
        fam_labels = fam_labels[:MAX_CATALOG_LABELS]

        if fam_labels:
            family_blocks.append({
                "brand_id": fam_id,
                "labels": fam_labels,
                "truncated": fam_truncated,
            })

    try:
        other_known_brands = _get_other_known_brand_labels(brand_id)
    except Exception:
        logger.warning(f"[ProductCatalog] Gagal ambil other-known-brand labels untuk brand={brand_id}", exc_info=True)
        other_known_brands = []

    has_current_catalog = current_applicable and bool(current_labels)
    has_current_discontinued_catalog = (
        current_applicable and bool(current_discontinued_labels)
    ) or bool(merged_discontinued_notes)
    has_family_catalog = bool(family_blocks)
    has_other_known_brands = bool(other_known_brands)

    if (
        not has_current_catalog
        and not has_current_discontinued_catalog
        and not has_family_catalog
        and not has_other_known_brands
    ):
        result = dict(empty_result)
        result["catalog_cold_start"] = catalog_cold_start
        return result

    # --- GUARD SKIP (shadow/on): keputusan murni kode, lihat GUARD_SKIP_MODE ---
    _shadow_candidate = None
    _cand_reason = ""
    if GUARD_SKIP_MODE in ("shadow", "on"):
        try:
            _vocab_src = [
                current_labels, current_discontinued_labels, merged_discontinued_notes,
                hardcode_line_notes, other_known_brands,
            ]
            for _fam in family_blocks:
                _vocab_src.append(_fam.get("labels", []))
            _shadow_candidate, _cand_reason = _guard_candidate_detail(
                text, _vocab_src, _format_alias_block(brand_id)
            )
        except Exception:
            logger.warning("[ProductCatalog][GUARD_SKIP] gagal hitung kandidat, guard LLM tetap jalan", exc_info=True)
            _shadow_candidate = None
        if GUARD_SKIP_MODE == "on" and _shadow_candidate is False and not force_llm:
            logger.info(
                f"[ProductCatalog][GUARD_SKIP] brand={brand_id} | tracking_id={tracking_id} | "
                f"tanpa kandidat produk -> skip LLM guard | text={text[:80]!r}"
            )
            result = dict(empty_result)
            result["guard_skipped"] = True   # dibaca processor (log/fail-open), bukan oleh handler
            result["product_related"] = False
            result["active_catalog"] = current_labels if current_applicable else []
            result["catalog_cold_start"] = catalog_cold_start
            return result

    _g_disc = current_discontinued_labels if current_applicable else []
    _g_disc_trunc = current_discontinued_truncated
    _g_notes = merged_discontinued_notes
    _g_others = other_known_brands
    _g_family = family_blocks
    if GUARD_SHORTLIST:
        try:
            _g_disc, _g_notes, _g_others, _g_family, _sl = _guard_shortlist_blocks(
                text, caption, thread_history,
                current_labels if has_current_catalog else [],
                _g_disc, _g_notes, _g_others, family_blocks,
            )
            if str(_sl.get("disc", "")).endswith("(hits)"):
                _g_disc_trunc = False
            logger.info(
                f"[ProductCatalog][GUARD_SHORTLIST] brand={brand_id} | tracking_id={tracking_id} | {_sl}"
            )
        except Exception:
            logger.warning("[ProductCatalog][GUARD_SHORTLIST] gagal, pakai daftar penuh", exc_info=True)
            _g_disc = current_discontinued_labels if current_applicable else []
            _g_disc_trunc = current_discontinued_truncated
            _g_notes = merged_discontinued_notes
            _g_others = other_known_brands
            _g_family = family_blocks

    static_prompt, dynamic_prompt = _build_guard_prompt(
        text=text,
        current_brand_id=brand_id,
        current_labels=current_labels if has_current_catalog else [],
        current_truncated=current_truncated,
        current_discontinued_labels=_g_disc,
        current_discontinued_truncated=_g_disc_trunc,
        discontinued_notes=_g_notes,
        discontinued_line_notes=hardcode_line_notes,
        family_blocks=_g_family,
        other_known_brands=_g_others,
        family_variants=family_variants,
        alias_block=_format_alias_block(brand_id),
        caption=caption,
        thread_history=thread_history,
        brand_facts_block=_get_brand_facts_block(brand_id),
    )

    if prepare_only:
        return {
            "_guard_prepared": True,
            "static_prompt": static_prompt,
            "dynamic_prompt": dynamic_prompt,
        }

    # ── OPTIMASI TOKEN: static_prompt (instruksi + SEMUA blok katalog
    # brand ini -- aktif, discontinued, alias, family, brand lain) di-cache
    # per brand_id via Gemini CachedContent, karena isinya SAMA PERSIS di
    # SETIAP komentar untuk brand yang sama, HANYA berubah kalau data
    # katalog brand ini di-refresh (hash-nya otomatis beda -> cache lama
    # dianggap stale). Ini jalan yang
    # dipanggil UNTUK SETIAP komentar (termasuk komentar generik "makasih
    # min" dsb) jadi dampaknya besar -- dulu ini yang bikin ~70 baris SKU
    # discontinued (mis. brand_5) ke-paste ulang penuh tiap komentar.
    if isinstance(parsed_override, dict):
        # JSON guard dari call gabungan classify+guard: tidak ada call LLM guard lagi.
        parsed = parsed_override
    else:
        guard_cache_name = get_cached_content_name(
            brand_id=f"guard::{brand_id}", api_key=api_key, model_name=GEMINI_MODEL_NAME,
            static_text=static_prompt,
        )

        if guard_cache_name:
            prompt = dynamic_prompt
        else:
            prompt = static_prompt + dynamic_prompt

        parsed = _call_llm_json(
            prompt, api_key,
            cached_content=guard_cache_name, static_fallback_text=static_prompt,
            brand_id=brand_id, username=username, tracking_id=tracking_id, stage="guard",
            token_acc=token_acc,
        )
    if parsed is None or not isinstance(parsed, dict):
        result = dict(empty_result)
        result["instruction"] = always_avoid_instruction
        result["has_guard"] = bool(always_avoid_labels)
        result["has_relevant_guard"] = False  # blanket-only, LLM classifier gagal jalan
        # tetap sertakan active_catalog walau LLM classifier
        # gagal parse -- katalognya sendiri (current_labels) valid, tidak
        # bergantung pada hasil parsing LLM classifier di atas.
        result["active_catalog"] = current_labels if current_applicable else []
        # paket status produk TETAP dikirim walau classifier gagal parse.
        # Ini justru titik paling penting untuk gerbang status di rag_service:
        # sumbernya BQ/KMS/catatan manual, sama sekali TIDAK bergantung pada
        # hasil parsing LLM. Jadi walau classifier mati total, FAQ milik SKU
        # discontinued tetap tidak bisa lolos jadi konteks jawaban.
        result["product_status"] = (
            _build_product_status(always_avoid_labels, current_labels, sku_identity_labels)
            if current_applicable else None
        )
        # Fail-open eksplisit: classifier (satu-satunya sumber product_related)
        # gagal jalan sama sekali, jadi TIDAK ADA dasar untuk skip -- anggap
        # True (bukan ikut default False di empty_result) supaya blanket
        # always_avoid_instruction yang barusan di-set tetap konsisten dengan
        # flag ini di caller manapun yang baca "product_related".
        result["product_related"] = True
        result["catalog_cold_start"] = catalog_cold_start
        logger.warning(
            f"[ProductCatalog][CLASSIFIER_RESULT] brand={brand_id} | "
            f"text={text[:150]} | LLM classifier GAGAL parse JSON -- "
            f"fallback ke blanket always_avoid_instruction saja "
            f"(has_avoid_labels={bool(always_avoid_labels)})"
        )
        return result

    # Status SKU bersifat deterministik: model hanya boleh menandai
    # discontinued bila komentar menyebut nama variant yang cocok. Ini
    # mencegah classifier melewatkan Almond Soya, sekaligus mencegah satu
    # varian BQ discontinued menutup Esensis/keluarga yang masih aktif.
    if current_applicable:
        deterministic_term = _resolve_explicit_discontinued_match(
            text,
            list(current_discontinued_labels) + list(merged_discontinued_notes),
            current_labels,
            sku_identity_labels,
        )
        llm_dp = parsed.get("discontinued_product") or {}
        if deterministic_term:
            parsed["discontinued_product"] = {
                "found": True,
                "term": deterministic_term,
            }
            logger.info(
                f"[ProductCatalog][DISCONTINUED_DETERMINISTIC_MATCH] brand={brand_id} | "
                f"term={deterministic_term!r} | text={text[:150]!r}"
            )
        elif llm_dp.get("found"):
            parsed["discontinued_product"] = {"found": False, "term": ""}
            logger.warning(
                f"[ProductCatalog][DISCONTINUED_AMBIGUOUS_REJECTED] brand={brand_id} | "
                f"llm_term={(llm_dp.get('term') or '')!r} tidak match SKU discontinued "
                f"secara spesifik atau bertentangan dengan sinyal aktif | text={text[:150]!r}"
            )

    # ======================================================
    # log ringkasan hasil classifier
    # SEGERA setelah parsed berhasil, SEBELUM percabangan per sub-guard --
    # supaya SELALU tercetak untuk setiap komentar yang berhasil diproses
    # LLM classifier, terlepas dari hasilnya found=true atau found=false
    # di semua field. Ini menutup blind spot observability: sebelumnya
    # kalau semua found=false, tidak ada jejak log run_product_guard()
    # sama sekali untuk komentar itu.
    # ======================================================
    _up_log = parsed.get("unknown_product") or {}
    _dp_log = parsed.get("discontinued_product") or {}
    _ob_log = parsed.get("other_brand_mention") or {}
    _fam_log = parsed.get("family_mentions") or []
    # Default True kalau field belum ada di response (mis. model lama/gagal
    # ikutin schema baru) -- fail-safe ke arah TETAP menyertakan blanket
    # always_avoid_instruction, bukan diam-diam menghilangkan proteksi.
    product_related = bool(parsed.get("product_related", True))
    intent_note = (parsed.get("intent_note") or "").strip()
    intent_instruction = ""
    if intent_note:
        intent_instruction = (
            "\n\nKONTEKS MAKNA KOMENTAR (dari pembacaan menyeluruh komentar+caption/thread, "
            "BUKAN pertanyaan/permintaan info produk langsung):\n"
            f'"{intent_note}"\n'
            "WAJIB jawab SESUAI konteks di atas (manfaatkan info caption/thread yang relevan "
            "kalau ada) -- JANGAN jatuh ke jawaban deskripsi produk generik/FAQ yang tidak "
            "nyambung ke apa yang sebenarnya disampaikan customer ini."
        )
        logger.info(
            f"[ProductCatalog][INTENT_NOTE] brand={brand_id} | text={text[:150]} | "
            f"intent_note={intent_note}"
        )

    logger.info(
        f"[ProductCatalog][CLASSIFIER_RESULT] brand={brand_id} | text={text[:150]} | "
        f"unknown_product.found={_up_log.get('found')} term={_up_log.get('term')!r} | "
        f"discontinued_product.found={_dp_log.get('found')} term={_dp_log.get('term')!r} | "
        f"family_mentions_count={len(_fam_log) if isinstance(_fam_log, list) else 0} | "
        f"other_brand_mention.found={_ob_log.get('found')} brand_name={_ob_log.get('brand_name')!r} | "
        f"product_related={product_related}"
    )

    if _shadow_candidate is not None:
        _sh_flags = {
            "unknown": bool(_up_log.get("found")), "discontinued": bool(_dp_log.get("found")),
            "family": bool(_fam_log), "other_brand": bool(_ob_log.get("found")),
        }
        _sh_any = any(_sh_flags.values())
        logger.info(
            f"[ProductCatalog][GUARD_SHADOW] brand={brand_id} | code_candidate={_shadow_candidate} | "
            f"code_reason={_cand_reason!r} | clf_needs_guard={classifier_needs_guard} | "
            f"llm_product_related={product_related} | llm_flags={_sh_flags} | text={text[:100]!r}"
        )
        if _shadow_candidate is False and (_sh_any or product_related):
            logger.warning(
                f"[ProductCatalog][GUARD_SHADOW_MISS] severity={'FLAG' if _sh_any else 'PRODUCT_RELATED_ONLY'} | "
                f"brand={brand_id} | llm_flags={_sh_flags} | intent_note={intent_note[:80]!r} | text={text[:150]!r}"
            )
        # Perbandingan sinyal: kode saja vs gabungan (kode DAN classifier sama-sama bilang
        # "tidak perlu guard"). Hanya log; dipakai memutuskan on dari data, bukan tebakan.
        if classifier_needs_guard is not None:
            _union_skip = (_shadow_candidate is False) and (not classifier_needs_guard)
            logger.info(
                f"[ProductCatalog][GUARD_UNION] brand={brand_id} | code_skip={_shadow_candidate is False} | "
                f"clf_skip={not classifier_needs_guard} | union_skip={_union_skip} | "
                f"llm_needed={bool(_sh_any or product_related)} | llm_flags_any={_sh_any}"
            )
            if _union_skip and (_sh_any or product_related):
                logger.warning(
                    f"[ProductCatalog][GUARD_UNION_MISS] severity={'FLAG' if _sh_any else 'PRODUCT_RELATED_ONLY'} | "
                    f"brand={brand_id} | llm_flags={_sh_flags} | text={text[:150]!r}"
                )

    # ── TOKEN OPTIMASI: skip blanket always_avoid_instruction (bisa ~90
    # baris/ribuan token) kalau classifier yang SAMA ini (satu LLM call,
    # bukan heuristik kata kunci terpisah) sudah nilai komentar ini TIDAK
    # menyinggung produk sama sekali (product_related=false). Ini beda
    # dari discontinued_product.found (yang butuh kecocokan ISTILAH
    # persis) -- product_related jauh lebih permisif/kasar, cuma nyaring
    # komentar yang JELAS tidak nyambung produk (sapaan, emoji, CTA
    # generik), jadi tidak melemahkan jaring pengaman poin 9 di atas
    # (yang sengaja tidak bergantung pada match literal per istilah).
    if not product_related:
        always_avoid_instruction = ""

    # --- Parse discontinued_product ---
    discontinued_guard = dict(empty_discontinued_guard)
    dp = parsed.get("discontinued_product") or {}

    # [DISCONTINUED-BARE-BRAND] 
    if dp.get("found") and (dp.get("term") or "").strip():
        own_keywords_for_dp_check = _get_own_keywords_for_brands({brand_id} | family_ids)
        if _term_is_bare_brand_mention(str(dp.get("term") or ""), own_keywords_for_dp_check):
            logger.warning(
                f"[ProductCatalog][DISCONTINUED_GUARD_REJECTED] brand={brand_id} | "
                f"tracking_id={tracking_id} | term={dp.get('term')!r} adalah sebutan "
                f"nama brand sendiri (bukan SKU spesifik) -- kemungkinan false-positive "
                f"cold-start/katalog aktif belum sync, TIDAK dianggap discontinued | "
                f"text={text[:150]}"
            )
            dp = {}

    if has_current_discontinued_catalog and dp.get("found") and (dp.get("term") or "").strip():
        term = str(dp.get("term") or "").strip()

        replacement_lines, replacement_candidates = _build_replacement_info(
            brand_id=brand_id,
            discontinued_term=term,
            replacement_notes=replacement_notes,
            kms_articles=kms_articles,
            kms_active_mentioned=kms_active_mentioned,
            api_key=api_key,
            token_acc=token_acc,
            tracking_id=tracking_id or "",
            username=username or "",
        )

        replacement_hint = (
            "\nProduk pengganti yang RELEVAN dan WAJIB ditawarkan secara "
            "eksplisit (sebutkan namanya):\n" + "\n".join(replacement_lines)
            if replacement_lines else
            "\n(Tidak ditemukan produk pengganti yang cukup relevan secara "
            "otomatis -- kalau memungkinkan, ajak customer untuk konsultasi "
            "lebih lanjut lewat DM/kontak resmi supaya bisa dibantu carikan "
            "opsi yang sesuai kebutuhannya, JANGAN memaksakan rekomendasi "
            "produk yang tidak relevan.)"
        )

        instruction = (
            f"\n\nPERHATIAN: User menanyakan sesuatu tentang '{term}' yang MEMANG "
            f"PERNAH ADA di brand ini namun SAAT INI SUDAH TIDAK DIPRODUKSI/"
            f"DISCONTINUED. Balasan WAJIB mengikuti struktur berikut, dan HARUS "
            f"tetap relevan menjawab APA YANG SEBENARNYA DITANYAKAN user (harga, "
            f"keunggulan/kandungan, cara pakai, dll) -- tapi jawabannya soal "
            f"PRODUK PENGGANTI di bawah, BUKAN produk yang sudah discontinued:\n"
            f"1. Sampaikan dengan jelas & sopan bahwa '{term}' sudah tidak "
            f"diproduksi lagi -- JANGAN sebut ulang nama ini lebih dari sekali.\n"
            f"2. Kalau relevan dengan pertanyaan user (terutama soal stok/"
            f"ketersediaan/harga), jelaskan bahwa produk ini kalau MASIH terlihat "
            f"di toko/marketplace, itu kemungkinan SISA STOK LAMA yang masih "
            f"beredar (bukan produksi baru) -- sehingga ketersediaan dan harganya "
            f"BISA BERBEDA-BEDA tergantung stok yang tersisa di masing-masing "
            f"toko, dan customer sebaiknya cek langsung ke toko/marketplace "
            f"terkait untuk info harga & ketersediaan yang akurat. JANGAN "
            f"menyebutkan angka harga apa pun dari data lama produk ini -- data "
            f"tersebut sudah tidak terjamin akurat.\n"
            f"3. WAJIB tawarkan produk pengganti yang RELEVAN dengan kebutuhan "
            f"yang tersirat dari produk yang dicari user (bukan produk acak) -- "
            f"gunakan daftar pengganti di bawah. Kalau ada catatan [PERHATIAN: ...] "
            f"pada salah satu pengganti, sampaikan catatan itu dengan jujur ke "
            f"customer (mis. kalau ada karakteristik penting yang tidak sama "
            f"persis).\n"
            f"4. WAJIB jawab pertanyaan ASLI user tapi untuk PRODUK PENGGANTI "
            f"tersebut (misal kalau user tanya harga -> sebutkan/arahkan ke info "
            f"harga produk pengganti; kalau tanya keunggulan -> jelaskan "
            f"keunggulan produk pengganti; dst) -- gunakan informasi produk "
            f"pengganti yang benar-benar ada di knowledge base, JANGAN mengarang "
            f"angka atau klaim apa pun.\n"
            f"{replacement_hint}"
        )

        customer_facing_names, soya_disclaimer_needed = _customer_facing_replacement_names(
            replacement_candidates, text, term
        )
        if customer_facing_names:
            suggestion_sentence = (
                "Sebagai gantinya, {greet} bisa coba varian "
                + ", ".join(customer_facing_names)
                + " yang masih tersedia dan sesuai kebutuhan ya."
            )
            if soya_disclaimer_needed:
                suggestion_sentence += (
                    " Khusus varian Soya, ini formula khusus untuk kondisi "
                    "alergi protein susu sapi (CMPA) ya {greet} -- kalau Si Kecil "
                    "belum terdiagnosis kondisi tersebut, sebaiknya "
                    "dikonsultasikan dulu dengan dokter anak sebelum "
                    "menggantinya."
                )
        else:
            suggestion_sentence = (
                "Silakan coba varian kami yang masih tersedia dan sesuai "
                "kebutuhan ya."
            )

        customer_message_template = (
            "Halo {greet}, mohon maaf untuk produk yang {greet} cari saat ini sudah "
            "tidak diproduksi lagi ya. Kalau {greet} masih menemukan produk ini di "
            "pasaran, kemungkinan itu sisa stok lama yang masih beredar di toko/"
            "reseller, jadi ketersediaan & harganya bisa berbeda-beda tergantung "
            "stok yang tersisa di masing-masing toko. " + suggestion_sentence +
            " Untuk info harga, stok, atau ketersediaan, "
            "{greet} bisa cek langsung di toko/marketplace "
            "resmi ya. {closing} 🙏"
        )

        discontinued_guard = {
            "has_discontinued_product": True,
            "discontinued_terms": [term],
            "instruction": instruction,
            "customer_message_template": customer_message_template,
            "replacement_candidates": replacement_candidates,
        }

        logger.info(
            f"[ProductCatalog] Discontinued product terdeteksi (LLM) | brand={brand_id} | "
            f"mentioned='{term}' | replacements={[r['product_name'] for r in replacement_candidates]} | "
            f"customer_facing_names={customer_facing_names} | text={text[:150]}"
        )

    # --- Parse other_brand_mention ---
    own_and_family_keywords = _get_own_keywords_for_brands({brand_id} | family_ids)

    other_brand_guard = dict(empty_other_brand_guard)
    ob = parsed.get("other_brand_mention") or {}
    ob_confidence = (ob.get("confidence") or "identified").strip().lower()
    _ob_term_lower = (ob.get("term") or "").strip().lower()
    _ob_brand_lower = (ob.get("brand_name") or "").strip().lower()
    _ob_is_own_brand = bool(own_and_family_keywords) and any(
        kw and (kw in _ob_term_lower or kw in _ob_brand_lower or _ob_term_lower in kw)
        for kw in own_and_family_keywords
    )
    if _ob_is_own_brand and ob.get("found"):
        logger.info(
            f"[ProductCatalog] Other-brand mention DIBATALKAN (term/brand_name "
            f"cocok dengan brand sendiri/family) | brand={brand_id} | "
            f"term={ob.get('term')!r} | brand_name={ob.get('brand_name')!r}"
        )
    if (
        ob.get("found")
        and not _ob_is_own_brand
        and (ob.get("term") or "").strip()
        and (ob.get("brand_name") or "").strip()
        and not discontinued_guard["has_discontinued_product"]
        and (ob_confidence == "signal_only" or has_other_known_brands)
    ):
        term = str(ob.get("term") or "").strip()
        other_brand_name = str(ob.get("brand_name") or "").strip()

        if ob_confidence == "signal_only":
            instruction = (
                f"\n\nPERHATIAN: '{term}' kemungkinan produk DI LUAR brand ini (nama "
                f"brand belum pasti). JANGAN bilang 'belum tersedia'. Sampaikan sopan "
                f"itu bukan produk kami tanpa sebut nama brand tsb, arahkan ke produk "
                f"brand ini yang relevan kalau ada."
            )
        else:
            instruction = (
                f"\n\nPERHATIAN: User menanyakan/menyebut '{term}' yang merupakan PRODUK "
                f"DARI BRAND LAIN ('{other_brand_name}'), BUKAN produk brand ini dan BUKAN "
                f"varian yang belum ada/belum tersedia. JANGAN bilang 'belum tersedia', "
                f"'belum ada variannya', atau memberi kesan seolah itu produk brand ini yang "
                f"belum keluar. Sampaikan dengan sopan bahwa itu bukan produk brand ini, "
                f"tanpa menyebut ulang nama brand lain itu secara mencolok/berulang, lalu "
                f"arahkan ke produk brand ini yang relevan kalau ada."
            )

        other_brand_guard = {
            "has_other_brand_mention": True,
            "brand_name": other_brand_name,
            "term": term,
            "instruction": instruction,
        }

        logger.info(
            f"[ProductCatalog] Other-brand mention terdeteksi (LLM) | brand={brand_id} | "
            f"mentioned='{term}' | other_brand='{other_brand_name}' | text={text[:150]}"
        )

    # --- Parse unknown_product ---
    product_guard = dict(empty_product_guard)
    up = parsed.get("unknown_product") or {}
    if (
        has_current_catalog
        and up.get("found")
        and (up.get("term") or "").strip()
        and not discontinued_guard["has_discontinued_product"]
        and not other_brand_guard["has_other_brand_mention"]
    ):
        term = str(up.get("term") or "").strip()
        is_new_flavor_request = bool(up.get("is_new_flavor_request"))
        _term_is_own_brand = bool(own_and_family_keywords) and any(
            kw and (kw in term.lower() or term.lower() in kw)
            for kw in own_and_family_keywords
        )
        if _term_is_own_brand:
            logger.info(
                f"[ProductCatalog] Skip verifikasi other-brand: term "
                f"mengandung nama brand/family sendiri | brand={brand_id} | "
                f"term={term!r}"
            )

        # Skip verifikasi ke BQ brand lain kalau ini jelas-jelas REQUEST rasa
        # baru -- nama rasa umum (matcha, taro, dll) sering match brand lain
        # secara kebetulan, padahal customer bukan nanya soal brand lain.
        verified_other_brand = (
            None if (is_new_flavor_request or _term_is_own_brand)
            else _verify_term_belongs_to_other_brand(term, own_and_family_keywords)
        )

        if verified_other_brand:
            instruction = (
                f"\n\nPERHATIAN: User menanyakan/menyebut '{term}' yang merupakan PRODUK "
                f"DARI BRAND LAIN ('{verified_other_brand}'), BUKAN produk brand ini dan BUKAN "
                f"varian yang belum ada/belum tersedia. JANGAN bilang 'belum tersedia', "
                f"'belum ada variannya', atau memberi kesan seolah itu produk brand ini yang "
                f"belum keluar. Sampaikan dengan sopan bahwa itu bukan produk brand ini, "
                f"tanpa menyebut ulang nama brand lain itu secara mencolok/berulang, lalu "
                f"ARAHKAN user untuk silahkan mengunjungi akun sosial media resmi brand "
                f"tersebut untuk info lebih lanjut. JANGAN sebut nama akun/handle sosial "
                f"media spesifik apapun, cukup sebut 'akun sosial media resmi brand tersebut'."
            )
            customer_message_template = (
                "Halo {greet}, kami hanya melayani seputar produk {brand_id} Untuk informasi lebih lanjut terkait produk tersebut, silahkan "
                "kunjungi akun sosial media resmi brand tersebut ya. "
                "{closing} 🙏"
            )

            other_brand_guard = {
                "has_other_brand_mention": True,
                "brand_name": verified_other_brand,
                "term": term,
                "instruction": instruction,
                "customer_message_template": customer_message_template,
            }

            logger.info(
                f"[ProductCatalog] Unknown->OtherBrand reclassified (BQ verify) | "
                f"brand={brand_id} | term='{term}' | verified_other_brand='{verified_other_brand}' | "
                f"text={text[:150]}"
            )
        else:
            suggestions = [
                s.strip() for s in (up.get("suggested_alternatives") or [])
                if isinstance(s, str) and s.strip()
            ][:3]

            if is_new_flavor_request:
                # User SUDAH TAU produk/rasa ini belum ada -- makanya dia
                # REQUEST. Jangan pakai nada koreksi ("belum ada", "mohon
                # maaf") seolah dia salah kira produknya ada -- itu bikin
                # kesan menggurui. Balas dengan apresiasi atas masukan,
                # bukan penjelasan status ketersediaan.
                instruction = (
                    f"\n\nPERHATIAN: User me-REQUEST rasa/varian '{term}' yang belum "
                    f"tersedia di brand ini. User SUDAH TAU produk ini belum ada -- "
                    f"itu justru alasan dia request. JANGAN jawab dengan nada koreksi "
                    f"seperti 'mohon maaf belum ada' atau 'saat ini belum memiliki "
                    f"varian yang dimaksud' (itu terkesan menggurui, seolah user "
                    f"salah kira). SEBALIKNYA: ucapkan TERIMA KASIH yang tulus atas "
                    f"masukan/request-nya, sampaikan bahwa masukan ini akan "
                    f"dipertimbangkan/disampaikan ke tim terkait"
                    + (
                        f", dan boleh tawarkan varian yang sudah tersedia sebagai "
                        f"opsi sambil menunggu, seperti: " + ", ".join(suggestions) + "."
                        if suggestions else "."
                    )
                    + " Dorong user untuk terus pantau media sosial kami untuk info "
                    f"varian/rasa baru ke depannya. JANGAN sebut ulang nama '{term}' "
                    f"secara spesifik dalam balasan."
                )

                customer_message_template = (
                    "Halo {greet}, terima kasih banyak ya atas masukan dan requestnya! "
                    "Masukan {greet} sangat berarti buat kami dan akan kami sampaikan "
                    "ke tim terkait. Sambil menunggu, silakan coba varian kami yang "
                    "sudah tersedia ya, dan terus pantau media sosial kami untuk info "
                    "varian/rasa baru ke depannya. {closing} 🙏"
                )
            else:
                instruction = (
                    f"\n\nPERHATIAN: User menyebut '{term}' yang TIDAK ditemukan di katalog "
                    f"produk aktif brand ini. JANGAN mengonfirmasi, mengulang, atau membenarkan "
                    f"seolah-olah produk tersebut ada. Harus sampaikan dengan eksplisit, jelas dan sopan bahwa saat ini "
                    f"belum ada varian produk tersebut"
                    + (
                        f", dan tawarkan alternatif produk yang benar-benar ada seperti: "
                        + ", ".join(suggestions) + "."
                        if suggestions else
                        ", ajak user untuk mencoba varian yang sudah tersedia."
                    )
                    + " Dorong juga untuk terus memantau media sosial kami untuk info varian/rasa "
                    f"baru ke depannya. JANGAN sebut ulang nama '{term}' secara spesifik dalam balasan."
                )

                customer_message_template = (
                    "Halo {greet}, mohon maaf saat ini kami belum memiliki varian produk yang "
                    "dimaksud. Silakan coba varian kami yang sudah tersedia ya, dan terus pantau "
                    "media sosial kami untuk info varian/rasa baru ke depannya. {closing} 🙏"
                )

            product_guard = {
                "has_unknown_product": True,
                "unknown_terms": [term],
                "instruction": instruction,
                "customer_message_template": customer_message_template,
                "suggested_alternatives": suggestions,
            }

            logger.info(
                f"[ProductCatalog] Unknown product terdeteksi (LLM) | brand={brand_id} | "
                f"mentioned='{term}' | suggestions={suggestions} | text={text[:150]}"
            )

    # --- Parse family_mentions ---
    family_guard = dict(empty_family_guard)
    fam_mentions_raw = parsed.get("family_mentions") or []
    valid_fam_ids = {fam["brand_id"] for fam in family_blocks}
    matches = []
    for m in fam_mentions_raw:
        if not isinstance(m, dict):
            continue
        fam_brand_id = (m.get("brand_id") or "").strip()
        product_name = (m.get("product_name") or "").strip()
        if not fam_brand_id or not product_name:
            continue
        if fam_brand_id not in valid_fam_ids:
            logger.warning(
                f"[ProductCatalog] LLM balikin brand_id family yang gak dikenal: "
                f"{fam_brand_id!r}, di-skip."
            )
            continue
        matches.append({"brand_id": fam_brand_id, "token": product_name})

    if matches:
        lines = "\n".join(f'- "{m["token"]}" (brand: {m["brand_id"]})' for m in matches)
        family_instruction = (
            "\n\nPRODUCT NAMING GUARD (LINTAS BRAND SATU KELUARGA):\n"
            f"User menyebut produk berikut dari brand lain dalam satu grup (bukan produk akun ini):\n{lines}\n"
            "WAJIB gunakan nama produk di atas PERSIS seperti tertulis saat membahasnya. "
            "DILARANG mengganti/menukar nama produk tersebut dengan nama produk atau brand "
            "akun ini sendiri, meskipun context RAG diambil dari data akun ini."
        )
        family_guard = {
            "has_family_mention": True,
            "matches": matches,
            "instruction": family_instruction,
        }

        logger.info(
            f"[ProductCatalog] Family product mention terdeteksi (LLM) | "
            f"current_brand={brand_id} | matches={matches} | text={text[:150]}"
        )

    # FASE 2 (poin 10 sisa): blanket always_avoid penuh hanya perlu kalau ada
    # guard relevan. Tanpa itu: compact (default) atau dibuang (relevant_only).
    _has_relevant = (
        product_guard["has_unknown_product"]
        or discontinued_guard["has_discontinued_product"]
        or family_guard["has_family_mention"]
        or other_brand_guard["has_other_brand_mention"]
    )
    if always_avoid_instruction and not _has_relevant and ALWAYS_AVOID_MODE != "full":
        always_avoid_instruction = always_avoid_compact if ALWAYS_AVOID_MODE == "compact" else ""

    instruction = (
        always_avoid_instruction
        + product_guard["instruction"]
        + discontinued_guard["instruction"]
        + family_guard["instruction"]
        + other_brand_guard["instruction"]
        + intent_instruction
    )

    return {
        "instruction": instruction,
        "has_guard": (
            bool(always_avoid_instruction)
            or product_guard["has_unknown_product"]
            or discontinued_guard["has_discontinued_product"]
            or family_guard["has_family_mention"]
            or other_brand_guard["has_other_brand_mention"]
        ),

        "has_relevant_guard": (
            product_guard["has_unknown_product"]
            or discontinued_guard["has_discontinued_product"]
            or family_guard["has_family_mention"]
            or other_brand_guard["has_other_brand_mention"]
        ),
        "product_guard": product_guard,
        "discontinued_guard": discontinued_guard,
        "family_guard": family_guard,
        "other_brand_guard": other_brand_guard,
        "active_catalog": current_labels if current_applicable else [],
        "product_related": product_related,
        "intent_note": intent_note,
        "catalog_cold_start": catalog_cold_start,
        # paket status produk (SKU discontinued + aktif, sudah di-token)
        # untuk dioper caller ke rag_service.search_context(). Sumbernya sama
        # dengan always_avoid_labels: BQ bolaktif=0 + sinyal KMS + catatan manual,
        # dan current_labels untuk sisi aktif (EXTRA_ACTIVE + KMS active_mentioned
        # dari isi artikel PK -- BUKAN bolaktif=1).
        # sku_identity_labels ikut dikirim sebagai "identity": daftar SKU yang
        # diketahui ADA (termasuk bolaktif=1). Itu BUKAN sinyal aktif -- hanya
        # dipakai supaya gerbang status memilih kecocokan paling spesifik.
        "product_status": (
            _build_product_status(always_avoid_labels, current_labels, sku_identity_labels)
            if current_applicable else None
        ),
    }

# ===============================
# PREWARM (dipanggil saat APLIKASI/WORKER STARTUP, BUKAN di jalur webhook)
# ---------------------------------------------------------------
# Sekarang dipisah jadi 2 fungsi:
#   - prewarm_brand_catalog_only() / prewarm_all_brands_catalog_only()
#     -> AMAN dipanggil di run_all_brand_sync() (cron + post_fork),
#        cuma warm BQ, tidak ada Gemini call sama sekali.
#   - prewarm_brand_kms_only() / prewarm_all_brands_kms_only()
#     -> SENGAJA TIDAK dipanggil otomatis dari jalur sync/startup lagi.
#        Dipertahankan cuma untuk pemakaian manual/one-off (mis. lewat
#        script CLI terpisah setelah onboarding brand baru yang baru
#        ditambah artikel KMS-nya, dan mau langsung di-warm tanpa
#        nunggu lazy-fetch dari komentar pertama).
# ===============================
def prewarm_brand_catalog_only(brand_id: str, force: bool = False):
    """
    Warm BQ product catalog cache SAJA (get_products_catalog). TIDAK ADA
    panggilan Gemini di sini, aman & murah dipanggil tiap kali
    run_all_brand_sync() jalan (cron 3x sehari + tiap worker post_fork).

    force=True -> abaikan cache lama yang masih fresh, tetap query ulang
    ke BQ (dipakai kalau mau paksa refresh brand yang confignya baru
    diubah).
    """
    if not is_product_catalog_applicable(brand_id):
        logger.info(
            f"[ProductCatalog][PREWARM_CATALOG] brand={brand_id} tidak "
            f"applicable untuk product catalog, skip."
        )
        return

    t0 = time.time()
    try:
        if force:
            with CATALOG_LOCK:
                CATALOG_CACHE.pop(brand_id, None)
        get_products_catalog(brand_id)  # warm BQ catalog cache -- TIDAK ada Gemini call
        logger.info(
            f"[ProductCatalog][PREWARM_CATALOG] BQ catalog cache warmed "
            f"untuk brand={brand_id} dalam {time.time()-t0:.2f}s"
        )
    except Exception:
        logger.warning(
            f"[ProductCatalog][PREWARM_CATALOG] Gagal warm BQ catalog "
            f"brand={brand_id} -- tidak fatal, guard fail-open & "
            f"lazy-fetch normal saat komentar pertama masuk.",
            exc_info=True,
        )


def prewarm_all_brands_catalog_only(brand_ids: list, parallel: bool = True):
    """
    Versi ringan prewarm_all_brands() -- HANYA warm BQ catalog untuk
    sekumpulan brand, TANPA ekstraksi KMS (TANPA Gemini call sama
    sekali). Ini yang dipanggil dari run_all_brand_sync() di app.py.
    """
    if not parallel:
        for bid in brand_ids:
            prewarm_brand_catalog_only(bid)
        return

    threads = [
        threading.Thread(
            target=prewarm_brand_catalog_only, args=(bid,),
            daemon=True, name=f"prewarm-catalog-{bid}",
        )
        for bid in brand_ids
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


def prewarm_brand_kms_only(brand_id: str, api_key: str, force: bool = False):
    """
    Warm KMS product signals cache SAJA (ekstraksi Gemini). Ini bagian
    yang MAHAL -- SENGAJA TIDAK dipanggil otomatis dari
    run_all_brand_sync()/post_fork lagi. Dipertahankan untuk pemakaian
    manual/one-off saja.

    Kalau tidak dipanggil manual, cache KMS brand ini akan terisi
    dengan sendirinya lewat lazy-fetch pertama kali
    get_kms_product_signals() dipanggil dari run_product_guard() saat
    ada komentar customer beneran masuk (fail-open, non-blocking,
    stale-while-revalidate -- lihat get_kms_product_signals()).
    """
    if not is_product_catalog_applicable(brand_id):
        logger.info(
            f"[ProductCatalog][PREWARM_KMS] brand={brand_id} tidak "
            f"applicable untuk product catalog, skip."
        )
        return

    logger.info(f"[ProductCatalog][PREWARM_KMS] Mulai warm KMS brand={brand_id}...")
    t0 = time.time()
    try:
        if force:
            with KMS_STATUS_LOCK:
                KMS_STATUS_CACHE.pop(brand_id, None)

        articles = get_kms_articles_cached(brand_id)  # warm cache artikel KMS -- baca file lokal, tidak ada Gemini
        if articles:
            signals = _extract_kms_product_signals(brand_id, articles, api_key, reason="prewarm_manual")  # BLOCKING, manggil Gemini
            with KMS_STATUS_LOCK:
                KMS_STATUS_CACHE[brand_id] = (signals, _kms_status_ts(signals))

        logger.info(
            f"[ProductCatalog][PREWARM_KMS] Selesai warm KMS brand={brand_id} "
            f"dalam {time.time()-t0:.1f}s"
        )
    except Exception:
        logger.warning(
            f"[ProductCatalog][PREWARM_KMS] Gagal warm KMS brand={brand_id} -- "
            f"tidak fatal, guard akan fail-open & background-refresh normal "
            f"saat komentar pertama masuk.",
            exc_info=True,
        )


def prewarm_all_brands_kms_only(brand_ids: list, api_key: str, parallel: bool = True):
    """
    Versi KMS-only dari prewarm_all_brands() lama. TIDAK dipanggil
    otomatis dari jalur startup -- sediakan untuk pemakaian manual saja.
    """
    if not parallel:
        for bid in brand_ids:
            prewarm_brand_kms_only(bid, api_key)
        return

    threads = [
        threading.Thread(
            target=prewarm_brand_kms_only, args=(bid, api_key),
            daemon=True, name=f"prewarm-kms-{bid}",
        )
        for bid in brand_ids
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


# ===============================
# [DEPRECATED] Wrapper gabungan lama -- dipertahankan cuma biar
# backward-compatible kalau ada pemanggil lain yang belum di-update.
# JANGAN dipanggil dari jalur sync/startup otomatis lagi -- pakai
# prewarm_brand_catalog_only() untuk itu. Fungsi ini masih menjalankan
# KEDUA bagian (BQ + KMS/Gemini) sekaligus, persis perilaku lama.
# ===============================
def prewarm_brand(brand_id: str, api_key: str, force: bool = False):
    prewarm_brand_catalog_only(brand_id, force=force)
    prewarm_brand_kms_only(brand_id, api_key, force=force)


def prewarm_all_brands(brand_ids: list, api_key: str, parallel: bool = True):
    prewarm_all_brands_catalog_only(brand_ids, parallel=parallel)
    prewarm_all_brands_kms_only(brand_ids, api_key, parallel=parallel)


# ===============================
# WRAPPER INDIVIDUAL
# ===============================
def extract_and_validate_products(text: str, brand_id: str, api_key: str) -> dict:
    return run_product_guard(text, brand_id, api_key)["product_guard"]


def detect_discontinued_product_mentions(text: str, brand_id: str, api_key: str) -> dict:
    return run_product_guard(text, brand_id, api_key)["discontinued_guard"]


def detect_family_product_mentions(text: str, brand_id: str, api_key: str) -> dict:
    return run_product_guard(text, brand_id, api_key)["family_guard"]


def detect_other_brand_mentions(text: str, brand_id: str, api_key: str) -> dict:
    return run_product_guard(text, brand_id, api_key)["other_brand_guard"]
