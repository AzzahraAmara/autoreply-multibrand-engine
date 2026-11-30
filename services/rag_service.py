import os
import math
import json
import hashlib
import logging
import shutil
import time
import random
import threading
import psutil
import gc
import re
import numpy as np  # dipakai compute_fallback_similarity (cosine similarity)
from typing import Any, Optional, cast
from collections import OrderedDict
from langchain_chroma import Chroma
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_core.documents import Document
from core.config_loader import load_brand_config, resolve_path
from services.utils.text_processing import split_questions, remove_greeting

# ===============================
# GLOBAL CACHE & LOCKS
# ===============================
VECTOR_STORE = {
    "faq": OrderedDict(),
    "pk":  OrderedDict()
}

# CATATAN MEMORY
MAX_CACHE_SIZE = int(os.getenv("MAX_CACHE_SIZE", "2"))
CACHE_TTL_SEC  = int(os.getenv("CACHE_TTL_SEC",  "180"))
RAG_EVICTOR_INTERVAL_SEC = int(os.getenv("RAG_EVICTOR_INTERVAL_SEC", "60"))

VECTOR_LOCKS       = {}
VECTOR_LOCKS_META  = threading.Lock()
CACHE_LOCK         = threading.Lock()

logger = logging.getLogger(__name__)

# ===============================
# CONFIG
# ===============================
EMBED_MODEL          = "models/gemini-embedding-001"
TOP_K                = 15
PER_QUESTION_CONTEXT = 2
MAX_CONTEXT          = 5
# [TOKEN] Batas konteks yang DIKIRIM ke prompt generate per tipe (FAQ/PK). Retrieval, skor, dan
# qualified_confidence tetap memakai MAX_CONTEXT penuh -- hanya teks prompt yang dipangkas.
# 0 = tanpa batas (perilaku lama).
RAG_PROMPT_MAX_ITEMS = int(os.getenv("RAG_PROMPT_MAX_ITEMS", "3"))
RAG_PROMPT_ITEM_MAX_CHARS = int(os.getenv("RAG_PROMPT_ITEM_MAX_CHARS", "1500"))

BATCH_SIZE            = int(os.getenv("RAG_EMBED_BATCH_SIZE", "50"))

BATCH_MAX_RETRIES    = 8
INTER_BATCH_SLEEP    = 1.5

BACKOFF_BASE       = 2
BACKOFF_MULTIPLIER = 2
BACKOFF_CAP        = 300
BACKOFF_JITTER_MAX = 10

_SSL_ERROR_KEYWORDS        = ("SSL", "EOF", "UNEXPECTED_EOF", "ConnectError", "SSLError")
_RATE_LIMIT_ERROR_KEYWORDS = ("RESOURCE_EXHAUSTED", "429")

RAG_MATCH_FLOOR = float(os.getenv("RAG_MATCH_FLOOR", "0.15"))
RAG_CONFIDENCE_THRESHOLD = float(os.getenv("RAG_CONFIDENCE_THRESHOLD", "0.85"))

# toleransi ambang KHUSUS jalur substitusi status produk. Dipakai HANYA
# ketika item milik SKU discontinued dibuang dari kandidat dan digantikan item
# milik SKU aktif pada pertanyaan yang sama. Alasannya: pengganti yang relevan
# sering berada tepat di bawah RAG_CONFIDENCE_THRESHOLD (kasus nyata: 0.8492 vs
# ambang 0.85), sehingga tanpa toleransi ini reply_status jatuh ke fallback dan
# pertanyaan harga tidak terjawab padahal datanya ADA dan statusnya benar.
# SENGAJA konstanta terpisah, bukan menurunkan RAG_CONFIDENCE_THRESHOLD: jalur
# normal tidak boleh ikut melonggar. Tetap wajib di atas RAG_MATCH_FLOOR.
RAG_STATUS_SUB_TOLERANCE = float(os.getenv("RAG_STATUS_SUB_TOLERANCE", "0.05"))

# ===============================
# RAG SCORE LOGGING (logger terpisah bernama "rag_score")
# ===============================
RAG_SCORE_LOGGER = logging.getLogger("rag_score")
_RAG_SCORE_CONTEXT = threading.local()


def set_rag_score_context(comment_id):
    """
    Dipanggil dari comment_service.py (titik paling awal begitu comment_id
    kebaca dari webhook, SEBELUM search_context() dipanggil) -- BUKAN dari
    local_test.py -- supaya atribusi comment_id di log 'rag_score' jalan
    baik di production maupun local test (local_test.py memanggil fungsi
    production yang sama, jadi otomatis ke-cover tanpa perlu hack terpisah).
    """
    _RAG_SCORE_CONTEXT.comment_id = comment_id


def _current_rag_score_comment_id():
    return getattr(_RAG_SCORE_CONTEXT, "comment_id", None)

# ===============================
# QUALIFIED CONFIDENCE CONFIG
# ===============================
CONF_CONSISTENCY_PENALTY_CAP = float(os.getenv("CONF_CONSISTENCY_PENALTY_CAP", "0.3"))
CONF_SUPPORT_BONUS_PER_ITEM  = float(os.getenv("CONF_SUPPORT_BONUS_PER_ITEM", "0.02"))
CONF_SUPPORT_BONUS_CAP       = float(os.getenv("CONF_SUPPORT_BONUS_CAP", "0.1"))
CONF_QUALITY_HIGH_MARGIN   = float(os.getenv("CONF_QUALITY_HIGH_MARGIN", "0.08"))
CONF_QUALITY_MEDIUM_MARGIN = float(os.getenv("CONF_QUALITY_MEDIUM_MARGIN", "0"))

def _empty_qualification(quality: str = "none") -> dict:
    return {
        "raw_confidence":       0.0,
        "qualified_confidence": 0.0,
        "support_count":        0,
        "margin":               0.0,
        "quality":              quality,
        "near_match":           None,
    }


def _qualify_confidence(debug_info: list, raw_confidence: float, threshold: float) -> dict:
    if not debug_info:
        return _empty_qualification("none")

    confidences   = [d["confidence"] for d in debug_info]
    support_count = len(confidences)
    margin        = round(raw_confidence - threshold, 4)

    mean_conf = sum(confidences) / support_count
    variance  = sum((c - mean_conf) ** 2 for c in confidences) / support_count
    consistency_penalty = min(variance * 2, CONF_CONSISTENCY_PENALTY_CAP)

    support_bonus = min(
        (support_count - 1) * CONF_SUPPORT_BONUS_PER_ITEM,
        CONF_SUPPORT_BONUS_CAP
    )

    qualified = round(
        max(0.0, min(1.0, raw_confidence - consistency_penalty + support_bonus)),
        4
    )

    if margin >= CONF_QUALITY_HIGH_MARGIN:
        quality = "high"
    elif margin >= CONF_QUALITY_MEDIUM_MARGIN:
        quality = "medium"
    else:
        quality = "low"

    return {
        "raw_confidence":       raw_confidence,
        "qualified_confidence": qualified,
        "support_count":        support_count,
        "margin":               margin,
        "quality":              quality,
        "near_match":           None,
    }


# ===============================
# FALLBACK CONFIDENCE (NON-RAG)
# ===============================
def compute_fallback_similarity(comment_text: str, jawaban: str):
    """
    dipakai oleh fallback_service.py untuk memberi confidence score
    ke jawaban yang di-generate Gemini di JALUR FALLBACK -- yaitu jawaban
    yang TIDAK melalui search_context()/RAG retrieval sama sekali, sehingga
    tidak punya raw_confidence/qualified_confidence dari _qualify_confidence().

    Cara kerja: hitung cosine similarity antara embedding comment_text
    (pertanyaan/komentar user) vs embedding jawaban bot. Ini murni mengukur
    "seberapa dekat secara semantik jawaban dengan pertanyaan user" -- BUKAN
    "seberapa cocok pertanyaan dengan knowledge base" seperti RAG confidence.

    SENGAJA dipisah namanya (dan nanti disimpan dengan label
    ConfidenceSource="fallback_similarity" di database_service.py) supaya
    dua angka ini -- yang maknanya berbeda -- tidak tertukar/disamakan saat
    dianalisis di reporting/dashboard.

    Return None (kolom QualifiedConfidenceScore jadi NULL) kalau skor TIDAK BISA dihitung:
    teks kosong, panggilan embedding gagal setelah dicoba ulang, atau vektor kosong.
    Dulu kasus ini ditulis 0.0, sehingga "gagal hitung" tidak bisa dibedakan dari
    "jawaban tidak mirip sama sekali". Tetap fail-safe: tidak pernah raise, jadi
    balasan ke user tidak pernah gagal terkirim gara-gara skor ini.
    """
    comment_clean = force_string(comment_text).strip()
    jawaban_clean = force_string(jawaban).strip()
    if not comment_clean or not jawaban_clean:
        logger.warning("[RAG] compute_fallback_similarity: teks kosong -> skor NULL")
        return None

    for attempt in range(FALLBACK_SIM_RETRIES + 1):
        try:
            embeddings  = get_embeddings()
            # Poin 12: kalau RAG sudah meng-embed teks yang SAMA persis (lihat
            # _embed_questions_once), pakai ulang vektornya -> 1 embed call, bukan 2.
            vec_comment = _qvec_get(comment_clean)
            if vec_comment is None:
                vec_comment = embeddings.embed_query(comment_clean)
            vec_jawaban = embeddings.embed_query(jawaban_clean)

            v1 = np.array(vec_comment, dtype=float)
            v2 = np.array(vec_jawaban, dtype=float)

            norm1 = np.linalg.norm(v1)
            norm2 = np.linalg.norm(v2)
            if norm1 == 0 or norm2 == 0:
                logger.warning("[RAG] compute_fallback_similarity: vektor embedding kosong -> skor NULL")
                return None

            cosine_sim = float(np.dot(v1, v2) / (norm1 * norm2))
            return round(max(0.0, min(1.0, cosine_sim)), 4)
        except Exception as exc:
            if attempt < FALLBACK_SIM_RETRIES:
                logger.warning(
                    f"[RAG] compute_fallback_similarity gagal (percobaan {attempt + 1}), "
                    f"coba ulang dalam {FALLBACK_SIM_RETRY_DELAY_SEC}s | error={exc}"
                )
                time.sleep(FALLBACK_SIM_RETRY_DELAY_SEC)
                continue
            logger.warning("[RAG] compute_fallback_similarity failed -> skor NULL (bukan 0.0)", exc_info=True)
            return None
    return None

