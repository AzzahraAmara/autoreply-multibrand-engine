"""
core/prompt_cache_service.py
=================================================================
TUJUAN
-------
Blok instruksi statis (UNIVERSAL_BOT_RULES_STATIC + katalog produk aktif
brand) dikirim ULANG-ULANG, PERSIS SAMA, di SETIAP request comment-reply/
fallback/DM -- untuk SEMUA brand, SEMUA jenis komentar. Ukurannya sendirian
sudah ~17-21rb token. Modul ini bikin & mengelola Gemini "CachedContent"
per brand supaya blok statis itu HANYA dikirim & dibayar penuh SEKALI
(saat cache dibuat/di-refresh), lalu request-request berikutnya cukup
direferensikan lewat `cached_content=<nama_cache>`.

BATASAN YANG PERLU DISADARI (supaya ekspektasi jelas, bukan disembunyikan):
    Registry ini masih in-memory PER PROSES. Kalau aplikasi ini nantinya
    jalan di lebih dari 1 instance/proses BERSAMAAN (mis. Cloud Run
    di-scale ke beberapa instance saat traffic naik), masing-masing
    instance tetap akan punya registry-nya sendiri-sendiri, dan BISA
    tetap ada cache dibuat lebih dari sekali (satu per instance yang
    dapat traffic). Itu TIDAK fatal -- reply tetap jalan normal & tetap
    dapat cache-hit yang murah pada request-request berikutnya SELAMA
    instance yang sama yang menangani -- cuma belum 100% optimal kalau
    memang sering scale ke banyak instance.

FAIL-OPEN tetap dipertahankan: kalau `caches.create()` gagal (API error,
quota, dsb), fungsi return None dan caller WAJIB fallback ke prompt tanpa
caching (lihat CARA PAKAI) -- comment TETAP harus terbalas, caching cuma
optimasi biaya, bukan syarat bot bisa jalan.

CARA PAKAI (tidak berubah):

    from core.prompt_cache_service import get_cached_content_name
    from core.bot_rules import UNIVERSAL_BOT_RULES_STATIC, UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER

    static_block = UNIVERSAL_BOT_RULES_STATIC + active_catalog_block
    cache_name = get_cached_content_name(
        brand_id=brand_id, api_key=key,
        model_name=brand_config["model"]["name"],
        static_text=static_block,
    )

    if cache_name:
        prompt = f"{prompt}{guard_instructions_tanpa_catalog}\n\n{dynamic_tail}"
    else:
        prompt = f"{prompt}{guard_instructions_tanpa_catalog}{static_block}\n\n{dynamic_tail}"

    response = call_gemini_until_success(
        gemini_client, prompt, model_name, cached_content=cache_name,
    )

CATATAN -- INVALIDASI CACHE:
    Cache di-key oleh (brand_id, model_name) + hash isi static_text.
    Begitu active_catalog berubah atau UNIVERSAL_BOT_RULES_STATIC di-edit,
    hash-nya otomatis beda -> cache lama otomatis dianggap tidak cocok
    dan cache baru dibuat pada request berikutnya. Tidak perlu invalidasi
    manual.

CATATAN -- TTL:
    Cache Gemini dibuat dengan TTL (lihat CACHE_TTL_SECONDS, saat ini 3
    jam). Selama cache masih hidup dalam TTL tsb dan request-nya
    ditangani instance yang sama, cache dipakai ulang terus.

CATATAN -- CARA NYALA/MATIKAN FITUR INI:
    SATU env var: PROMPT_CACHE_ENABLED, di-set LANGSUNG di platform
    (Cloud Run console / --set-env-vars / Terraform / CI) -- BUKAN
    lewat file .env, karena Cloud Run tidak baca file .env otomatis.

        PROMPT_CACHE_ENABLED=true   -> caching NYALA
        (nilai lain apapun / tidak diset) -> caching MATI (default)

    TIDAK ADA pengecualian atau logika tebak-tebakan lain (tidak
    berdasarkan nama project, environment, atau apapun) -- env var ini
    satu-satunya sumber kebenaran. Ubah nilainya lalu redeploy kalau mau
    toggle di masa depan, tidak perlu ubah kode.
"""

import hashlib
import logging
import os
import threading
import time

import google.genai as genai
from google.genai import types

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# TOGGLE CACHING
#
# Cara pakai: set env var PROMPT_CACHE_ENABLED langsung di platform
# (Cloud Run console / --set-env-vars / Terraform / CI) -- BUKAN lewat
# file .env, karena Cloud Run tidak membaca file .env secara otomatis.
#
#   PROMPT_CACHE_ENABLED=true   -> caching NYALA
#   (nilai lain apapun, atau tidak diset sama sekali) -> caching MATI
#
# Default MATI kalau tidak diset supaya aman -- kalau suatu saat mau
# dinyalakan lagi, tinggal set nilainya jadi "true" lalu redeploy.
# Tidak perlu ubah kode apapun.
# ─────────────────────────────────────────────────────────────
_raw_value = os.getenv("PROMPT_CACHE_ENABLED", "")
PROMPT_CACHE_ENABLED = _raw_value.strip().lower() == "true"

logger.info(
    f"[PROMPT_CACHE] PROMPT_CACHE_ENABLED={PROMPT_CACHE_ENABLED} "
    f"(raw env value={_raw_value!r})"
)