# ===============================
# ERROR HELPERS & BACKOFF
# ===============================
def _is_ssl_error(text: str) -> bool:
    return any(k in text for k in _SSL_ERROR_KEYWORDS)

def _is_rate_limit_error(text: str) -> bool:
    return any(k in text for k in _RATE_LIMIT_ERROR_KEYWORDS)

def _calc_backoff(attempt: int, reason: str) -> float:
    if reason == "SSL_ERROR":
        return 10.0 + random.uniform(0, 5)
    exp_wait  = BACKOFF_BASE * (BACKOFF_MULTIPLIER ** attempt)
    truncated = min(exp_wait, BACKOFF_CAP)
    jitter    = random.uniform(0, BACKOFF_JITTER_MAX)
    return truncated + jitter

# ===============================
# LOG MEMORY
# ===============================
def log_memory(label: str):
    try:
        mem_mb = psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024
        logger.info(f"[MEMORY] {label} | RAM={mem_mb:.2f} MB")
    except Exception as exc:
        logger.warning(f"[MEMORY] Failed: {exc}")

# ===============================
# LOCK PER-BRAND (mengunci proses REBUILD untuk brand yang sama)
# ===============================
def _get_brand_lock(lock_key: str) -> threading.RLock:
    if lock_key not in VECTOR_LOCKS:
        with VECTOR_LOCKS_META:
            if lock_key not in VECTOR_LOCKS:
                VECTOR_LOCKS[lock_key] = threading.RLock()
    return VECTOR_LOCKS[lock_key]

# ===============================
# GLOBAL CHROMA CLIENT LOCK
# ===============================
_CHROMA_CLIENT_LOCK = threading.Lock()

def _create_chroma_client(chroma_dir: str) -> Chroma:
    with _CHROMA_CLIENT_LOCK:
        return Chroma(persist_directory=chroma_dir, embedding_function=get_embeddings())

def _create_chroma_from_documents(documents: list, chroma_dir: str) -> Chroma:
    with _CHROMA_CLIENT_LOCK:
        return Chroma.from_documents(
            documents=documents,
            embedding=get_embeddings(),
            persist_directory=chroma_dir,
        )

# ===============================
# GLOBAL BUILD SEMAPHORE (batasi rebuild concurrent LINTAS BRAND)
# ===============================
MAX_CONCURRENT_BUILDS = int(os.getenv("RAG_MAX_CONCURRENT_BUILDS", "1"))
_GLOBAL_BUILD_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_BUILDS)

# ===============================
# SAFE DELETE CHROMA OBJECT
# ===============================
def _safe_delete_chroma(vs, label: str):
    if vs is None:
        return
    try:
        if hasattr(vs, "_collection"):
            try: del vs._collection
            except Exception: pass
    except Exception:
        pass
    finally:
        try: del vs
        except Exception: pass
        gc.collect()
        log_memory(f"AFTER DELETE {label}")

# ===============================
# LRU + TTL CACHE EVICTION
# ===============================
def evict_old_vector_store(knowledge_type: str):
    try:
        store  = VECTOR_STORE[knowledge_type]
        now_ts = time.time()

        expired = [
            brand_id for brand_id, (_, last_used) in list(store.items())
            if now_ts - last_used > CACHE_TTL_SEC
        ]
        for brand_id in expired:
            entry = store.pop(brand_id, None)
            if entry:
                vs, _ = entry
                _safe_delete_chroma(vs, f"TTL_EXPIRED {brand_id} ({knowledge_type})")
                logger.info(f"[RAG] TTL evict: {brand_id} ({knowledge_type})")

        while len(store) > MAX_CACHE_SIZE:
            oldest_brand, (oldest_vs, _) = next(iter(store.items()))
            store.pop(oldest_brand)
            _safe_delete_chroma(oldest_vs, f"LRU_EVICT {oldest_brand} ({knowledge_type})")
            logger.info(f"[RAG] LRU evict: {oldest_brand} ({knowledge_type})")

    except Exception:
        logger.warning("[RAG] Cache eviction failed", exc_info=True)


def _background_evictor_loop():
    while True:
        time.sleep(RAG_EVICTOR_INTERVAL_SEC)
        try:
            for kt in list(VECTOR_STORE.keys()):
                with CACHE_LOCK:
                    evict_old_vector_store(kt)
        except Exception:
            logger.exception("[RAG] Background evictor sweep failed")


def start_background_evictor():
    t = threading.Thread(target=_background_evictor_loop, name="rag-cache-evictor", daemon=True)
    t.start()
    logger.info(f"[RAG] Background cache evictor started | interval={RAG_EVICTOR_INTERVAL_SEC}s")
    return t

# ===============================
# CACHE READ & WRITE HELPERS
# ===============================
def _cache_get(knowledge_type: str, brand_id: str):
    with CACHE_LOCK:
        entry = VECTOR_STORE[knowledge_type].get(brand_id)
        if entry is None:
            return None
        vs, _ = entry
        VECTOR_STORE[knowledge_type][brand_id] = (vs, time.time())
        VECTOR_STORE[knowledge_type].move_to_end(brand_id)
        return vs

def _cache_set(knowledge_type: str, brand_id: str, vs):
    with CACHE_LOCK:
        if brand_id in VECTOR_STORE[knowledge_type]:
            existing_vs, _ = VECTOR_STORE[knowledge_type][brand_id]
            if existing_vs is not vs:
                _safe_delete_chroma(vs, f"REDUNDANT {brand_id} ({knowledge_type})")
                return
        VECTOR_STORE[knowledge_type][brand_id] = (vs, time.time())
        VECTOR_STORE[knowledge_type].move_to_end(brand_id)
        evict_old_vector_store(knowledge_type)

# ===============================
# SAFE STRING & GREETING
# ===============================
def force_string(val):
    if val is None:             return ""
    if isinstance(val, str):    return val
    if isinstance(val, bytes):  return val.decode("utf-8", errors="ignore")
    if isinstance(val, (dict, list)):
        try:   return json.dumps(val, ensure_ascii=False)
        except: return str(val)
    return str(val)

def safe_remove_greeting(text, brand_id):
    try:
        return remove_greeting(force_string(text), brand_id)
    except Exception as exc:
        logger.warning(f"[RAG] remove_greeting failed: {exc}", exc_info=True)
        return force_string(text)

# ===============================
# EMBEDDING SINGLETON
# ===============================
_embeddings      = None
_embeddings_lock = threading.Lock()

def get_embeddings():
    global _embeddings
    if _embeddings is None:
        with _embeddings_lock:
            if _embeddings is None:
                try:
                    from dotenv import load_dotenv
                    load_dotenv()
                except Exception:
                    pass

                api_key = os.getenv("GEMINI_API_KEY")

                try:
                    import httpx
                    transport = httpx.HTTPTransport(
                        limits=httpx.Limits(
                            max_connections=15,
                            max_keepalive_connections=5,
                            keepalive_expiry=30,
                        ),
                        retries=3,
                    )
                    client = httpx.Client(transport=transport, http2=True, timeout=120)
                    _embeddings = cast(Any, GoogleGenerativeAIEmbeddings)(
                        model=EMBED_MODEL,
                        google_api_key=api_key,
                        task_type="retrieval_document",
                        max_retries=5,
                        request_options={"timeout": 120},
                        http_client=client,
                    )
                    logger.info("[RAG] Embedding client initialized with stable HTTPX connection pool.")
                except Exception as exc:
                    logger.warning(f"[RAG] Stable HTTPX client failed ({exc}), fallback to default.")
                    _embeddings = cast(Any, GoogleGenerativeAIEmbeddings)(
                        model=EMBED_MODEL,
                        google_api_key=api_key,
                        task_type="retrieval_document",
                        max_retries=3,
                        request_options={"timeout": 120},
                    )
    return _embeddings

def _brand_display_name(brand_id: str) -> str:
    return force_string(brand_id).strip().upper()