CACHE_TTL_SECONDS = 10800  # 3 jam
CACHE_TTL_STR = f"{CACHE_TTL_SECONDS}s"
_EXPIRY_MARGIN_SECONDS = 60  # anggap expired 60 detik lebih awal dari TTL asli, hindari race di boundary

# Registry in-memory: key "{brand_id}::{model_name}" -> {"name","hash","expires_at"}
_cache_registry: dict = {}
_registry_lock = threading.Lock()

# Lock KHUSUS per (brand_id, model_name), dipakai membungkus proses
# cek-ulang + create supaya request konkuren utk key yang sama tidak
# saling bikin cache duplikat. Pakai lock per-key (bukan 1 lock global)
# supaya brand/model berbeda tetap bisa create cache secara paralel.
_key_locks: dict = {}
_key_locks_guard = threading.Lock()


def _get_key_lock(key: str) -> threading.Lock:
    with _key_locks_guard:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _key_locks[key] = lock
        return lock


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def clear_local_cache():
    """
    Kosongkan registry in-memory instance ini. Dipanggil scheduler saat
    sync brand config (lihat config_loader.clear_config_caches()) supaya
    instance ini tidak nyangkut ke entry cache yang basi.
    """
    with _registry_lock:
        _cache_registry.clear()
    logger.info("[PROMPT_CACHE] Local registry cache dikosongkan.")


def get_cached_content_name(brand_id: str, api_key: str, model_name: str, static_text: str):
    """
    Return nama CachedContent Gemini ("cachedContents/xxxx") yang valid utk
    kombinasi (brand_id, model_name, isi static_text SAAT INI).

    - Kalau sudah ada cache valid (belum expired, hash isi masih sama) ->
      langsung return nama cache yang ada, TANPA panggilan API baru.
    - Kalau belum ada / sudah expired / isi static_text berubah -> ambil
      lock KHUSUS key ini dulu (supaya request konkuren lain utk brand
      yang sama menunggu, bukan ikut create), cek ULANG di dalam lock
      (siapa tahu barusan dibuat oleh thread lain), baru kalau memang
      belum ada -> bikin CachedContent baru via Gemini API.
    - Kalau ada error apapun saat membuat cache -> return None
      (caller WAJIB fallback ke prompt biasa, lihat docstring modul).
    """
    if not PROMPT_CACHE_ENABLED:
        # Disabled sengaja untuk environment ini (lihat PROMPT_CACHE_ENABLED
        # di atas). Return None -> caller sudah fail-open ke prompt tanpa
        # caching secara normal, comment tetap terbalas seperti biasa, cuma
        # bayar token penuh (tidak ada cache-hit maupun storage cost).
        logger.debug(
            f"[PROMPT_CACHE] brand={brand_id} | caching OFF "
            f"(PROMPT_CACHE_ENABLED=False) -- skip, pakai prompt tanpa cache."
        )
        return None

    if not static_text:
        logger.debug(f"[PROMPT_CACHE] brand={brand_id} | static_text kosong -- skip caching")
        return None

    key = f"{brand_id}::{model_name}"
    content_hash = _content_hash(static_text)
    now = time.time()

    # 1) Fast path: cek tanpa perlu ambil key-lock dulu. Kalau sudah ada
    #    cache valid, langsung dipakai -- ini yang bakal kena di HAMPIR
    #    SEMUA request normal (mayoritas trafik).
    with _registry_lock:
        entry = _cache_registry.get(key)
        if entry and entry["hash"] == content_hash and entry["expires_at"] > now:
            return entry["name"]

    # 2) Belum ada cache valid -> perlu create. Ambil lock KHUSUS key ini
    #    supaya request konkuren lain utk brand+model yang SAMA tidak
    #    ikut create bersamaan.
    key_lock = _get_key_lock(key)
    with key_lock:
        # Cek ULANG di dalam lock -- kemungkinan besar thread lain yang
        # tadinya "menang" lock ini barusan selesai create, jadi kita
        # tinggal pakai hasilnya, tidak perlu create lagi.
        with _registry_lock:
            entry = _cache_registry.get(key)
            if entry and entry["hash"] == content_hash and entry["expires_at"] > now:
                return entry["name"]

        try:
            client = genai.Client(api_key=api_key)

            cached = client.caches.create(
                model=model_name,
                config=types.CreateCachedContentConfig(
                    system_instruction=types.Content(
                        parts=[types.Part(text=static_text)]
                    ),
                    ttl=CACHE_TTL_STR,
                    display_name=f"bot-rules-{brand_id}-{content_hash}",
                ),
            )

            with _registry_lock:
                _cache_registry[key] = {
                    "name": cached.name,
                    "hash": content_hash,
                    "expires_at": now + CACHE_TTL_SECONDS - _EXPIRY_MARGIN_SECONDS,
                }

            logger.info(
                f"[PROMPT_CACHE] brand={brand_id} | model={model_name} | "
                f"cache baru dibuat | name={cached.name} | "
                f"chars={len(static_text)} | "
                f"hash={content_hash} | ttl={CACHE_TTL_SECONDS}s"
            )

            return cached.name

        except Exception:
            logger.warning(
                f"[PROMPT_CACHE] Gagal bikin CachedContent utk brand={brand_id}, "
                f"model={model_name} -- fallback ke prompt tanpa caching (biaya "
                f"token penuh utk request ini, tapi reply tetap jalan normal)."
            )
            return None