def _enrich_query_for_embedding(q: str, brand_id: str, product_filter: Optional[list] = None) -> str:
    """
    Comment Instagram sering casual/pendek dan TIDAK sebut nama brand/produk
    sama sekali (mis. "kandungan gulanya berapa?"), sedangkan FAQ yang
    di-index rata-rata ditulis lengkap dengan nama produk (mis. "Berapa
    kandungan gula pada brand_6 PROTEIN BAR?"). Lihat log rag_score: query
    "kandungan gulanya berapa" vs topic brand_6 PROTEIN BAR cuma dapat
    confidence ~0.70 meski FAQ-nya ADA dan relevan -- gap-nya murni karena
    kata "brand_6" tidak pernah muncul di query, bukan karena datanya tidak
    ada atau threshold ketinggian.

    Fungsi ini SAMA SEKALI TIDAK menyentuh RAG_CONFIDENCE_THRESHOLD,
    RAG_MATCH_FLOOR, atau logic filtering apa pun. Yang diubah HANYA teks
    yang dikirim ke embedding model (task_type=retrieval_query) -- teks asli
    (q) tetap dipakai apa adanya untuk key dict, logging, dan pemilihan
    jawaban. Kalau nama brand/produk SUDAH disebut user di komentarnya, tidak
    ditambah dobel (supaya tidak mengubah makna/menambah bias ke arah lain).
    """
    q_clean = force_string(q).strip()
    if not q_clean:
        return q_clean

    hint = product_filter[0] if product_filter else _brand_display_name(brand_id)
    hint = force_string(hint).strip()
    if not hint or hint.lower() in q_clean.lower():
        return q_clean

    return f"{q_clean} {hint}"


# ===============================
# CACHE VEKTOR QUERY (poin 12)
# ---------------------------------------------------------------
# compute_fallback_similarity() dan search_context() sering meng-embed teks
# komentar yang sama dalam rentang beberapa ratus ms. Cache kecil (TTL pendek)
# ini membuat kedua jalur berbagi satu vektor embedding yang sama lewat
# parameter opsional -- signature fungsi yang sudah ada (fallback_service/
# comment_service) tetap kompatibel tanpa argumen tambahan.
#
# Default (FALLBACK_SIM_REUSE_ENRICHED=0): vektor hanya dipakai ulang kalau
# teks yang di-embed RAG identik dengan teks komentar -- nilai skor TIDAK
# berubah sama sekali. Karena RAG biasanya menambahkan nama brand/produk ke
# query (_enrich_query_for_embedding), hit rate default rendah.
# FALLBACK_SIM_REUSE_ENRICHED=1: vektor query yang sudah di-enrich juga
# dipakai untuk skor fallback -> hit rate tinggi, tapi nilai
# QualifiedConfidenceScore (ConfidenceSource=fallback_similarity) bergeser
# sedikit (embedding komentar+nama brand vs komentar saja).
# ===============================
FALLBACK_SIM_REUSE_ENRICHED = os.getenv("FALLBACK_SIM_REUSE_ENRICHED", "0") == "1"
# Coba ulang embedding skor fallback saat error sementara (SSL/timeout), lalu NULL kalau tetap gagal.
FALLBACK_SIM_RETRIES = max(0, int(os.getenv("FALLBACK_SIM_RETRIES", "1")))
FALLBACK_SIM_RETRY_DELAY_SEC = float(os.getenv("FALLBACK_SIM_RETRY_DELAY_SEC", "1.5"))
_QVEC_TTL_SEC = int(os.getenv("QVEC_CACHE_TTL_SEC", "300"))
_QVEC_MAX = 512
_QVEC_CACHE = {}
_QVEC_LOCK = threading.Lock()


def _qvec_put(text: str, vec):
    key = force_string(text).strip()
    if not key or vec is None:
        return
    with _QVEC_LOCK:
        if len(_QVEC_CACHE) >= _QVEC_MAX:
            now = time.time()
            for k in [k for k, (_, ts) in _QVEC_CACHE.items() if now - ts > _QVEC_TTL_SEC]:
                _QVEC_CACHE.pop(k, None)
            if len(_QVEC_CACHE) >= _QVEC_MAX:
                _QVEC_CACHE.clear()
        _QVEC_CACHE[key] = (vec, time.time())


def _qvec_get(text: str):
    key = force_string(text).strip()
    with _QVEC_LOCK:
        hit = _QVEC_CACHE.get(key)
        if hit and time.time() - hit[1] <= _QVEC_TTL_SEC:
            return hit[0]
    return None


def _embed_questions_once(questions: list, brand_id: Optional[str] = None, product_filter: Optional[list] = None) -> dict:
    """
    Embed tiap pertanyaan HANYA SEKALI, dipakai bareng oleh search_knowledge(faq)
    dan search_knowledge(pk) -- tanpa ini, tiap pertanyaan di-embed 2x terpisah
    (sekali per knowledge_type) karena similarity_search_with_score() selalu
    embed ulang teksnya sendiri.
    Pakai embed_query() (bukan embed_documents/batch) supaya task_type tetap
    "retrieval_query", sama seperti yang dipakai similarity_search_with_score()
    -- cuma di-dedup, cara embed-nya sendiri tidak berubah.
    Fail-safe: kalau embed gagal untuk 1 pertanyaan, dict-nya cuma gak punya
    entry itu -- caller (search_knowledge) fallback ke embed per-call langsung
    untuk pertanyaan itu.

    Kalau brand_id diberikan, teks yang dikirim ke embed_query() adalah hasil
    _enrich_query_for_embedding(q, ...) -- bukan q mentah -- supaya representasi
    vector lebih dekat ke gaya penulisan FAQ (lihat docstring
    _enrich_query_for_embedding). Dict hasil tetap di-key pakai q ASLI (tidak
    enriched), jadi caller (search_knowledge) yang lookup pakai teks komentar
    asli tidak perlu menyesuaikan apa pun.
    brand_id=None -> tidak ada enrichment sama sekali, query dipakai mentah.
    """
    embeddings = get_embeddings()
    result = {}
    for q in questions:
        text_to_embed = (
            _enrich_query_for_embedding(q, brand_id, product_filter)
            if brand_id else q
        )
        try:
            result[q] = embeddings.embed_query(text_to_embed)
            _qvec_put(text_to_embed, result[q])
            if FALLBACK_SIM_REUSE_ENRICHED and text_to_embed != q:
                _qvec_put(q, result[q])
        except Exception:
            logger.warning(f"[RAG] gagal precompute embedding untuk 1 pertanyaan: {q[:100]}", exc_info=True)
    return result

# ===============================
# PATH HELPERS
# ===============================
def get_paths(brand_id: str, knowledge_type: str) -> tuple[str, str, str]:
    config = load_brand_config(brand_id) or {}
    rag_config = config.get("rag") if isinstance(config, dict) else None
    if not isinstance(rag_config, dict):
        raise ValueError(f"[RAG] missing 'rag' config for brand={brand_id}")

    if knowledge_type == "faq":
        json_path  = resolve_path(rag_config.get("faq_path"))
        chroma_dir = resolve_path(rag_config.get("chroma_faq_path"))
    elif knowledge_type == "pk":
        json_path  = resolve_path(rag_config.get("pk_path"))
        chroma_dir = resolve_path(rag_config.get("chroma_pk_path"))
    else:
        raise ValueError(f"Unknown knowledge type: {knowledge_type}")
    if not isinstance(json_path, str) or not isinstance(chroma_dir, str):
        raise ValueError(f"[RAG] missing {knowledge_type} paths for brand={brand_id}")
    hash_file = os.path.join(chroma_dir, f"{knowledge_type}_hash.txt")
    return chroma_dir, json_path, hash_file

def calculate_faq_hash(faq_path: str):
    if not os.path.exists(faq_path):
        return None
    with open(faq_path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()

def _read_hash_file(hash_file: str):
    try:
        if os.path.exists(hash_file):
            with open(hash_file, "r") as _hf:
                val = _hf.read().strip()
            return val or None
    except Exception:
        pass
    return None

# ===============================
# ITEM-LEVEL HASH STORE
# ===============================
def _get_item_hash_path(chroma_dir: str, knowledge_type: str) -> str:
    brand_base = os.path.dirname(os.path.dirname(chroma_dir))
    return os.path.join(brand_base, f"incremental_hashes_{knowledge_type}.json")

def _load_item_hashes(hash_store_path: str) -> dict:
    if not os.path.exists(hash_store_path):
        return {}
    try:
        with open(hash_store_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logger.warning(f"[RAG] Failed to load item hashes ({exc}), treating as empty")
    return {}

def _save_item_hashes(hash_store_path: str, hashes: dict):
    os.makedirs(os.path.dirname(hash_store_path), exist_ok=True)
    tmp_path = hash_store_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(hashes, f, ensure_ascii=False)
        os.replace(tmp_path, hash_store_path)
    except Exception as exc:
        logger.warning(f"[RAG] Failed to save item hashes: {exc}", exc_info=True)
        try: os.remove(tmp_path)
        except Exception: pass

def _compute_item_key(topic: str, explanation: str) -> str:
    raw = f"{topic}|||{explanation}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()

# ===============================
# BATCH EMBED WITH RETRY
# ===============================
def _embed_batch_with_retry(batch_docs: list, batch_num: int, chroma_dir: str, vector_store_ref: list[Optional[Chroma]]):
    for attempt in range(BATCH_MAX_RETRIES):
        try:
            if vector_store_ref[0] is None and not os.path.exists(os.path.join(chroma_dir, "chroma.sqlite3")):
                logger.info(f"[RAG_INIT] Bootstrapping empty structure inside: {chroma_dir}")
                _create_chroma_client(chroma_dir)
                time.sleep(0.5)

            if vector_store_ref[0] is None:
                vector_store_ref[0] = _create_chroma_from_documents(batch_docs, chroma_dir)
            else:
                vector_store_ref[0].add_documents(batch_docs)
            logger.info(f"[RAG] Batch {batch_num} done (attempt {attempt + 1})")
            time.sleep(INTER_BATCH_SLEEP)
            return
        except Exception as exc:
            err_text = str(exc)
            is_last  = (attempt == BATCH_MAX_RETRIES - 1)
            if _is_rate_limit_error(err_text): reason = "RATE_LIMIT"
            elif _is_ssl_error(err_text):      reason = "SSL_ERROR"
            else:                              reason = "GENERAL_ERROR"
            wait = _calc_backoff(attempt, reason)
            logger.warning(f"[RAG] Retry {attempt+1}/{BATCH_MAX_RETRIES} | batch={batch_num} | reason={reason} | wait={wait:.1f}s | {exc}", exc_info=True)
            if is_last:
                logger.error(f"[RAG] Batch {batch_num} GAGAL setelah {BATCH_MAX_RETRIES} retries", exc_info=True)
                raise
            time.sleep(wait)

# ===============================
# BUILD VECTOR STORE
# ===============================
BRAND_SEMAPHORES      = {}
BRAND_SEMAPHORES_LOCK = threading.Lock()

def _get_brand_semaphore(brand_id: str) -> threading.Semaphore:
    with BRAND_SEMAPHORES_LOCK:
        if brand_id not in BRAND_SEMAPHORES:
            BRAND_SEMAPHORES[brand_id] = threading.Semaphore(1)
        return BRAND_SEMAPHORES[brand_id]

def build_vector_store(chroma_dir: str, faq_path: str, hash_file: str):
    try:
        brand_id = chroma_dir.split("brands/")[1].split("/")[0]
    except Exception:
        brand_id = "default_brand"

    brand_semaphore = _get_brand_semaphore(brand_id)

    logger.info(f"[RAG] Waiting semaphore for brand {brand_id}: {chroma_dir}")
    with brand_semaphore:
        logger.info(f"[RAG] Waiting GLOBAL build semaphore for brand {brand_id} (max_concurrent={MAX_CONCURRENT_BUILDS})")
        with _GLOBAL_BUILD_SEMAPHORE:
            logger.info(f"[RAG] Global build semaphore acquired ➔ start incremental build for {brand_id}: {chroma_dir}")
            log_memory(f"BEFORE BUILD {brand_id}")

            if not os.path.exists(faq_path):
                logger.error(f"[RAG] FAQ file not found: {faq_path}")
                return None

            knowledge_type = os.path.basename(hash_file).split("_")[0]
            item_hash_path = _get_item_hash_path(chroma_dir, knowledge_type)
            old_hashes     = _load_item_hashes(item_hash_path)
            is_cold_start  = len(old_hashes) == 0

            with open(faq_path, "r", encoding="utf-8") as f:
                try: faq_data = json.load(f)
                except Exception as je:
                    logger.error(f"[RAG] Failed to parse JSON file {faq_path}: {je}")
                    return None

            total_items = len(faq_data)
            logger.info(f"[RAG] Total items loaded from JSON: {total_items} | cold_start: {is_cold_start} | existing_hashes: {len(old_hashes)}")

            if total_items == 0:
                logger.warning(f"[RAG] Source file {faq_path} IS EMPTY! Aborting build.")
                if os.path.exists(chroma_dir):
                    try: return _create_chroma_client(chroma_dir)
                    except: return None
                return None

            new_docs      = []
            new_hashes    = {}
            skipped_count = 0

            for faq in faq_data:
                topic       = force_string(faq.get("Topic"))
                explanation = force_string(faq.get("Explanation"))
                if not explanation.strip():
                    continue
                item_key = _compute_item_key(topic.strip(), explanation.strip())
                new_hashes[item_key] = item_key
                if item_key in old_hashes:
                    skipped_count += 1
                    continue
                new_docs.append(
                    Document(
                        page_content=f"Pertanyaan: {topic.strip()}\nJawaban: {explanation.strip()}",
                        metadata={"Explanation": explanation.strip(), "Topic": topic.strip(), "item_key": item_key}
                    )
                )

            del faq_data
            gc.collect()

            changed_count = len(new_docs)
            deleted_keys  = set(old_hashes.keys()) - set(new_hashes.keys())

            logger.info(f"[RAG] Incremental diff | total={total_items} | changed/new={changed_count} | skipped={skipped_count} | deleted={len(deleted_keys)}")

            if is_cold_start:
                try:
                    if os.path.exists(chroma_dir):
                        shutil.rmtree(chroma_dir, ignore_errors=True)
                        time.sleep(0.3)
                except Exception as exc: logger.warning(f"[RAG] Cleanup failed: {exc}")
                os.makedirs(chroma_dir, exist_ok=True)

            vector_store_ref: list[Optional[Chroma]] = [None]

            if not is_cold_start and os.path.exists(chroma_dir):
                try:
                    vector_store_ref[0] = _create_chroma_client(chroma_dir)
                    logger.info("[RAG] Loaded existing Chroma for incremental update")
                except Exception as exc:
                    logger.warning(f"[RAG] Gagal load existing Chroma ({exc}), fallback ke full rebuild")
                    shutil.rmtree(chroma_dir, ignore_errors=True)
                    os.makedirs(chroma_dir, exist_ok=True)
                    vector_store_ref[0] = None
                    logger.info("[RAG] Full rebuild fallback — re-reading JSON from disk")
                    try:
                        with open(faq_path, "r", encoding="utf-8") as f:
                            fallback_data = json.load(f)
                        new_docs   = []
                        new_hashes = {}
                        for faq in fallback_data:
                            topic       = force_string(faq.get("Topic")).strip()
                            explanation = force_string(faq.get("Explanation")).strip()
                            if not explanation: continue
                            item_key = _compute_item_key(topic, explanation)
                            new_hashes[item_key] = item_key
                            new_docs.append(Document(
                                page_content=f"Pertanyaan: {topic}\nJawaban: {explanation}",
                                metadata={"Explanation": explanation, "Topic": topic, "item_key": item_key}
                            ))
                        del fallback_data
                        gc.collect()
                    except Exception as fb_exc:
                        logger.error(f"[RAG] Full rebuild fallback also failed: {fb_exc}")
                        new_docs = []

            try:
                if new_docs:
                    total_batches = math.ceil(len(new_docs) / BATCH_SIZE)
                    for batch_idx in range(total_batches):
                        start      = batch_idx * BATCH_SIZE
                        batch_docs = new_docs[start : start + BATCH_SIZE]
                        batch_num  = batch_idx + 1
                        _embed_batch_with_retry(
                            batch_docs=batch_docs, batch_num=batch_num,
                            chroma_dir=chroma_dir, vector_store_ref=vector_store_ref
                        )
                        del batch_docs
                        gc.collect()
                else:
                    if vector_store_ref[0] is None and os.path.exists(chroma_dir):
                        vector_store_ref[0] = _create_chroma_client(chroma_dir)

                if deleted_keys and vector_store_ref[0] is not None:
                    logger.info(f"[RAG] Menghapus {len(deleted_keys)} item usang dari Chroma")
                    try:
                        collection    = vector_store_ref[0]._collection
                        results       = collection.get(where={"item_key": {"$in": list(deleted_keys)}})
                        ids_to_delete = results.get("ids", [])
                        if ids_to_delete:
                            collection.delete(ids=ids_to_delete)
                            logger.info(f"[RAG] Deleted {len(ids_to_delete)} vectors sukses.")
                    except Exception as exc: logger.warning(f"[RAG] Gagal hapus item usang ({exc})")

                _save_item_hashes(item_hash_path, new_hashes)
                logger.info(f"[RAG] Item hashes saved: {len(new_hashes)} items")

                faq_hash = calculate_faq_hash(faq_path)
                if faq_hash:
                    with open(hash_file, "w") as f: f.write(faq_hash)
                    logger.info(f"[RAG] Build complete. Hash: {faq_hash} → {hash_file}")

                if vector_store_ref[0] is None and os.path.exists(chroma_dir):
                    vector_store_ref[0] = _create_chroma_client(chroma_dir)

                log_memory(f"AFTER BUILD {brand_id}")
                return vector_store_ref[0]
            except Exception as e:
                logger.exception(f"[RAG] build_vector_store INTERNAL CRASH: {e}")
                return None

# ===============================
# LOAD VECTOR STORE
# ===============================
def load_vector_store(chroma_dir: str, faq_path: str, hash_file: str, brand_id: str, knowledge_type: str):
    lock_key = f"{brand_id}_{knowledge_type}"
    try:
        vs = _cache_get(knowledge_type, brand_id)
        if vs is not None:
            logger.info(f"[RAG] Cache hit (LRU): {brand_id} ({knowledge_type})")
            return vs

        current_hash = calculate_faq_hash(faq_path)
        stored_hash  = _read_hash_file(hash_file)

        logger.info(f"[RAG_HASH] brand={brand_id} | type={knowledge_type} | current={current_hash} | stored={stored_hash} | chroma_exists={os.path.exists(chroma_dir)}")

        if current_hash and stored_hash == current_hash and os.path.exists(chroma_dir):
            logger.info(f"[RAG] Hash match ➔ load disk: {brand_id} ({knowledge_type})")
            try:
                vs = _create_chroma_client(chroma_dir)
            except Exception as exc:
                logger.warning(f"[RAG] Load dari disk FAILED ({exc}), akan rebuild: {brand_id}", exc_info=True)
                vs = None

            if vs is not None:
                _cache_set(knowledge_type, brand_id, vs)
                return _cache_get(knowledge_type, brand_id) or vs

        brand_lock = _get_brand_lock(lock_key)
        with brand_lock:
            vs = _cache_get(knowledge_type, brand_id)
            if vs is not None:
                logger.info(f"[RAG] Cache hit after brand_lock: {brand_id} ({knowledge_type})")
                return vs

            logger.warning(f"[RAG] Rebuilding (incremental): {brand_id} ({knowledge_type})")
            new_vs = build_vector_store(chroma_dir, faq_path, hash_file)
            if new_vs is not None:
                _cache_set(knowledge_type, brand_id, new_vs)
            return new_vs

    except Exception:
        logger.exception(f"[RAG] load_vector_store UNHANDLED EXCEPTION: {brand_id}")
        return None

# ===============================
# INVALIDATE CACHE
# ===============================
def invalidate_brand_cache(brand_id: str, knowledge_type: Optional[str] = None):
    types = [knowledge_type] if knowledge_type else list(VECTOR_STORE.keys())
    with CACHE_LOCK:
        for kt in types:
            entry = VECTOR_STORE[kt].pop(brand_id, None)
            if entry is not None:
                vs, _ = entry
                _safe_delete_chroma(vs, f"INVALIDATE {brand_id} ({kt})")

# ===============================
# PK PRODUCT NAMES (untuk anchor-product detection dari caption/comment)
# ===============================
_pk_product_names_cache = {}
_pk_product_names_lock  = threading.Lock()

def invalidate_pk_product_names_cache(brand_id: Optional[str] = None):
    with _pk_product_names_lock:
        if brand_id:
            _pk_product_names_cache.pop(brand_id, None)
        else:
            _pk_product_names_cache.clear()

def get_pk_product_names(brand_id: str) -> list:
    with _pk_product_names_lock:
        if brand_id in _pk_product_names_cache:
            return _pk_product_names_cache[brand_id]
    try:
        _, json_path, _ = get_paths(brand_id, "pk")
        if not os.path.exists(json_path):
            return []
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        names = []
        seen  = set()
        for item in data:
            topic = force_string(item.get("Topic")).strip()
            if topic and topic not in seen:
                seen.add(topic)
                names.append(topic)

        with _pk_product_names_lock:
            _pk_product_names_cache[brand_id] = names
        return names
    except Exception:
        logger.warning(f"[RAG] get_pk_product_names failed: brand={brand_id}", exc_info=True)
        return []


# ===============================
# FAQ PRODUCT TAGS (deteksi produk dari ISI Explanation, bukan Topic)
# ===============================
_faq_product_tags_cache = {}
_faq_product_tags_lock  = threading.Lock()

def get_faq_product_tags(brand_id: str) -> dict:
    """
    Beda dengan PK, field "Topic" di FAQ berisi PERTANYAAN, bukan nama
    produk -- jadi tidak bisa langsung dicocokkan seperti PK. Sebagai
    gantinya, cek ISI JAWABAN (field "Explanation") tiap FAQ item terhadap
    daftar nama produk brand ini (dari get_pk_product_names()). Kalau
    Explanation menyebut nama produk tertentu secara eksplisit, FAQ itu
    di-tag milik produk tersebut.

    Return dict: {item_key: [daftar_nama_produk_yang_disebut]}.
    FAQ yang Explanation-nya TIDAK menyebut produk manapun (mis. edukasi
    umum "apa itu asam folat") tidak masuk dict ini sama sekali --
    caller WAJIB menganggap FAQ semacam itu sebagai "universal" (boleh
    muncul untuk produk apapun, tidak diblok oleh anchor filter).

    Di-cache per brand_id (in-memory). Panggil
    invalidate_faq_product_tags_cache(brand_id) setelah FAQ JSON di-update
    (lihat faq_sync.py) supaya tag lama tidak nyangkut.
    """
    with _faq_product_tags_lock:
        if brand_id in _faq_product_tags_cache:
            return _faq_product_tags_cache[brand_id]

    try:
        product_names = get_pk_product_names(brand_id)
        if not product_names:
            result = {}
            with _faq_product_tags_lock:
                _faq_product_tags_cache[brand_id] = result
            return result

        _, faq_json_path, _ = get_paths(brand_id, "faq")
        if not os.path.exists(faq_json_path):
            return {}

        with open(faq_json_path, "r", encoding="utf-8") as f:
            faq_data = json.load(f)

        tags = {}
        for item in faq_data:
            topic       = force_string(item.get("Topic")).strip()
            explanation = force_string(item.get("Explanation")).strip()
            if not explanation:
                continue
            item_key = _compute_item_key(topic, explanation)

            explanation_lower = explanation.lower()
            matched = []
            for name in product_names:
                name_clean = force_string(name).strip()
                if not name_clean:
                    continue
                pattern = r"\b" + re.escape(name_clean.lower()) + r"\b"
                if re.search(pattern, explanation_lower):
                    matched.append(name_clean)

            if matched:
                tags[item_key] = matched

        with _faq_product_tags_lock:
            _faq_product_tags_cache[brand_id] = tags

        logger.info(f"[RAG_FAQ_TAGS] brand={brand_id} | tagged={len(tags)} FAQ items dengan produk spesifik")
        return tags

    except Exception:
        logger.warning(f"[RAG] get_faq_product_tags failed: brand={brand_id}", exc_info=True)
        return {}


def invalidate_faq_product_tags_cache(brand_id: Optional[str] = None):
    """
    Panggil ini dari faq_sync.py setelah faq.json di-update, supaya tag basi
    (dihitung dari isi FAQ yang belum ter-update) tidak nyangkut di cache.
    brand_id=None -> clear semua brand.
    """
    with _faq_product_tags_lock:
        if brand_id:
            _faq_product_tags_cache.pop(brand_id, None)
        else:
            _faq_product_tags_cache.clear()


# ===============================
# RESOLUSI STATUS PRODUK PER ITEM HASIL RETRIEVAL
# ===============================
def _resolve_topic_product_status(topic: str, product_status: Optional[dict]):
    """
    Tentukan status produk dari TOPIK hasil retrieval, BUKAN dari teks komentar.

    Kenapa topik: embedding sudah menormalkan salah tulis customer ke nama SKU
    resmi. Komentar "min harga brand_3 almon soya berapa?" mengembalikan topik
    "Berapa Harga brand_3 Mommy Almond Soya?" -- jadi toleransi typo didapat
    GRATIS dari retrieval yang memang sudah berjalan: tanpa fuzzy matching,
    tanpa call tambahan, tanpa nama produk di-hardcode.

    product_status dioper dari caller (comment_service.py) supaya modul ini
    TIDAK perlu import product_catalog_service -- menghindari import silang.
    Bentuknya:
        {
          "tokenize":     callable(str) -> set[str],
          "discontinued": [(nama_sku, frozenset(token)), ...],
          "active":       [(nama_sku, frozenset(token)), ...],
        }
    product_status=None -> fungsi ini jadi no-op ("unknown"), perilaku lama.

    Return (status, nama_sku):
      ("discontinued", nama) -> topik milik SKU yang sudah tidak diproduksi
      ("active", nama)       -> topik milik SKU yang masih aktif
      ("unknown", "")        -> tidak bisa dipastikan, jangan diapa-apakan

    ATURAN ANTI-GENERALISASI: kalau ada SKU AKTIF yang tokennya mencakup token
    SKU discontinued (artinya identik atau lebih spesifik), topik itu TIDAK
    dinyatakan discontinued. Ini yang mencegah satu varian discontinued menutup
    seluruh keluarga produk yang sebagian variannya masih aktif.
    """
    if not product_status or not topic:
        return ("unknown", "")

    tokenize = product_status.get("tokenize")
    if not callable(tokenize):
        return ("unknown", "")

    try:
        topic_tokens = tokenize(topic)
    except Exception:
        # Fail-open: kegagalan tokenisasi TIDAK boleh menjatuhkan retrieval.
        logger.warning(
            f"[RAG_STATUS_TOKENIZE_FAILED] topic={str(topic)[:120]!r}", exc_info=True
        )
        return ("unknown", "")

    if not topic_tokens:
        return ("unknown", "")

    active_entries = product_status.get("active") or []
    disc_entries = product_status.get("discontinued") or []
    # "identity" = SKU yang diketahui ADA (baris BQ '0' DAN '1'). Ini bukan
    # sinyal aktif; dipakai hanya sebagai pembanding kespesifikan.
    identity_entries = product_status.get("identity") or []
    pool_entries = identity_entries or active_entries

    disc_idents = {tokens for _n, tokens in disc_entries if tokens}
    active_idents = {tokens for _n, tokens in active_entries if tokens}

    # SATU kompetisi untuk semua kandidat: yang PALING SPESIFIK menentukan
    # status. Aturan lama ("buang kalau ada SKU aktif yang superset") dihapus
    # karena token-superset bukan hierarki produk -- 'MOMMY UHT ALMOND SOYA'
    # adalah lini sebelah, bukan turunan 'MOMMY ALMOND SOYA', sehingga aturan
    # itu justru membatalkan status mati yang benar.
    candidates = [
        (len(tokens), tokens, name)
        for name, tokens in (list(disc_entries) + list(pool_entries))
        if tokens and tokens.issubset(topic_tokens)
    ]
    if not candidates:
        return ("unknown", "")

    best_n = max(item[0] for item in candidates)
    best = [item for item in candidates if item[0] == best_n]
    winner_tokens = best[0][1]
    winner_name = sorted({item[2] for item in best}, key=lambda s: s.casefold())[0]

    # Ukuran yang disebut di TOPIK dan cocok dengan SKU pemenang menandakan
    # topik itu spesifik (mis. "... Almond Soya 200gr"), bukan topik tingkat
    # lini -- pagar ambiguitas tidak boleh menahannya. Fungsi ukurannya
    # dititipkan lewat paket status, sama seperti tokenize, supaya aturannya
    # tidak diduplikasi di file ini dan menyimpang diam-diam.
    sizes_fn = product_status.get("sizes")
    size_pinned = False
    if callable(sizes_fn):
        try:
            # `sizes` berasal dari callback lintas-modul, sehingga Pylance
            # hanya dapat menyimpulkan `object`; kontrak callback di atas
            # menjamin koleksi ukuran.
            topic_sizes = cast(set[Any], sizes_fn(topic) or set())
            winner_sizes = cast(set[Any], sizes_fn(winner_name) or set())
            size_pinned = bool(topic_sizes & winner_sizes)
        except Exception:
            size_pinned = False

    if not size_pinned:
        # Topik tingkat lini yang masih punya turunan berbeda status: jangan
        # memutuskan apa pun, biarkan item retrieval lewat apa adanya.
        descendant_states = {
            tokens in disc_idents
            for _name, tokens in pool_entries
            if tokens and tokens > winner_tokens
        }
        if len(descendant_states) > 1:
            return ("unknown", "")

    if winner_tokens in disc_idents:
        return ("discontinued", winner_name)
    # Hanya bukti PK/KMS/catatan manual yang boleh menyatakan AKTIF.
    # Kecocokan dari "identity" saja (asalnya BQ bolaktif='1') TIDAK cukup.
    if winner_tokens in active_idents:
        return ("active", winner_name)
    return ("unknown", "")


def search_knowledge(user_query: str, brand_id: str, knowledge_type: str, product_filter: Optional[list] = None,
                      questions: Optional[list] = None, query_embeddings: Optional[dict] = None,
                      product_status: Optional[dict] = None):
    """
    product_filter semantik BERBEDA antara PK dan FAQ:

    PK:
      - None        -> tidak difilter (search semua koleksi PK, backward compatible)
      - []           -> SENGAJA diblok total, return cant_answer TANPA search
                        (dipakai saat tidak ada anchor produk sama sekali --
                        user tidak sebut produk, caption juga tidak)
      - [nama, ...]  -> difilter ketat via metadata Chroma (where Topic in ...)

    FAQ:
      - None atau [] -> TIDAK difilter (semua FAQ, termasuk yang universal/
                        edukasi umum, tetap boleh muncul -- FAQ tidak diblok
                        total seperti PK karena banyak kontennya generik)
      - [nama, ...]  -> FAQ yang SUDAH TER-TAG (lewat get_faq_product_tags)
                        ke produk LAIN di luar list ini akan dibuang. FAQ
                        yang tidak ter-tag ke produk manapun tetap lolos.
    """
    vs = None
    try:
        # PK: [] eksplisit -> blok total sebelum load vector store apapun.
        if knowledge_type == "pk" and product_filter == []:
            logger.info(
                f"[RAG_PK_BLOCKED] brand={brand_id} | "
                f"no anchor product -- PK retrieval skipped entirely"
            )
            return ("cant_answer", 0.0, [], "no_data", _empty_qualification("none"))

        chroma_dir, json_path, hash_file = get_paths(brand_id, knowledge_type)
        vs = load_vector_store(chroma_dir, json_path, hash_file, brand_id, knowledge_type)

        if vs is None:
            logger.error(f"[RAG] {knowledge_type.upper()} vector store None: brand={brand_id} | query={user_query[:150]}")
            return ("cant_answer", 0.0, [], "no_data", _empty_qualification("none"))

        apply_pk_filter  = bool(product_filter) and knowledge_type == "pk"
        apply_faq_filter = bool(product_filter) and knowledge_type == "faq"
        allowed_products = product_filter or []
        faq_tags = get_faq_product_tags(brand_id) if apply_faq_filter else {}

        chroma_where = {"Topic": {"$in": product_filter}} if apply_pk_filter else None

        logger.info(
            f"[RAG_SEARCH_START] type={knowledge_type} | brand={brand_id} | "
            f"raw_query={user_query[:300]} | match_floor={RAG_MATCH_FLOOR} | "
            f"threshold={RAG_CONFIDENCE_THRESHOLD} | "
            f"product_filter={product_filter if (apply_pk_filter or apply_faq_filter) else None}"
        )

        if questions is None:
            questions = split_questions(user_query)
            questions = [force_string(q).strip() for q in questions if force_string(q).strip()]
        query_embeddings = query_embeddings or {}

        if not questions:
            return ("cant_answer", 0.0, [], "no_data", _empty_qualification("none"))

        collected  = []
        best_score = float("inf")
        debug_info = []
        best_near_miss = None
        # jejak gerbang status produk -- dipakai caller untuk menyusun
        # balasan (konfirmasi discontinued + tawarkan varian aktif) tanpa perlu
        # menebak ulang dari teks komentar.
        dropped_discontinued = []
        promoted_active      = []
        had_any_raw_hits   = False
        filtered_low_conf  = 0
        filtered_no_match  = 0
        filtered_off_topic = 0

        for q in questions:
            try:
                q_vector = query_embeddings.get(q)
                if q_vector is not None:
                    # sudah di-embed sekali di search_context(), reuse -- skip embed API call
                    if chroma_where is not None:
                        results = vs.similarity_search_by_vector_with_relevance_scores(q_vector, k=TOP_K, filter=cast(Any, chroma_where))
                    else:
                        results = vs.similarity_search_by_vector_with_relevance_scores(q_vector, k=TOP_K)
                else:
                    # fallback lama -- embed sendiri di sini (backward compat kalau
                    # dipanggil tanpa query_embeddings, atau embed precompute gagal)
                    if chroma_where is not None:
                        results = vs.similarity_search_with_score(q, k=TOP_K, filter=cast(Any, chroma_where))
                    else:
                        results = vs.similarity_search_with_score(q, k=TOP_K)
                logger.info(f"[RAG_VECTOR_RESULT] type={knowledge_type} | question={q[:150]} | raw_hits={len(results)}")

                added = 0
                # per-pertanyaan. Promosi pengganti hanya boleh berlaku
                # untuk pertanyaan yang memang kehilangan kandidat karena SKU-nya
                # discontinued -- bukan melonggarkan ambang secara global.
                q_dropped_disc = False
                for doc, score in results:
                    if added >= PER_QUESTION_CONTEXT: break
                    metadata  = getattr(doc, "metadata", {}) or {}
                    raw_ans   = metadata.get("Explanation", "")
                    ans       = force_string(raw_ans).strip()
                    if not ans: continue

                    # Defense-in-depth PK: kalau karena alasan apapun Chroma
                    # metadata filter tidak ter-apply, tetap buang hasil yang
                    # topic-nya di luar product_filter.
                    if apply_pk_filter and metadata.get("Topic") not in allowed_products:
                        filtered_off_topic += 1
                        logger.info(
                            f"[RAG_FILTERED_OFF_TOPIC] type={knowledge_type} | question={q[:150]} | "
                            f"topic={metadata.get('Topic','')} | allowed={product_filter}"
                        )
                        continue

                    # FAQ tag-based filter: kalau FAQ ini SUDAH ter-tag ke
                    # produk tertentu dan produk itu TIDAK ada di
                    # product_filter (anchor saat ini), buang. FAQ yang
                    # tidak ter-tag sama sekali (universal) tetap lolos.
                    if apply_faq_filter:
                        item_key = metadata.get("item_key")
                        faq_tag  = faq_tags.get(item_key)
                        if faq_tag and not any(p in allowed_products for p in faq_tag):
                            filtered_off_topic += 1
                            logger.info(
                                f"[RAG_FILTERED_OFF_TOPIC] type=faq | question={q[:150]} | "
                                f"faq_tag={faq_tag} | allowed={product_filter} | topic={metadata.get('Topic','')}"
                            )
                            continue

                    item_confidence = round(math.exp(-score), 4)

                    if item_confidence < RAG_MATCH_FLOOR:
                        filtered_no_match += 1
                        continue

                    had_any_raw_hits = True

                    # ===============================
                    # log SEMUA kandidat yang lolos MATCH_FLOOR ke
                    # logger "rag_score" -- terlepas dia lolos
                    # RAG_CONFIDENCE_THRESHOLD atau tidak. Item di bawah
                    # MATCH_FLOOR sengaja TIDAK di-log (noise, sudah dibuang
                    # di atas)
                    # ===============================
                    RAG_SCORE_LOGGER.info(
                        f"comment_id={_current_rag_score_comment_id()} | "
                        f"brand={brand_id} | type={knowledge_type} | "
                        f"question={q[:150]} | topic={metadata.get('Topic','')} | "
                        f"raw_score={score:.4f} | confidence={item_confidence} | "
                        f"threshold={RAG_CONFIDENCE_THRESHOLD} | "
                        f"passed_threshold={item_confidence >= RAG_CONFIDENCE_THRESHOLD}"
                    )

                    # ===============================
                    # GERBANG STATUS PRODUK (deterministik, tanpa call baru)
                    # Dijalankan SEBELUM gerbang threshold, supaya item milik SKU
                    # discontinued TIDAK PERNAH bisa jadi konteks -- berapa pun skor
                    # kemiripannya. Kasus nyata yang ditutup: FAQ "Berapa Harga
                    # brand_3 Mommy Almond Soya?" lolos dengan confidence 0.9049
                    # lalu harganya dikutip, padahal SKU itu sudah discontinued.
                    # Skor kemiripan BUKAN kebenaran status produk.
                    # ===============================
                    topic_raw = force_string(metadata.get("Topic", "")).strip()
                    topic_status, topic_sku = _resolve_topic_product_status(
                        topic_raw, product_status
                    )

                    if topic_status == "discontinued":
                        q_dropped_disc = True
                        if topic_sku and topic_sku not in dropped_discontinued:
                            dropped_discontinued.append(topic_sku)
                        logger.info(
                            f"[RAG_DROP_DISCONTINUED] type={knowledge_type} | "
                            f"question={q[:150]} | topic={topic_raw} | sku={topic_sku} | "
                            f"confidence={item_confidence} -- item dibuang, status SKU "
                            f"menang atas skor kemiripan"
                        )
                        continue

                    # Promosi pengganti: HANYA kalau pada pertanyaan yang SAMA tadi
                    # ada item discontinued yang dibuang, DAN item ini milik SKU yang
                    # memang aktif. Di luar dua kondisi itu, ambang tidak bergeser
                    # sedikit pun. Tetap dijaga tidak pernah turun di bawah
                    # RAG_MATCH_FLOOR.
                    effective_threshold = RAG_CONFIDENCE_THRESHOLD
                    is_substitute = False
                    if q_dropped_disc and topic_status == "active":
                        effective_threshold = max(
                            RAG_MATCH_FLOOR,
                            RAG_CONFIDENCE_THRESHOLD - RAG_STATUS_SUB_TOLERANCE,
                        )
                        is_substitute = item_confidence < RAG_CONFIDENCE_THRESHOLD

                    if item_confidence < effective_threshold:
                        filtered_low_conf += 1
                        logger.info(
                            f"[RAG_FILTERED_LOW_CONF] type={knowledge_type} | question={q[:150]} | "
                            f"score={score:.4f} | confidence={item_confidence} | "
                            f"threshold={effective_threshold} | topic={metadata.get('Topic','')}"
                        )
                        if best_near_miss is None or item_confidence > best_near_miss["confidence"]:
                            best_near_miss = {
                                "topic": metadata.get("Topic", ""),
                                "explanation": safe_remove_greeting(ans, brand_id),
                                "confidence": item_confidence,
                            }
                        continue

                    ans_clean = safe_remove_greeting(ans, brand_id)
                    if not ans_clean:
                        logger.warning(
                            f"[RAG_EMPTY_AFTER_GREETING_STRIP] type={knowledge_type} | "
                            f"question={q[:150]} | topic={metadata.get('Topic','')} | "
                            f"raw_answer_len={len(ans)} -- ans_clean kosong setelah "
                            f"remove_greeting, item di-skip"
                        )
                        continue
                    if ans_clean in collected: continue

                    logger.info(
                        f"[RAG_MATCH] type={knowledge_type} | question={q[:300]} | "
                        f"score={score:.4f} | confidence={item_confidence} | topic={metadata.get('Topic','')}"
                    )
                    if is_substitute and topic_sku and topic_sku not in promoted_active:
                        promoted_active.append(topic_sku)
                        logger.info(
                            f"[RAG_PROMOTE_ACTIVE] type={knowledge_type} | question={q[:150]} | "
                            f"topic={topic_raw} | sku={topic_sku} | confidence={item_confidence} | "
                            f"ambang_dilonggarkan_ke={effective_threshold} -- dipakai sebagai "
                            f"pengganti SKU discontinued yang dibuang: {dropped_discontinued}"
                        )

                    collected.append(ans_clean)
                    debug_info.append({
                        "question": q, "answer": ans_clean,
                        "score": score, "confidence": item_confidence, "rank": added + 1,
                        "topic": metadata.get("Topic")
                    })
                    best_score = min(best_score, score)
                    added += 1
            except Exception:
                logger.warning(f"[RAG] similarity_search error | type={knowledge_type}", exc_info=True)
            if len(collected) >= MAX_CONTEXT: break

        if not collected:
            if had_any_raw_hits:
                status = "below_threshold"
                logger.warning(
                    f"[RAG_BELOW_THRESHOLD] type={knowledge_type} | query={user_query[:300]} | "
                    f"filtered_out={filtered_low_conf} | threshold={RAG_CONFIDENCE_THRESHOLD}"
                )
                qualification = _empty_qualification("low")
                qualification["near_match"] = best_near_miss
            else:
                status = "no_data"
                logger.warning(
                    f"[RAG_EMPTY_RESULT] type={knowledge_type} | query={user_query[:300]} | "
                    f"filtered_no_match={filtered_no_match} | match_floor={RAG_MATCH_FLOOR}"
                )
                qualification = _empty_qualification("none")
            # jejak gerbang status tetap diteruskan walau tidak ada konteks
            # yang lolos -- caller butuh tahu bahwa yang dibuang itu SKU discontinued
            # (bukan sekadar "tidak ada data"), supaya balasannya bisa mengonfirmasi
            # status alih-alih diam atau jatuh ke fallback generik.
            qualification["discontinued_topics"] = list(dropped_discontinued)
            qualification["substituted_active"]  = list(promoted_active)
            qualification["status_substituted"]  = bool(promoted_active)
            return ("cant_answer", 0.0, [], status, qualification)

        # Pilih bergiliran per pertanyaan, supaya komentar berisi >1 pertanyaan tetap mendapat
        # konteks untuk SETIAP pertanyaan (bukan semua slot habis untuk pertanyaan pertama).
        if RAG_PROMPT_MAX_ITEMS > 0 and len(debug_info) > RAG_PROMPT_MAX_ITEMS:
            _by_q = {}
            for _it in debug_info:
                _by_q.setdefault(_it["question"], []).append(_it)
            _queues = list(_by_q.values())
            _picked = []
            _limit = max(RAG_PROMPT_MAX_ITEMS, len(_queues))
            while len(_picked) < _limit and any(_queues):
                for _qq in _queues:
                    if _qq and len(_picked) < _limit:
                        _picked.append(_qq.pop(0))
            _prompt_items = [d for d in debug_info if any(d is x for x in _picked)]
        else:
            _prompt_items = debug_info
        structured  = [
            f"[Q]: {i['question']}\n[A]: "
            + (i["answer"] if RAG_PROMPT_ITEM_MAX_CHARS <= 0 or len(i["answer"]) <= RAG_PROMPT_ITEM_MAX_CHARS
               else i["answer"][:RAG_PROMPT_ITEM_MAX_CHARS].rsplit(" ", 1)[0] + " ...")
            for i in _prompt_items
        ]
        final_score = round(math.exp(-best_score), 4) if best_score != float("inf") else 0.0

        qualification = _qualify_confidence(debug_info, final_score, RAG_CONFIDENCE_THRESHOLD)

        # dititipkan di dict `qualification`, BUKAN sebagai elemen tuple baru.
        # search_knowledge() di-unpack jadi TEPAT 5 nilai di search_context(), dan
        # proyek ini pernah kena "ValueError: too many values to unpack" -- menambah
        # key ke dict aman, menambah elemen tuple tidak.
        qualification["discontinued_topics"] = list(dropped_discontinued)
        qualification["substituted_active"]  = list(promoted_active)
        qualification["status_substituted"]  = bool(promoted_active)

        logger.info(
            f"[RAG_QUALIFIED] type={knowledge_type} | raw={final_score} | "
            f"qualified={qualification['qualified_confidence']} | "
            f"support_count={qualification['support_count']} | "
            f"margin={qualification['margin']} | quality={qualification['quality']}"
        )

        status = "ok"
        if qualification["quality"] == "low":
            status = "below_threshold"
            best_item = max(debug_info, key=lambda d: d["confidence"]) if debug_info else None
            if best_item:
                qualification["near_match"] = {
                    "topic": best_item.get("topic", ""),
                    "explanation": best_item.get("answer", ""),
                    "confidence": best_item.get("confidence"),
                }
            logger.info(
                f"[RAG_DOWNGRADE] type={knowledge_type} | status ok->below_threshold "
                f"karena quality=low | raw={qualification['raw_confidence']} | "
                f"qualified={qualification['qualified_confidence']} | "
                f"margin={qualification['margin']} | "
                f"support_count={qualification['support_count']} | "
                f"query={user_query[:300]}"
            )

        return ("\n\n".join(structured), final_score, debug_info, status, qualification)

    finally:
        pass

# ===============================
# SEARCH CONTEXT — Entry Point Utama
# ===============================
def search_context(user_query: str, parent_comment_id=None, brand_id: Optional[str] = None,
                    pk_product_filter: Optional[list] = None, enrich_enabled: bool = True,
                    product_status: Optional[dict] = None):
    """
    product_status: opsional, dioper oleh caller (comment_service.py) dari hasil
    run_product_guard(). Isinya daftar token nama SKU discontinued & aktif plus
    fungsi tokenizer-nya -- lihat docstring _resolve_topic_product_status().
    Dipakai untuk membuang item retrieval yang topiknya milik SKU discontinued,
    lalu mempromosikan item milik SKU aktif sebagai penggantinya DARI KANDIDAT
    YANG SUDAH ADA (tanpa retrieval/embedding tambahan).
    product_status=None -> seluruh gerbang status mati, perilaku lama persis.

    pk_product_filter: opsional, diisi oleh caller (comment_service.py)
    berdasarkan produk yang terdeteksi di komentar user atau caption
    postingan (anchor product). Diteruskan ke search_knowledge() untuk
    PK (filter ketat, termasuk blok total kalau []) dan FAQ (filter tag,
    [] tidak memblokir apa-apa untuk FAQ -- lihat docstring search_knowledge).

    enrich_enabled: default True (behavior lama, tidak berubah). Caller boleh
    set False kalau komentar SUDAH diklasifikasikan (oleh classify stage yang
    memang sudah jalan sebelum ini, TANPA call tambahan) sebagai kategori
    tanpa sinyal produk sama sekali (lihat UNIVERSAL_CLASSIFIER_RULES Poin 3:
    "SHARING"/"LAIN-LAIN"/"UCAPAN TERIMA KASIH"). Root cause yang ditutup:
    _enrich_query_for_embedding() menambahkan nama brand/produk ke query apa
    pun sebelum di-embed -- ini benar untuk pertanyaan produk casual (mis.
    "kandungan gulanya berapa"), tapi salah untuk komentar yang classify
    SUDAH menilai tidak ada sinyal produk (mis. sapaan/ucapan/basa-basi
    berapa pun panjangnya, tanpa perlu daftar kata) -- enrichment bisa bikin
    komentar semacam itu ke-embed mirip FAQ produk padahal isinya bukan
    pertanyaan produk. Caranya reuse switch brand_id=None yang SUDAH ada di
    _embed_questions_once (dirancang untuk backward-compat/skip-enrichment),
    bukan logic baru -- kalau enrich_enabled=False, embedding tetap jalan
    seperti biasa (bukan di-skip), cuma teksnya tidak ditambah nama brand.
    """
    if brand_id is None: raise ValueError("[RAG] brand_id missing")
    user_query = force_string(user_query).strip()
    if not user_query:
        return {
            "faq_context": "cant_answer", "faq_confidence": 0.0, "faq_status": "no_data",
            "pk_context":  "cant_answer", "pk_confidence":  0.0, "pk_status":  "no_data",
            "confidence":  0.0, "status": "no_data",
            "qualified_confidence":     0.0,
            "confidence_quality":       "none",
            "confidence_support_count": 0,
            "reply_status": "fallback",
            "faq_near_match": None,
            "pk_near_match":  None,
            "discontinued_topics": [],
            "substituted_active":  [],
            "status_substituted":  False,
        }

    # FAQ: [] tidak memblokir apapun -- teruskan sebagai None supaya FAQ
    # universal tetap boleh muncul saat memang tidak ada anchor produk.
    faq_product_filter = pk_product_filter if pk_product_filter else None

    questions = split_questions(user_query)
    questions = [force_string(q).strip() for q in questions if force_string(q).strip()]
    # pk_product_filter dipakai sebagai hint nama produk anchor kalau ada
    # (lebih spesifik dari brand_id, mis. "brand_6 PROTEIN BAR"); kalau tidak
    # ada anchor, fallback ke nama brand saja. Lihat docstring
    # _enrich_query_for_embedding -- tidak menyentuh threshold.
    query_embeddings = _embed_questions_once(
        questions, brand_id=(brand_id if enrich_enabled else None), product_filter=pk_product_filter
    ) if questions else {}

    faq_context, faq_conf, faq_debug, faq_status, faq_qual = search_knowledge(
        user_query, brand_id, "faq", product_filter=faq_product_filter,
        questions=questions, query_embeddings=query_embeddings,
        product_status=product_status
    )
    pk_context,  pk_conf,  pk_debug,  pk_status,  pk_qual  = search_knowledge(
        user_query, brand_id, "pk", product_filter=pk_product_filter,
        questions=questions, query_embeddings=query_embeddings,
        product_status=product_status
    )
    final_confidence = max(faq_conf, pk_conf)

    if "ok" in (faq_status, pk_status):
        overall_status = "ok"
    elif "below_threshold" in (faq_status, pk_status):
        overall_status = "below_threshold"
    else:
        overall_status = "no_data"

    final_qualification = faq_qual if faq_conf >= pk_conf else pk_qual
    qualified_confidence = final_qualification["qualified_confidence"]
    confidence_quality   = final_qualification["quality"]
    faq_near_match = faq_qual.get("near_match")
    pk_near_match  = pk_qual.get("near_match")

    # gabungkan jejak gerbang status dari kedua sumber (FAQ & PK).
    discontinued_topics = list(dict.fromkeys(
        (faq_qual.get("discontinued_topics") or [])
        + (pk_qual.get("discontinued_topics") or [])
    ))
    substituted_active = list(dict.fromkeys(
        (faq_qual.get("substituted_active") or [])
        + (pk_qual.get("substituted_active") or [])
    ))
    status_substituted = bool(
        faq_qual.get("status_substituted") or pk_qual.get("status_substituted")
    )

    # ambang reply_status dilonggarkan HANYA kalau konteks ini memang hasil
    # substitusi status (item SKU discontinued dibuang, digantikan item SKU aktif).
    # Tanpa ini, pengganti yang relevan tapi skornya tepat di bawah 0.85 (kasus
    # nyata: 0.8492) bikin reply_status jatuh ke fallback -- pertanyaan harga tidak
    # terjawab padahal datanya ADA dan statusnya sudah benar. Komentar biasa TIDAK
    # terpengaruh sama sekali karena status_substituted-nya False.
    reply_threshold = RAG_CONFIDENCE_THRESHOLD - (
        RAG_STATUS_SUB_TOLERANCE if status_substituted else 0.0
    )

    if (
        overall_status == "ok"
        and confidence_quality in ("medium", "high")
        and qualified_confidence >= reply_threshold
    ):
        reply_status = "rag"
    else:
        reply_status = "fallback"

    logger.info(
        f"[RAG_SELECTED_TOPICS] "
        f"faq_topics={[x.get('topic') for x in faq_debug]} | "
        f"pk_topics={[x.get('topic') for x in pk_debug]} | "
        f"faq_status={faq_status} | pk_status={pk_status} | overall_status={overall_status} | "
        f"match_floor={RAG_MATCH_FLOOR} | threshold={RAG_CONFIDENCE_THRESHOLD} | "
        f"qualified_confidence={qualified_confidence} | "
        f"confidence_quality={confidence_quality} | "
        f"confidence_support_count={final_qualification['support_count']} | "
        f"reply_status={reply_status} | "
        f"dropped_discontinued={discontinued_topics} | "
        f"substituted_active={substituted_active} | "
        f"reply_threshold={reply_threshold}"
    )
    return {
        "faq_context":    faq_context,
        "faq_confidence": faq_conf,
        "faq_status":     faq_status,
        "pk_context":     pk_context,
        "pk_confidence":  pk_conf,
        "pk_status":      pk_status,
        "confidence":     final_confidence,
        "status":         overall_status,
        "reply_status":             reply_status,
        "qualified_confidence":     qualified_confidence,
        "confidence_quality":       confidence_quality,
        "confidence_support_count": final_qualification["support_count"],
        "faq_near_match": faq_near_match,
        "pk_near_match":  pk_near_match,
        # dibaca caller untuk menyusun balasan -- konfirmasi SKU yang sudah
        # discontinued, lalu lanjut jawab pertanyaan asli untuk varian aktif di
        # `substituted_active`. Kosong = gerbang status tidak menemukan apa pun
        # (atau product_status tidak dioper), jalur normal.
        "discontinued_topics": discontinued_topics,
        "substituted_active":  substituted_active,
        "status_substituted":  status_substituted,
    }
