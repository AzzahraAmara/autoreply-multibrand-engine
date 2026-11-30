import re
import os
import unicodedata
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import google.genai as genai
import logging
import threading
import time as time_module
import random
import importlib
import gc
import json
from typing import Any, cast
from datetime import datetime, timezone, timedelta, time as dt_time
from services.rag_service import search_context, get_pk_product_names

from core.config_loader import load_brand_config, load_account_mapping, get_greeting_prefix
from services.rag_service import search_context
from services.database_service import insert_to_used_token, insert_socmed_question, extract_and_log_token_usage, comment_processing_lock
from services.utils.parse_timestamp import timestamp_to_wib, format_post_timestamp
from services.utils.text_processing import (
    split_questions,
    detect_event_caption,
    looks_like_quiz_answer,
    looks_like_sharing,
    detect_specific_praise,
    generate_praise_reply,
    detect_and_generate_praise_reply,
    extract_mentioned_usernames,
)
from services.fallback_service import handle_fallback
from core.engine_wrapper import build_thinking_config, disable_thinking_config
from services.utils.product_detection import (
    FUZZY_ALIAS_THRESHOLD,
    FUZZY_MIN_WORD_LEN,
    _detect_complaint_product,
    _detect_brand_by_alias_fuzzy,
    _get_health_phrase,
    _get_word_candidates,
    _get_brand_hierarchy,
    _get_parent_of,
    _get_children_of,
    _should_redirect,
    _resolve_product_handle,
    _is_brand_in_mapping,
    _tokenize,
)
# ── PRODUCT CATALOG GUARD ──
from services.product_catalog_service import run_product_guard
# ── UNIVERSAL BOT RULES (berlaku semua brand) ──
from core.bot_rules import UNIVERSAL_BOT_RULES_STATIC, UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER, get_static_rules, get_rules_cache_key
from core.prompt_cache_service import get_cached_content_name
from google.genai import types as genai_types

logger = logging.getLogger(__name__)
WIB = timezone(timedelta(hours=7))


def _resolve_pinned_facts(brand_config, brand_id, category, subcategory):
    """Return config pinned facts matching normalized category/subcategory."""
    rules = ((brand_config or {}).get("prompts", {}) or {}).get("pinned_facts", []) or []
    current_category = str(category or "").strip().upper()
    current_subcategory = str(subcategory or "").strip().upper()
    resolved = []

    for item in rules:
        if not isinstance(item, dict):
            continue
        expected_category = str(item.get("match_category") or "").strip().upper()
        expected_subcategory = str(item.get("match_subcategory") or "").strip().upper()
        if expected_category and expected_category != current_category:
            continue
        if expected_subcategory and expected_subcategory != current_subcategory:
            continue

        fact = str(item.get("fact") or "").strip()
        if not fact:
            continue
        try:
            fact = fact.format(brand=str(brand_id or "").upper())
        except (KeyError, IndexError, ValueError):
            logger.warning(
                "[PINNED_FACTS] placeholder invalid | brand=%s | category=%s | subcategory=%s",
                brand_id, current_category, current_subcategory,
            )
        resolved.append(fact)

    if not resolved:
        return ""
    return "\n\n[PINNED FACTS -- OVERRIDE TERTINGGI]\n" + "\n\n".join(resolved)

# ===============================
# FEATURE FLAGS
# ===============================
# ENABLE_PRODUCT_REDIRECT: kalau True, comment yang menyebut merek/produk lain secara
# EKSPLISIT akan dibalas dengan pesan redirect (arahkan ke akun lain) dan tidak lanjut
# ke RAG/jawaban AI biasa.
# Set ke False untuk MATIKAN fitur ini sepenuhnya — semua comment (apapun produk yang
# disebut) akan selalu lanjut ke flow RAG/jawaban AI normal.
ENABLE_PRODUCT_REDIRECT = False

# ===============================
# Shared session utk panggilan GET ke Instagram Graph API di file ini
# ===============================
_IG_GET_RETRY = Retry(
    total=3, connect=3, read=2, backoff_factor=0.5,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET"]),
    respect_retry_after_header=True,
)
# Pool koneksi harus >= jumlah worker reconcile (default requests cuma 10 -> koneksi dibuang-buat ulang)
_IG_POOL_MAXSIZE = int(os.getenv("IG_POOL_MAXSIZE", "64"))
_ig_session = requests.Session()
_ig_session.mount("https://", HTTPAdapter(max_retries=_IG_GET_RETRY, pool_connections=_IG_POOL_MAXSIZE, pool_maxsize=_IG_POOL_MAXSIZE))
_ig_session.mount("http://", HTTPAdapter(max_retries=_IG_GET_RETRY, pool_connections=_IG_POOL_MAXSIZE, pool_maxsize=_IG_POOL_MAXSIZE))

# Jeda sebelum POST reply (pacing). Default sama seperti sebelumnya (6-12 detik).
REPLY_DELAY_MIN = int(os.getenv("REPLY_DELAY_MIN", "6"))
REPLY_DELAY_MAX = max(REPLY_DELAY_MIN, int(os.getenv("REPLY_DELAY_MAX", "12")))

# Jeda khusus comment dari RECONCILIATION (backlog lama, ditandai field original_comment_timestamp
# yang cuma dibuat check_comment_service; webhook asli Meta tidak punya). Default 2-4 detik.
RECONCILE_REPLY_DELAY_MIN = int(os.getenv("RECONCILE_REPLY_DELAY_MIN", "2"))
RECONCILE_REPLY_DELAY_MAX = max(RECONCILE_REPLY_DELAY_MIN, int(os.getenv("RECONCILE_REPLY_DELAY_MAX", "4")))


def _reply_delay_seconds(change):
    if isinstance(change, dict) and change.get("original_comment_timestamp"):
        return random.randint(RECONCILE_REPLY_DELAY_MIN, RECONCILE_REPLY_DELAY_MAX)
    return random.randint(REPLY_DELAY_MIN, REPLY_DELAY_MAX)

# ===============================
# Cache info media (caption/username/permalink/timestamp) per media_id
# ===============================
_MEDIA_INFO_CACHE_TTL_SEC = int(os.getenv("MEDIA_INFO_CACHE_TTL_SEC", "3600"))
_media_info_cache = {}
_media_info_cache_lock = threading.Lock()


def _get_media_info_cached(media_id, access_token):
    """
    Ambil info media dengan cache in-memory per media_id (lihat penjelasan
    di atas). Return (post_dict, None) kalau sukses (dari cache ATAU fetch
    baru), (None, resp) kalau gagal -- resp = objek response asli dari
    requests, supaya caller tetap bisa baca status_code/text seperti pola
    penanganan error yang sudah ada sebelumnya.
    """
    now = time_module.monotonic()
    with _media_info_cache_lock:
        cached = _media_info_cache.get(media_id)
        if cached and (now - cached[1]) < _MEDIA_INFO_CACHE_TTL_SEC:
            return cached[0], None

    resp = _ig_session.get(
        f"https://graph.instagram.com/{media_id}",
        params={"fields": "caption,username,permalink,timestamp", "access_token": access_token},
        timeout=30
    )
    if resp.status_code != 200:
        return None, resp

    post = resp.json()
    with _media_info_cache_lock:
        _media_info_cache[media_id] = (post, now)
    return post, None

# ===============================
# GLOBAL CACHE & LOCKS
# ===============================
_my_username_cache = {}
_my_username_lock  = threading.Lock()
_my_ig_id_cache = {}

replied_comments_cache = {}
CACHE_TTL    = 7200
comment_lock = threading.Lock()

_replied_ig_cache     = {}
_replied_ig_cache_ttl = 300
_replied_ig_lock      = threading.Lock()

# ===============================
# REPLY STATUS CONSTANTS
# ===============================
REPLY_SUCCESS    = "SUCCESS"
REPLY_FAILED     = "FAILED"
REPLY_SKIPPED    = "SKIPPED"
REPLY_DUPLICATE  = "DUPLICATE"
REPLY_FALLBACK   = "FALLBACK"
REPLY_AI_FAILED  = "AI_FAILED"
REPLY_IG_FAILED  = "IG_FAILED"
REPLY_REDIRECTED = "REDIRECTED"

# ===============================
# COMPLIANCE VERIFICATION 
# ===============================
# Jalur quiz/event/CTA/sharing (reply_status="no_rag") SEBELUMNYA tidak
# punya safety-net APAPUN sebelum jawaban Gemini dikirim ke IG. Akibatnya,
# komentar yang sudah dikonfirmasi sistem sebagai partisipasi CTA (tag
# teman, instruksi WAJIB "apresiasi + doakan beruntung" sudah disuntik ke
# prompt via mention_fact) atau pujian spesifik tetap bisa dibalas
# basa-basi kosong kalau Gemini mengabaikan instruksi tsb.

# ===============================
COMPLIANCE_CHECK_PROMPT = """
INSTRUKSI YANG DIBERIKAN KE BOT UNTUK KOMENTAR INI:
{context}

KOMENTAR USER:
{comment_text}

JAWABAN YANG DIHASILKAN BOT:
{jawaban}

Analisis apakah JAWABAN BOT di atas benar-benar MEMATUHI instruksi di atas,
terutama soal:
- kalau instruksi meminta apresiasi/kehangatan yang SPESIFIK dan NYAMBUNG ke
  isi partisipasi/pujian/cerita user (bukan kalimat generik kosong seperti
  "terima kasih sudah mampir dan ikut berkomentar", atau variasi kalimat lain
  yang secara FUNGSI sama meskipun beda kata persis),
- kalau instruksi meminta jawaban atas pertanyaan/keluhan produk tertentu,
  apakah jawaban itu BENAR-BENAR menjawab isi pertanyaan tersebut (bukan
  basa-basi yang menghindar).

PENGECUALIAN -- JANGAN tandai complies=false HANYA karena:
- Jawaban mengasumsikan user sudah menyelesaikan langkah CTA sederhana (mis.
  komentar "done"/"selesai"/emoji centang menandakan partisipasi) selama
  asumsinya WAJAR dan RISIKONYA RENDAH -- bukan klaim fakta penting yang bisa
  menyesatkan, cuma basa-basi partisipasi giveaway/kuis biasa. PENGECUALIAN
  INI TIDAK BERLAKU kalau komentar user SAMA SEKALI tidak punya sinyal aksi
  apa pun (bukan "done"/centang/sejenisnya, tapi murni menyatakan niat/
  keinginan/pertanyaan cara ikut) -- kalau begitu, dan jawaban tetap
  memperlakukannya seolah sudah ikut/selesai, itu TETAP complies=false.
- Perbedaan gaya kalimat/pilihan kata dari instruksi, selama maknanya sudah
  tersampaikan dengan benar.

Nilai berdasarkan FUNGSI dan ISI jawaban, bukan mencocokkan ke daftar kata
kunci tertentu. Kalau ragu antara "cukup patuh" vs "kurang patuh" pada kasus
partisipasi ringan (bukan pertanyaan/komplain produk yang butuh presisi
tinggi), condong ke complies=true -- retry tambahan untuk basa-basi ringan
boros tanpa menaikkan kualitas jawaban secara berarti.

Jawab HANYA dalam format JSON:
{{
  "complies": true/false,
  "reason": "alasan singkat kalau complies=false, kosongkan kalau true"
}}
"""

# ===============================
# [FIX-COMPLIANCE-MERGE] Self-check JSON suffix -- pola SAMA PERSIS seperti
# _SELF_CHECK_JSON_SUFFIX di fallback_service.py: konstanta
# TERPISAH yang ditempel ke prompt SAAT call generate
#
# Checklist yang dicek TIDAK diulang di sini -- itu sudah ada lengkap
# (21 poin) di bagian "SELF-CHECK SEBELUM KIRIM" pada
# UNIVERSAL_BOT_RULES_STATIC (core/bot_rules.py), yang SELALU ada di akhir
# prompt SEBELUM suffix ini ditempel.
#
# Tujuan: gabungkan generate + self-check kepatuhan jadi SATU call (sebelumnya
# 2 call terpisah: generate lalu verify_reply_compliance()). Independent
# critic (verify_reply_compliance) TETAP dipertahankan sebagai jaring
# pengaman kedua -- lihat pemakaiannya di handle_comment() di bawah, hanya
# dipanggil kalau self_compliance_ok=False atau parsing JSON gagal, TIDAK
# ADA REGRESI proteksi untuk kasus yang beresiko.
# ===============================
_SELF_CHECK_COMPLIANCE_JSON_SUFFIX = """

SEBELUM menulis jawaban final, jalankan SEMUA poin "SELF-CHECK SEBELUM KIRIM" di instruksi universal di atas terhadap RENCANA jawabanmu. Kalau ADA SATU poin "Belum"/gagal, revisi dulu. Kalau masih ada keraguan genuine (bukan sekadar gaya bahasa), laporkan apa adanya lewat "self_compliance_ok" -- JANGAN memaksakan true hanya supaya jawaban langsung terkirim.

LANGKAH #1 -- JALUR/GERBANG (putuskan PALING AWAL, sebelum mikirin isi jawaban): kalau instruksi/konteks di atas punya pembagian kondisi bernama (mis. GERBANG A/B/C/D/E, opsi (a)/(b)/(c)), pilih SATU yang paling cocok dengan komentar user, tulis ulang label PERSIS dari instruksi (bukan label buatan sendiri) + alasan maks 15 kata. Kalau tidak ada pembagian kondisi, isi string kosong.

LANGKAH #2 -- NIAT vs AKSI PARTISIPASI (setelah #1, topik komentar apa pun): baca KOMENTAR USER kata per kata (instruksi/konteks di atas cuma indikasi awal dan bisa salah), dari bahasa/gaya apa pun, nilai dari MAKNA. Cari dan tulis ulang PERSIS (bukan parafrase) bagian komentar yang jadi bukti, lalu pilih:
- "confirmed_action": user MEMBUKTIKAN sudah menyelesaikan aksi konkret yang diminta CTA (sudah tag teman, sudah jawab kuis/vote dengan jawaban jelas, "sudah"/"done" atas aksi spesifik).
- "intent_only": user hanya menyatakan NIAT/KEINGINAN/PERTANYAAN ikut serta (mis. "mau ikutan", "gimana caranya ikut", atau kalimat lain yang fungsinya sama: minat tanpa bukti aksi).
- "not_applicable": komentar tidak menyinggung partisipasi/giveaway/challenge sama sekali.
Tidak ada bagian komentar yang membuktikan aksi sudah dilakukan -> TIDAK BOLEH "confirmed_action" walau konteks awal bilang partisipasi; jelas menyinggung ikut serta (walau baru niat/tanya) -> TIDAK BOLEH "not_applicable".
KONSEKUENSI: "intent_only" -> jawaban TIDAK BOLEH memperlakukan user seolah sudah ikut (dilarang doakan beruntung, "terima kasih sudah berpartisipasi", dsb); jelaskan CARA ikut sesuai CTA. Jawaban WAJIB konsisten dengan klasifikasi ini DAN dengan "jalur_dipilih"; kalau keduanya kontradiktif atau kamu ragu bisa menulis jawaban yang konsisten, set "self_compliance_ok": false dan jelaskan di "self_reason".

FORMAT OUTPUT WAJIB -- HANYA JSON valid (tanpa markdown/backtick/teks lain). URUTAN FIELD WAJIB seperti di bawah, karena ditulis berurutan: jalur -> bukti -> status -> self-check -> baru "jawaban" paling terakhir (jangan tulis jawaban dulu lalu isi field lain sebagai formalitas):
{"jalur_dipilih": "<label gerbang/opsi persis dari instruksi + alasan maks 15 kata; kosong kalau tak ada pembagian gerbang>", "kutipan_bukti": "<kutipan PERSIS dari komentar user yang jadi dasar niat-vs-aksi; kosong kalau not_applicable>", "participation_status": "confirmed_action/intent_only/not_applicable", "self_compliance_ok": true/false, "self_reason": "<alasan singkat poin self-check yang belum terpenuhi; kosong kalau true>", "jawaban": "<balasan lengkap ke customer, konsisten dengan keputusan di atas>"}
"""

_VALID_PARTICIPATION_STATUSES = {"confirmed_action", "intent_only", "not_applicable"}

# [TOKEN] Jalur RAG biasa (bukan event/kuis/CTA/sharing) tidak punya gerbang bernama
# dan tidak butuh klasifikasi niat-vs-aksi. Suffix penuh (~2,4rb karakter) cukup
# diganti versi ringkas; _parse_self_check_response tetap kompatibel (field lain
# jatuh ke default "unknown"/kosong). LEAN_SELF_CHECK_SUFFIX=0 -> selalu suffix penuh.
LEAN_SELF_CHECK_SUFFIX = os.getenv("LEAN_SELF_CHECK_SUFFIX", "1") == "1"
REMINDER_DEDUPE_FACTS = os.getenv("REMINDER_DEDUPE_FACTS", "1") == "1"
# 1 = retry setelah critic menolak cukup self-check JSON (tanpa compliance_check_retry).
# 0 = perilaku lama (generate_retry + compliance_check_retry).
RETRY_SELF_CHECK_ONLY = os.getenv("RETRY_SELF_CHECK_ONLY", "0") == "1"
# Tindakan kalau critic MENOLAK jawaban:
#   off       : tanpa retry, tanpa call LLM lagi -> balas template DM tetap (0 token)
#   full      : (default) generate_retry + compliance_check_retry terpisah (perilaku asli,
#               sama seperti prod yang tidak punya percabangan mode ini sama sekali -- retry
#               +critic selalu jalan tanpa syarat di sana). Critic independen ini menambah
#               ~800-1.000 token dibanding "selfcheck" (~6-7% dari total 1x retry, karena
#               generate_retry sendiri yang ~11-12rb token tetap sama besar di kedua mode) --
#               critic inilah yang menangkap jawaban yang melanggar aturan tapi lolos dari
#               penilaian model yang sama yang baru menulisnya.
#   selfcheck : generate_retry diterima kalau self_ok (tanpa critic kedua). Hemat ~800-1.000
#               token dibanding "full", tapi self-grading -- model yang menilai adalah model
#               yang sama yang baru menulis jawabannya sendiri (pernah meloloskan jawaban
#               yang melanggar aturan produk discontinued).
COMPLIANCE_RETRY_MODE = os.getenv("COMPLIANCE_RETRY_MODE", "full").strip().lower()
# [TOKEN] Jalur SHARING: reaksi ringan (emoji, tag teman, antusiasme) dibalas langsung oleh call
# praise yang sama, tidak jatuh ke generate aturan penuh. 0 -> perilaku lama.
PRAISE_LIGHT_REACTION = os.getenv("PRAISE_LIGHT_REACTION", "1") != "0"
# Cadangan tanpa LLM untuk komentar emoji saja (TRIVIAL_REACTION_FASTPATH) bila praise tidak membalas.
TRIVIAL_REACTION_TEMPLATE = os.getenv(
    "TRIVIAL_REACTION_TEMPLATE",
    "{opening} {greet}, terima kasih banyak atas dukungannya untuk postingan kami ya. {closing}",
)
# Kalau critic menolak balasan untuk komentar REAKSI (bukan pertanyaan), kirim terima kasih netral,
# bukan template "perlu dicek, silakan DM" yang tidak nyambung.
REACTION_FAIL_TEMPLATE = os.getenv(
    "REACTION_FAIL_TEMPLATE",
    "{opening} {greet}, terima kasih sudah ikut meramaikan postingan kami ya. {closing}",
)
_REACTION_CATS_NORM = ("SHARING", "LAIN-LAIN", "UCAPAN TERIMA KASIH")
_QUESTION_HINT_RE = re.compile(
    r"\?|\b(apa|apakah|gimana|bagaimana|kapan|berapa|dimana|di\s+mana|kenapa|mengapa|bisa|boleh|ada|"
    r"mana|cara|caranya|harga|beli|stok|promo|kok)\b", re.IGNORECASE,
)
_BRAND_SHORT_RULES_CACHE = {}


def _build_final_prompt(prompt: str, self_check_suffix: str, closing_reinforcement: str = "") -> str:
    """Gabungkan prompt + self-check suffix + penegasan tone/CTA brand (kalau
    brand mendefinisikan CLOSING_REINFORCEMENT). SENGAJA closing_reinforcement
    ditempel SETELAH self_check_suffix (bukan sebelum), supaya jadi instruksi
    PALING AKHIR yang dibaca model -- mengalahkan instruksi "jalankan ulang
    checklist Poin 6 UNIVERSAL_BOT_RULES_STATIC" di dalam self_check_suffix,
    yang kalau tidak ditimpa bisa menarik balik nada draft ke template
    CTA/formal lama (mis. "ajak tag teman" / "Dear <SAPAAN>") walau brand
    sudah minta nada santai untuk reaksi murni.
    """
    full_prompt = f"{prompt}{self_check_suffix}"
    if closing_reinforcement and closing_reinforcement.strip():
        full_prompt = f"{full_prompt}\n\n{closing_reinforcement.strip()}"
    return full_prompt


def _brand_short_rules(brand_id, greet):
    """Aturan khusus brand untuk prompt praise: _rules(greet) di fallback_prompts brand bila ada,
    kalau tidak MAIN_INSTRUCTION di comment_prompts. Tanpa keduanya -> string kosong."""
    key = (brand_id, greet)
    if key in _BRAND_SHORT_RULES_CACHE:
        return _BRAND_SHORT_RULES_CACHE[key]
    text = ""
    try:
        fb = importlib.import_module(f"brands.{brand_id}.prompts.fallback_prompts")
        fn = getattr(fb, "_rules", None)
        if callable(fn):
            text = str(fn(greet) or "")
    except Exception:
        text = ""
    if not text.strip():
        try:
            cp = importlib.import_module(f"brands.{brand_id}.prompts.comment_prompts")
            text = str(getattr(cp, "MAIN_INSTRUCTION", "") or "")
        except Exception:
            text = ""
    text = text.strip()[:2900]
    _BRAND_SHORT_RULES_CACHE[key] = text
    return text
if COMPLIANCE_RETRY_MODE == "selfcheck":
    RETRY_SELF_CHECK_ONLY = True
COMPLIANCE_FAIL_TEMPLATE = os.getenv(
    "COMPLIANCE_FAIL_TEMPLATE",
    "Halo {greet}, untuk pertanyaan/informasi ini kami perlu bantu cek lebih lanjut ya. "
    "Silakan DM kami agar bisa dibantu dengan lebih tepat. {closing} \U0001F64F",
)
# 1 = komentar yang cocok ke produk DISCONTINUED dibalas template deterministik
# (customer_message_template dari guard, jalur yang sama dengan Sub-guard 1.5 di fallback):
# melewati generate + critic + retry. 0 = generate LLM seperti semula.
DISCONTINUED_TEMPLATE_FIRST = os.getenv("DISCONTINUED_TEMPLATE_FIRST", "1") == "1"
_SELF_CHECK_COMPLIANCE_JSON_SUFFIX_LEAN = """

SEBELUM menulis jawaban final, jalankan SEMUA poin "SELF-CHECK SEBELUM KIRIM" di instruksi universal di atas terhadap RENCANA jawabanmu; revisi dulu kalau ada yang gagal. Keraguan genuine (bukan sekadar gaya bahasa) laporkan lewat "self_compliance_ok" -- JANGAN memaksakan true.

FORMAT OUTPUT WAJIB -- HANYA JSON valid (tanpa markdown/backtick/teks lain), urutan field wajib:
{"self_compliance_ok": true/false, "self_reason": "<kosong kalau true>", "jawaban": "<balasan lengkap ke customer>"}
"""


def _dedupe_override_facts(facts, prompt):
    """Buang potongan fakta ('[FAKTA TERVERIFIKASI ...] ') yang SUDAH ada utuh di prompt
    (mis. awalan pk_context jalur kuis/CTA) supaya tidak dikirim 2x lewat blok pengingat."""
    if not facts or not facts.strip():
        return ""
    pieces = re.split(r"(?<=\]\s)(?=\[)", facts)
    kept = [p for p in pieces if p.strip() and p.strip() not in prompt]
    return "".join(kept).strip()


def _parse_self_check_response(raw_text: str, tracking_id=None, username=None, brand_id=None):
    """
    Parse hasil JSON dari _SELF_CHECK_COMPLIANCE_JSON_SUFFIX.

    Field JSON sengaja diminta dalam urutan participation_status DULU
    (klasifikasi niat-vs-aksi komentar user, independen dari isi jawaban),
    lalu self_compliance_ok/self_reason, baru "jawaban" TERAKHIR (lihat
    suffix di atas) -- karena generasi JSON berjalan token demi token
    berurutan, ini memaksa model memutuskan klasifikasi & hasil
    self-check-nya SEBELUM menulis teks jawaban, bukan menulis jawaban
    dulu baru mengisi field-field itu sebagai formalitas belakangan. Ini
    teknik prompting (urutan field), BUKAN pattern-matching/regex/hardcode
    string apa pun terhadap isi jawabannya -- parsing di bawah ini sendiri
    tetap agnostik urutan (json.loads ke dict), urutan cuma berpengaruh ke
    proses generasi model.

    FAIL-SAFE (sengaja BEDA dari pola fail-open di fallback_service.py):
    kalau parsing gagal atau field "jawaban" kosong, self_compliance_ok
    DIPAKSA False (bukan True) -- supaya verify_reply_compliance() (critic
    independen) tetap jalan sebagai jaring pengaman untuk kasus ini. Lebih
    aman "kelebihan hati-hati" (nge-critic jawaban yang sebenarnya sudah
    oke) daripada "kelewatan" (skip critic untuk jawaban yang JSON-nya
    gagal di-parse, jadi tidak sempat diperiksa sama sekali).

    "participation_status" (baru): hasil self-klasifikasi niat-vs-aksi dari
    LLM yang sama, di call yang sama (BUKAN regex/keyword match terpisah).
    Kalau field ini tidak ada / bukan salah satu dari
    _VALID_PARTICIPATION_STATUSES (mis. model versi lama, atau JSON
    berantakan), fallback ke "unknown" -- TIDAK dipakai untuk mem-block apa
    pun secara paksa, murni buat logging/observability, supaya kalau model
    lupa isi field ini pun perilaku reply tidak berubah (fail-safe, bukan
    fail-block).

    "kutipan_bukti" (baru): kutipan literal dari komentar user yang jadi
    dasar keputusan participation_status, diminta SEBELUM field itu di
    urutan JSON supaya model grounding ke teks asli dulu sebelum
    menyimpulkan (teknik prompting extractive-first, bukan validasi
    program). SAMA SEPERTI participation_status, field ini PURE buat
    logging/audit -- TIDAK dipakai untuk mem-block/reroute apa pun secara
    paksa di kode, karena bahasa/gaya user bisa apa saja dan kita sengaja
    tidak mau hardcode pattern matching terhadap isinya.

    "jalur_dipilih" (baru): nama gerbang/opsi (mis. "GERBANG C", "opsi (a)")
    yang model klaim dia pilih dari instruksi pk_context di atas, diminta
    PALING AWAL dari semua field supaya "milih gerbang" jadi keputusan
    eksplisit tersendiri, TERPISAH dari proses "menulis jawaban" -- bukan
    dua hal yang blur jadi satu proses implisit. String kosong kalau
    pk_context tidak berisi pembagian gerbang bernama. SAMA SEPERTI
    kutipan_bukti/participation_status, field ini PURE buat logging/audit
    (lihat log [PARTICIPATION_SELF_CHECK]) -- bukan buat mem-block apa
    pun secara paksa, karena label gerbang bisa berubah-ubah tergantung
    pk_context per jalur (quiz_event pakai GERBANG A-E, SHARING pakai
    (a)-(d), dst) dan kita sengaja tidak mau hardcode terhadap nama
    gerbang mana pun.

    Return: (jawaban: str, self_compliance_ok: bool, self_reason: str,
             participation_status: str, kutipan_bukti: str, jalur_dipilih: str)
    """
    if not raw_text:
        return "", False, "empty_response", "unknown", "", ""
    cleaned = re.sub(r"^```(json)?|```$", "", raw_text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            jawaban = (parsed.get("jawaban") or "").strip()
            self_ok_raw = parsed.get("self_compliance_ok")
            self_ok = bool(self_ok_raw) if isinstance(self_ok_raw, bool) else False
            self_reason = parsed.get("self_reason") or ""
            participation_status = parsed.get("participation_status") or "unknown"
            if participation_status not in _VALID_PARTICIPATION_STATUSES:
                participation_status = "unknown"
            kutipan_bukti = (parsed.get("kutipan_bukti") or "").strip()
            jalur_dipilih = (parsed.get("jalur_dipilih") or "").strip()
            if jawaban:
                return jawaban, self_ok, self_reason, participation_status, kutipan_bukti, jalur_dipilih
    except Exception:
        pass
    # Parse gagal / field "jawaban" kosong.
    #
    # JANGAN kembalikan raw_text apa adanya. Raw text di sini masih berisi
    # scaffold self-check (jalur_dipilih/kutipan_bukti/participation_status/
    # self_compliance_ok/self_reason), dan caller langsung merakitnya jadi
    # reply_message -> scaffold internal ke-post ke IG. Ini pernah terjadi
    # di produksi: JSON rusak (kutip nyasar sebelum "jawaban") -> seluruh
    # blok JSON terbit sebagai balasan publik.
    #
    # Niat lama ("jangan kehilangan konten kalau cuma JSON-nya berantakan")
    # tetap dipertahankan, tapi dengan cara yang sama seperti
    # _extract_jawaban_field_regex() di fallback_service.py: selamatkan
    # HANYA isi field "jawaban". Kalau itu pun gagal -> kembalikan string
    # kosong supaya caller reroute ke fallback, BUKAN kirim raw.
    # self_compliance_ok tetap dipaksa False di semua cabang.
    _scaffold_keys = (
        "jalur_dipilih",
        "kutipan_bukti",
        "participation_status",
        "self_compliance_ok",
        "self_reason",
    )
    m = re.search(
        r'"jawaban"\s*:\s*"((?:[^"\\]|\\.)*)"',
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if m:
        try:
            salvaged = json.loads(f'"{m.group(1)}"').strip()
        except Exception:
            salvaged = m.group(1).strip()
        salvaged_low = salvaged.lower()
        if (
            salvaged
            and "```" not in salvaged
            and not any(k in salvaged_low for k in _scaffold_keys)
        ):
            logger.info(
                f"[CommentService] tracking_id={tracking_id} | user={username} | "
                f"brand={brand_id} | JSON self-check gagal parse -- isi field "
                "'jawaban' diselamatkan lewat regex, scaffold TIDAK dikirim",
                extra={"tracking_id": tracking_id, "username": username, "brand_id": brand_id},
            )
            return (
                salvaged, False, "self_check_parse_failed_salvaged",
                "unknown", "", "",
            )

    logger.info(
        f"[CommentService] tracking_id={tracking_id} | user={username} | "
        f"brand={brand_id} | JSON self-check gagal parse DAN field 'jawaban' "
        "tidak bisa diselamatkan -- jawaban dikosongkan supaya raw scaffold "
        "tidak ke-post; caller reroute ke fallback (comment mungkin masih "
        "terbalas lewat fallback, ini bukan bukti kegagalan akhir)",
        extra={"tracking_id": tracking_id, "username": username, "brand_id": brand_id},
    )
    return "", False, "self_check_unparseable", "unknown", "", ""



COMPLIANCE_CONTEXT_CHARS = int(os.getenv("COMPLIANCE_CONTEXT_CHARS", "3000"))


def verify_reply_compliance(
    context, comment_text, jawaban, client, model_name,
    brand_id=None, username=None, tracking_id=None, stage="compliance_check",
    token_acc=None,
):
    """
    Verifikasi non-hardcode: tanya balik ke Gemini apakah jawaban yang sudah
    dihasilkan benar-benar patuh terhadap instruksi (context) yang sama yang
    dipakai untuk generate jawaban itu.
    Fail-safe: kalau verifikasi gagal (exception/parse error), anggap TIDAK
    patuh (complies=False) -- lebih aman reroute ke fallback/DM daripada
    kirim jawaban yang gagal diverifikasi.

    token_acc diisi -> token call ini DIAKUMULASI (bukan insert langsung).
    Kalau token_acc None tapi brand_id+tracking_id diisi -> fallback insert
    1 baris langsung (perilaku versi sebelumnya).
    """
    prompt = COMPLIANCE_CHECK_PROMPT.format(
        context=(context or "")[:COMPLIANCE_CONTEXT_CHARS], comment_text=comment_text, jawaban=jawaban
    )
    response = None
    try:
        response = call_gemini_until_success(client, prompt, model_name, token_acc=token_acc, stage=stage)
        raw_text = (response.text or "") if response else ""
        match = re.search(r'\{.*\}', raw_text, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else {}
        return bool(parsed.get("complies", False)), parsed.get("reason", "parse_failed")
    except Exception as exc:
        logger.warning(f"[COMPLIANCE_CHECK] Gagal verifikasi: {exc}")
        return False, f"verification_exception: {exc}"
    finally:
        if token_acc is not None:
            token_acc.add(response, stage=stage)
        elif brand_id and tracking_id:
            extract_and_log_token_usage(
                response, "instagram", brand_id, username or "",
                prompt, (response.text if response else ""),
                jenis="comment", stage=stage, tracking_id=tracking_id,
            )

# ===============================
# BACKGROUND CACHE CLEANUP
# ===============================
def _start_comment_cache_cleanup():
    def _loop():
        while True:
            time_module.sleep(1800)
            try:
                now_ts = time_module.time()

                with comment_lock:
                    expired_comments = [
                        cid for cid, ts in replied_comments_cache.items()
                        if now_ts - ts > CACHE_TTL
                    ]
                    for cid in expired_comments:
                        replied_comments_cache.pop(cid, None)
                    if expired_comments:
                        logger.info(
                            f"[CommentCache] Periodic cleanup: "
                            f"removed={len(expired_comments)} | "
                            f"remaining={len(replied_comments_cache)}"
                        )

                with _replied_ig_lock:
                    expired_ig = [
                        k for k, (_, ts) in _replied_ig_cache.items()
                        if now_ts - ts > _replied_ig_cache_ttl
                    ]
                    for k in expired_ig:
                        _replied_ig_cache.pop(k, None)

            except Exception:
                logger.warning("[CommentCache] Periodic cleanup failed", exc_info=True)

    t = threading.Thread(target=_loop, daemon=True, name="comment-cache-cleanup")
    t.start()
    logger.info("[CommentCache] Background cleanup thread started")

_start_comment_cache_cleanup()

# ===============================
# ERROR CONTEXT
# ===============================
def set_error(ctx, stage, detail=None):
    if ctx["root_error"] is None:
        ctx["root_error"] = stage
    ctx["stages"].append(stage)
    if detail:
        ctx["details"].append(str(detail))

# ===============================
# HELPERS
# ===============================
_INDO_MONTHS = [
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
]

def format_waktu_saat_ini_wib():
    """
    String tanggal+jam WIB SAAT INI untuk disuntik ke UNIVERSAL_BOT_RULES
    (placeholder {waktu_saat_ini}) -- supaya LLM punya ground truth "sekarang
    tanggal berapa" dan tidak menebak/berhalusinasi, yang sebelumnya menyebabkan
    LLM salah menyimpulkan status program/periode (mis. menganggap tanggal yang
    masih di masa depan sebagai "sudah berakhir").
    """
    now = now_wib()
    return f"{now.day} {_INDO_MONTHS[now.month - 1]} {now.year}, pukul {now.strftime('%H:%M')} WIB"

def now_wib():
    return datetime.now(WIB).replace(tzinfo=None)

def detect_caption_period_status(caption, now):
    """
    Deteksi programatik status periode dari CAPTION (regex, bukan minta LLM
    hitung tanggal sendiri -- LLM gak reliable buat aritmatika tanggal).
    Return: (status, info_date_str)
    status: "ENDED" | "NOT_STARTED" | "ACTIVE" | "NOT_APPLICABLE"
    """
    if not caption:
        return "NOT_APPLICABLE", None

    caption = caption.replace("\u200b", "")
    caption = "".join(
        "-" if unicodedata.category(ch) == "Pd" else ch for ch in caption
    )

    month_pat = "|".join(_INDO_MONTHS)
    m = re.search(
        rf"(\d{{1,2}})(?:\s+({month_pat}))?\s*-\s*(\d{{1,2}})\s+({month_pat})\s+(\d{{4}})",
        caption, re.IGNORECASE
    )
    if not m:
        return "NOT_APPLICABLE", None
    start_day, start_month_name, end_day, end_month_name, year = m.groups()
    try:
        months_lower = [mn.lower() for mn in _INDO_MONTHS]
        end_month_idx = months_lower.index(end_month_name.lower()) + 1
        start_month_idx = (
            months_lower.index(start_month_name.lower()) + 1
            if start_month_name else end_month_idx
        )
        start_date = datetime(int(year), start_month_idx, int(start_day), 0, 0, 0)
        end_date = datetime(int(year), end_month_idx, int(end_day), 23, 59, 59)
    except ValueError:
        return "NOT_APPLICABLE", None

    if now < start_date:
        return "NOT_STARTED", f"{start_day} {_INDO_MONTHS[start_month_idx - 1]} {year}"
    if now > end_date:
        return "ENDED", f"{end_day} {end_month_name} {year}"
    return "ACTIVE", None

def safe_confidence(val):
    try:
        return f"{float(val):.4f}"
    except Exception:
        return None


def sanitize_ig_error_body(body, max_chars=1000):
    """Keep Graph API diagnostics while never logging access tokens."""
    text = str(body or "").strip()
    text = re.sub(
        r'(?i)(access[_-]?token["\']?\s*[:=]\s*["\']?)[^"\'\s,&}]+',
        r'\1[REDACTED]',
        text,
    )
    return text[:max_chars] or "<empty response body>"

def build_tracking_id(comment_id):
    return f"CMT-{comment_id}"

def get_metadata_value(config_value, gender_key="default"):
    if isinstance(config_value, str):
        return config_value
    if isinstance(config_value, list):
        return random.choice(config_value)
    if isinstance(config_value, dict):
        return config_value.get(gender_key, config_value.get("default", "Sahabat"))
    return "Sahabat"

# [TOKEN] Daftar lama ("tidak tersedia", "tidak tahu", "belum ada informasi", ...)
# bisa menangkap jawaban SAH (mis. konfirmasi produk discontinued: "...sudah tidak
# tersedia"), lalu reroute ke fallback = +1 call ~10k token. Mode strict hanya
# menandai frasa penolakan eksplisit dan hanya kalau jawabannya pendek.
CANT_ANSWER_STRICT = os.getenv("CANT_ANSWER_STRICT", "1") == "1"
CANT_ANSWER_MAX_CHARS = int(os.getenv("CANT_ANSWER_MAX_CHARS", "220"))
_CANT_ANSWER_STRICT_KEYWORDS = (
    "cant answer", "can't answer", "cannot answer",
    "tidak bisa menjawab", "tidak dapat menjawab",
)
_CANT_ANSWER_LEGACY_KEYWORDS = _CANT_ANSWER_STRICT_KEYWORDS + (
    "tidak tahu", "maaf tidak bisa",
    "tidak tersedia", "belum ada informasi",
    "tidak memiliki informasi",
)


def is_cant_answer(text):
    if not text:
        return False
    t = text.lower()
    if not CANT_ANSWER_STRICT:
        return any(k in t for k in _CANT_ANSWER_LEGACY_KEYWORDS)
    if len(t) > CANT_ANSWER_MAX_CHARS:
        return False
    return any(k in t for k in _CANT_ANSWER_STRICT_KEYWORDS)

def log_reply_status(
    tracking_id, comment_id, username, status, stage,
    detail=None, error=None, confidence=None,
    comment_text=None, permalink=None
):
    logger.info(
        f"[COMMENT_REPLY] "
        f"tracking_id={tracking_id} | comment_id={comment_id} | "
        f"user={username} | status={status} | stage={stage} | "
        f"confidence={safe_confidence(confidence)} | "
        f"comment={comment_text} | post={permalink} | "
        f"detail={detail} | error={error}"
    )

def log_final_outcome(
    tracking_id, comment_id, username, status,
    comment_text=None, permalink=None, error=None,
    confidence=None, brand_id=None
):
    is_failure = status in (REPLY_FAILED, REPLY_AI_FAILED, REPLY_IG_FAILED)
    if is_failure:
        logger.error(
            f"[COMMENT_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | comment_id={comment_id} | "
            f"user={username} | status={status} | "
            f"comment={comment_text} | post={permalink} | error={error}",
            extra={
                "tracking_id": tracking_id, "error": error or status,
                "username": username,        "status": status,
                "stage": "final_outcome",    "brand_id": brand_id
            }
        )
    else:
        logger.info(
            f"[COMMENT_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | comment_id={comment_id} | "
            f"user={username} | status={status} | "
            f"confidence={safe_confidence(confidence)} | "
            f"comment={comment_text} | post={permalink}"
        )

# ===============================
# get_my_ig_username dengan cache per brand_id
# ===============================
def get_my_ig_username(long_access_token, brand_id):
    with _my_username_lock:
        if brand_id in _my_username_cache:
            return _my_username_cache[brand_id]

    try:
        resp = _ig_session.get(
            "https://graph.instagram.com/me",
            params={"fields": "id,username", "access_token": long_access_token},
            timeout=30
        )
        data     = resp.json() if resp.status_code == 200 else {}
        username = (data.get("username") or "").lower()
        my_id    = data.get("id") or ""
    except Exception:
        logger.exception(f"[CommentService] Failed to fetch /me for brand={brand_id}")
        username = ""
        my_id    = ""

    if username:
        with _my_username_lock:
            _my_username_cache[brand_id] = username
            if my_id:
                _my_ig_id_cache[brand_id] = my_id
        logger.info(f"[CommentService] Cached bot username={username} id={my_id} for brand={brand_id}")

    return username


def get_my_ig_id(brand_id, fallback=None):
    """
    Ambil ID (IGSID) bot yang sudah di-cache dari get_my_ig_username().

    FIX (double-reply, kasus mimil_2804 & insiden 4x-reply): cache ini
    in-memory PER-PROSES -- kosong lagi dari nol tiap kali Cloud Run bikin
    instance baru (scale-out/scale-to-zero), atau kalau field "id" dari
    /me kebetulan kosong walau "username" ada (get_my_ig_username() cuma
    cache "id" kalau field itu terisi). Sebelumnya caller yang dapat ""
    dari sini jatuh ke bot_already_replied()'s fallback cocokkan-by-
    username, yang TERBUKTI nyaris selalu salah (Meta sembunyikan
    username reply bot sendiri).

    Sekarang caller BOLEH kasih `fallback` (mis. ig_user_id dari
    brand_config -- untuk arsitektur "Instagram API with Instagram
    Login" yang dipakai di sini, nilai itu SAMA dengan field "id" yang
    dibalikin /me) -- dipakai HANYA kalau cache kosong, BUKAN API call
    baru sama sekali (config sudah ke-load duluan oleh caller).
    """
    with _my_username_lock:
        cached = _my_ig_id_cache.get(brand_id, "")
    return cached or (str(fallback) if fallback else "")

# ===============================
# bot_already_replied dengan short-TTL cache
# ===============================
class CommentGoneError(RuntimeError):
    """Comment sudah tidak ada / tidak bisa diakses di IG (dihapus user, di-hide, dll).

    Subclass RuntimeError supaya caller lama yang menangkap RuntimeError tetap fail-closed,
    tapi caller yang tahu bisa membedakannya dari "gagal verifikasi" (network/token/dll)
    dan memperlakukannya sebagai SKIP, bukan error sistem.
    """


def _is_comment_gone(resp) -> bool:
    """IG Graph API: HTTP 400 + code=100 + error_subcode=33 = object tidak ada / tidak ada izin.

    Dideteksi dari respons yang SUDAH ada (tanpa API call tambahan), bukan dari teks pesan.
    """
    try:
        err = (resp.json() or {}).get("error", {}) or {}
        return (
            resp.status_code == 400
            and err.get("code") == 100
            and err.get("error_subcode") == 33
        )
    except Exception:
        return False


def bot_already_replied(comment_id, long_access_token, bot_username, bot_ig_id=None, use_cache=True):
    """
    FIX (lanjutan dari fix field "from" sebelumnya): dokumentasi resmi Meta
    untuk IG Comment node bilang field "user" (ID) HANYA dikembalikan API
    kalau app user sendiri (BOT) yang bikin comment/reply, "otherwise
    username akan dikembalikan sebagai gantinya" -- kalimat ini nyiratin
    Instagram SENGAJA menyembunyikan username untuk comment/reply BUATAN
    BOT SENDIRI, kemungkinan besar ini berlaku juga ke field nested
    from.username, bukan cuma field username top-level. Bandingkan via ID
    (from.id), yang menurut dokumentasi justru ITU yang dijamin muncul
    untuk comment/reply buatan bot sendiri.

    FIX LANJUTAN (double-reply, kasus mimil_2804 & insiden 4x-reply
    sebelumnya) -- root cause CONFIRMED: versi sebelumnya FAIL-OPEN di 3
    tempat sekaligus:
    1. bot_ig_id kosong -> fallback cocokkan by USERNAME, yang TERBUKTI
       nyaris selalu False (Meta sembunyikan username reply bot sendiri) ->
       dihapus total. Sekarang bot_ig_id kosong = RAISE (fail-closed),
       tidak menebak.
    2. Fetch replies gagal (status != 200 ATAU exception) -> balikin False
       begitu saja ("dianggap belum dibalas") -> diganti RAISE. Caller
       (baik di file ini lewat bot_already_replied() wrapper di bawah,
       maupun check_comment_service.py) SUDAH didesain menangkap exception
       ini sebagai "skip siklus ini / jangan kirim reply", BUKAN "anggap
       belum dibalas lalu lanjut kirim".
    3. Hasil GAGAL (poin 1 & 2) IKUT DICACHE 5 menit sebagai False ->
       sekarang HANYA hasil yang BENAR-BENAR terverifikasi (True/False dari
       cek nyata ke IG) yang dicache; exception selalu di-raise SEBELUM
       baris cache-write, jadi kegagalan tidak pernah nge-lock status salah
       selama TTL.

    Tambahan: limit reply yang di-fetch dinaikkan (25 -> 50, SATU API call
    yang sama, bukan tambahan) untuk mengurangi risiko reply bot sendiri
    "terkubur" di halaman berikutnya kalau reply lain menumpuk banyak.

    Raises:
        CommentGoneError (subclass RuntimeError) kalau IG membalas 400 code=100
        subcode=33 (comment dihapus/di-hide/tak bisa diakses) -- BUKAN kegagalan
        sistem; caller sebaiknya SKIP tanpa alert ERROR dan tidak retry.
        RuntimeError kalau bot_ig_id tidak tersedia, atau fetch replies
        gagal (network/non-200 lainnya) -- caller WAJIB fail-closed (skip, jangan
        kirim reply) saat exception ini muncul, JANGAN ditangkap lalu
        diperlakukan seolah "belum dibalas".
    """
    if not bot_ig_id:
        raise RuntimeError(
            f"bot_ig_id tidak tersedia untuk comment_id={comment_id} -- tidak bisa "
            f"verifikasi bot_already_replied secara reliable (fallback ke username "
            f"sudah dihapus karena diketahui rapuh)."
        )

    # bot_ig_id boleh satu ID (str) atau kumpulan ID (set/list/tuple, mis. dari fallback_service).
    if isinstance(bot_ig_id, (set, list, tuple, frozenset)):
        _ids = {str(x) for x in bot_ig_id if x}
    else:
        _ids = {str(bot_ig_id)}

    # Cache HANYA menyimpan True (sudah dibalas). False TIDAK PERNAH di-cache: hasil
    # False basi = penyebab double-reply saat worker lain sudah kirim di dalam TTL.
    cache_key = str(comment_id)
    now_ts    = time_module.time()

    if use_cache:
        with _replied_ig_lock:
            hit = _replied_ig_cache.get(cache_key)
            if hit and now_ts - hit[1] < _replied_ig_cache_ttl:
                return True

    try:
        resp = _ig_session.get(
            f"https://graph.instagram.com/v24.0/{comment_id}/replies",
            params={"fields": "from", "access_token": long_access_token, "limit": 50},
            timeout=30
        )
    except Exception as e:
        raise RuntimeError(f"gagal fetch replies untuk comment_id={comment_id}: {e}") from e

    if resp.status_code != 200:
        if _is_comment_gone(resp):
            raise CommentGoneError(
                f"comment_id={comment_id} sudah tidak dapat diakses di IG "
                f"(dihapus/di-hide/dibatasi) status={resp.status_code}"
            )
        raise RuntimeError(
            f"gagal fetch replies untuk comment_id={comment_id}: "
            f"status={resp.status_code} body={resp.text}"
        )

    replies = resp.json().get("data", [])

    # Kalau ada reply dengan from.id DAN from.username DUA-DUANYA kosong,
    # ini AMBIGU -- justru sesuai catatan Meta di atas, field "from" yang
    # hilang total itu ciri khas reply BUATAN BOT SENDIRI (bukan user
    # biasa, yang username-nya selalu ikut dikembalikan). Kasus nyata
    # (24-25 Sep, comment_id=ACCOUNT_ID_PLACEHOLDER di media Reel): reply BOT
    # SENDIRI dari 20 Sep muncul di response ini dengan from.id=None DAN
    # from.username=None, bikin matching "from.id in _ids" gagal total ->
    # dianggap "belum dibalas" -> DOUBLE REPLY 5 hari kemudian.
    # DILARANG diam-diam anggap "bukan bot, lanjut" di kondisi ini --
    # RAISE supaya caller fail-closed (skip siklus ini, coba lagi nanti),
    # BUKAN kirim reply baru yang berisiko dobel.
    ambiguous_reply = any(
        not (r.get("from") or {}).get("id") and not (r.get("from") or {}).get("username")
        for r in replies
    )

    result = any(str((r.get("from") or {}).get("id")) in _ids for r in replies)

    if not result and ambiguous_reply:
        raise RuntimeError(
            f"comment_id={comment_id}: ada reply dengan field 'from' kosong total "
            f"(id & username) -- tidak bisa dipastikan itu balasan bot sendiri atau "
            f"bukan, fail-closed (jangan anggap 'belum dibalas')."
        )

    if result:
        with _replied_ig_lock:
            _replied_ig_cache[cache_key] = (True, now_ts)

    return result


def mark_bot_replied(comment_id):
    """Panggil SEGERA setelah reply sukses terkirim, supaya worker lain langsung lihat True."""
    with _replied_ig_lock:
        _replied_ig_cache[str(comment_id)] = (True, time_module.time())


def bot_already_replied_or_abort(comment_id, long_access_token, bot_username, bot_ig_id,
                                  tracking_id, username, comment_text="", permalink="",
                                  stage="bot_already_replied"):
    """
    Wrapper fail-closed di sekitar bot_already_replied(), SEKALIGUS SATU-
    SATUNYA tempat yang nge-log_reply_status() untuk hasil pengecekan ini --
    caller CUKUP `if bot_already_replied_or_abort(...): return`, JANGAN
    nge-log_reply_status() lagi sendiri di caller (supaya tidak dobel-log
    dengan status yang saling bertentangan untuk kejadian yang sama).

    bot_already_replied() sekarang RAISE kalau verifikasi gagal (lihat
    docstring-nya) -- wrapper ini menangkap exception itu supaya
    handle_comment() tidak crash/exception mentah menjalar keluar dengan
    status tak jelas, dan memastikan kegagalan verifikasi SELALU
    diperlakukan sebagai "jangan kirim reply sekarang" (bukan "anggap
    belum dibalas, lanjut kirim" seperti versi lama yang menyebabkan
    double-reply) -- tapi dicatat dengan status SKIPPED (bukan DUPLICATE),
    supaya beda jelas di reporting antara "memang sudah ada reply" vs
    "gagal diverifikasi, main aman".

    Return True  -> SUDAH ada reply bot ATAU verifikasi gagal (dua-duanya
                    berarti "JANGAN kirim reply", caller cukup `return`).
    Return False -> HANYA kalau benar-benar terverifikasi belum ada reply
                    (tidak ada logging di sini -- caller lanjut proses
                    seperti biasa).
    """
    try:
        already_replied = bot_already_replied(comment_id, long_access_token, bot_username, bot_ig_id=bot_ig_id)
    except CommentGoneError as e:
        # Comment dihapus/di-hide user: bukan kegagalan sistem. Skip (INFO), tanpa alert.
        logger.info(
            f"[bot_already_replied] tracking_id={tracking_id} | comment_id={comment_id} | "
            f"comment_gone ({e}) -- skip, tidak ada yang perlu dibalas."
        )
        log_reply_status(
            tracking_id, comment_id, username,
            REPLY_SKIPPED, stage,
            comment_text=comment_text,
            permalink=permalink,
            detail=f"comment_gone: {e}"
        )
        return True
    except Exception as e:
        logger.warning(
            f"[bot_already_replied] tracking_id={tracking_id} | comment_id={comment_id} | "
            f"verifikasi gagal ({e}) -- skip fail-closed (jangan kirim reply, tunggu "
            f"reconciliation siklus berikutnya)."
        )
        log_reply_status(
            tracking_id, comment_id, username,
            REPLY_SKIPPED, stage,
            comment_text=comment_text,
            permalink=permalink,
            detail=f"bot_already_replied_verification_failed: {e}"
        )
        return True

    if already_replied:
        log_reply_status(
            tracking_id, comment_id, username,
            REPLY_DUPLICATE, stage,
            comment_text=comment_text,
            permalink=permalink,
            detail="reply already exists on IG"
        )
        return True

    return False

def _thread_history_for_rag(thread_history, bot_username):
    """Keep only attributable customer replies when building a retrieval query."""
    bot_normalized = str(bot_username or "").strip().casefold()
    kept = []
    for raw_line in str(thread_history or "").splitlines():
        sender, separator, text = raw_line.partition(":")
        sender_normalized = sender.strip().casefold()
        text = text.strip()
        if (
            not separator
            or not sender_normalized
            or not text
            or sender_normalized == "unknown"
            or (bot_normalized and sender_normalized == bot_normalized)
        ):
            continue
        kept.append(f"{sender.strip()}: {text}")
    return "\n".join(kept)


def get_thread_history(parent_comment_id, long_access_token):
    try:
        resp = _ig_session.get(
            f"https://graph.instagram.com/v24.0/{parent_comment_id}/replies",
            params={
                "fields": "from,text,timestamp",
                "access_token": long_access_token,
                "limit": 10
            },
            timeout=30
        )
        if resp.status_code == 200:
            data_sorted = sorted(
                resp.json().get("data", []),
                key=lambda x: x.get("timestamp", "")
            )
            history = [
                f"{r.get('from', {}).get('username', 'Unknown')}: {r.get('text', '')}"
                for r in data_sorted
            ]
            return "\n".join(history)
    except Exception:
        logger.warning("[get_thread_history] Error: Failed fetching thread history")
    return ""

# ===============================
# call_gemini dengan MAX_RETRIES
# ===============================
MAX_GEMINI_RETRIES = max(1, int(os.getenv("GEMINI_MAX_RETRY", "2")))
# Saring false-positive detect_event_caption (mis. kata "hadiah") memakai hasil
# analisis CTA post. Hanya bisa MENGURANGI event, tidak pernah menambah.
EVENT_REQUIRES_CTA = os.getenv("EVENT_REQUIRES_CTA", "1") == "1"
# 1 = critic independen tetap jalan untuk setiap jawaban RAG (perilaku lama).
CRITIC_ALWAYS_ON_RAG = os.getenv("CRITIC_ALWAYS_ON_RAG", "0") == "1"

# Response yang DIBLOK Gemini (safety/prompt block) hampir pasti diblok lagi kalau
# prompt-nya sama persis -> retry penuh 5x cuma menagih input prompt berulang.
# Beri 1 kesempatan retry (temperature>0 bisa beda hasil), setelahnya berhenti.
# Response kosong BUKAN karena blok (mis. glitch/MAX_TOKENS) tetap retry seperti biasa.
_BLOCKED_FINISH_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}
MAX_BLOCKED_RETRIES = 1


def _is_blocked_response(response):
    try:
        pf = getattr(response, "prompt_feedback", None)
        if pf is not None and getattr(pf, "block_reason", None):
            return True
        for cand in (getattr(response, "candidates", None) or []):
            fr = getattr(cand, "finish_reason", None)
            name = getattr(fr, "name", None) or str(fr or "")
            if name.split(".")[-1] in _BLOCKED_FINISH_REASONS:
                return True
    except Exception:
        return False
    return False


def _is_permanent_model_not_found_error(error) -> bool:
    """True for a retired/unavailable Gemini model; retrying cannot recover it."""
    message = str(error).lower()
    return (
        "404" in message
        and "model" in message
        and ("not_found" in message or "not found" in message)
    )


def call_gemini_until_success(client, prompt, model_name, cached_content=None, static_fallback_text=None, token_acc=None, stage=None):
    """
    cached_content / static_fallback_text: sama seperti pola di
    services/fallback_service.py & core/engine_wrapper.py -- kalau
    cached_content diisi, `prompt` di sini TIDAK PERLU lagi berisi blok
    statis yang sudah di-cache. static_fallback_text WAJIB diisi setiap
    kali cached_content diisi, sebagai jaring pengaman fail-open (kalau
    cache bermasalah di tengah retry, otomatis suntik balik teks
    lengkap dan lanjut TANPA cache -- reply tetap lengkap terkirim).

    token_acc / stage (opsional): kalau diisi, response yang diterima Gemini
    tapi response.text-nya KOSONG (lalu di-retry) tetap dicatat tokennya
    (stage "<stage>_empty_retry"), karena tetap ditagih. Sebelumnya hanya
    response final yang masuk DB.
    """
    active_prompt = prompt
    use_cache = bool(cached_content)
    blocked_count = 0
    for attempt in range(MAX_GEMINI_RETRIES):
        _tc = None
        try:
            _tc = build_thinking_config(stage)
            if use_cache:
                config = genai_types.GenerateContentConfig(
                    temperature=0.2, cached_content=cached_content, thinking_config=_tc
                )
            elif _tc is not None:
                config = genai_types.GenerateContentConfig(temperature=0.2, thinking_config=_tc)
            else:
                config = {"temperature": 0.2}
            response = client.models.generate_content(
                model=model_name,
                contents=active_prompt,
                config=config
            )
            if response and response.text:
                return response
            if token_acc is not None and response is not None:
                token_acc.add(response, stage=f"{stage or 'gemini'}_empty_retry")
            if response is not None and _is_blocked_response(response):
                blocked_count += 1
                if blocked_count > MAX_BLOCKED_RETRIES:
                    logger.warning(f"[GEMINI] stage={stage} response diblok berulang -- stop retry")
                    return None
        except Exception as e:
            logger.warning(f"[GEMINI RETRY] Attempt {attempt + 1}/{MAX_GEMINI_RETRIES}: {e}")
            if _is_permanent_model_not_found_error(e):
                logger.error(
                    f"[GEMINI] stage={stage} model unavailable (permanent 404) -- "
                    "stop retry"
                )
                return None
            if "thinking" in str(e).lower() and _tc is not None:
                disable_thinking_config(e)
                continue
            if use_cache and ("cach" in str(e).lower() or "not found" in str(e).lower()):
                logger.warning(
                    f"[GEMINI RETRY] kemungkinan cache '{cached_content}' "
                    f"bermasalah/expired -- retry berikutnya pakai prompt penuh tanpa cache"
                )
                active_prompt = f"{static_fallback_text or ''}{prompt}"
                use_cache = False
        sleep_time = min(2 ** attempt, 30)
        time_module.sleep(sleep_time)
    logger.error(f"[GEMINI] All {MAX_GEMINI_RETRIES} retries exhausted — giving up")
    return None

# Client Gemini di-reuse per api_key (sebelumnya dibuat BARU tiap comment -> socket/pool numpuk,
# handshake TLS berulang, memori naik di run reconcile ribuan comment).
_gemini_clients = {}
_gemini_clients_lock = threading.Lock()


def get_gemini_client(api_key):
    with _gemini_clients_lock:
        client = _gemini_clients.get(api_key)
        if client is None:
            client = genai.Client(api_key=api_key)
            _gemini_clients[api_key] = client
        return client

def clean_caption_for_rag(caption: str) -> str:
    caption = re.sub(r"#\S+", "", caption)
    caption = re.sub(r"[^\w\s.,!?:/\-]", "", caption)
    caption = re.sub(r"\s+", " ", caption).strip()
    return caption[:1000]

def detect_products_in_text(text: str, brand_id: str) -> list:
    """
    Cocokkan nama produk (Topic PK JSON brand ini) terhadap TEKS APAPUN
    (comment_text ATAU caption), word-boundary, case-insensitive. Dipakai
    untuk anchor-product scoping RAG PK/FAQ
    Return [] kalau teks kosong atau tidak ada produk yang match.
    """
    if not text or not text.strip():
        return []
    try:
        product_names = get_pk_product_names(brand_id)
    except Exception:
        logger.warning(f"[PRODUCT_ANCHOR] get_pk_product_names failed: brand={brand_id}", exc_info=True)
        return []
    if not product_names:
        return []

    text_lower = text.lower()
    matched = []
    for name in product_names:
        name_clean = str(name).strip()
        if not name_clean:
            continue
        pattern = r"\b" + re.escape(name_clean.lower()) + r"\b"
        if re.search(pattern, text_lower):
            matched.append(name_clean)
    return matched

# ===============================
# PRODUCT REDIRECT HANDLER
#
# NOTE: Fungsi ini TIDAK dihapus supaya mudah di-enable kembali nanti.
# Selama ENABLE_PRODUCT_REDIRECT = False, fungsi ini tidak pernah dipanggil.
# ===============================
def _handle_redirect_comment(
    comment_id, username, comment_text, permalink,
    greet, detected_brand_id, detect_score, via_explicit,
    long_access_token, tracking_id, brand_id
):
    target_handle = _resolve_product_handle(detected_brand_id)
    response_type = "specific" if (via_explicit and target_handle) else "generic"
    health_phrase = _get_health_phrase(brand_id, greet)

    logger.info(
        f"[comment_service] Product redirect | tracking_id={tracking_id} | "
        f"user={username} | detected={detected_brand_id} | score={detect_score:.4f} | "
        f"via_explicit={via_explicit} | handle={target_handle} | "
        f"response_type={response_type} | comment={comment_text}"
    )

    if response_type == "specific":
        reply_message = (
            f"@{username} Halo {greet}, mohon maaf kami hanya melayani seputar {health_phrase}. "
            f"Untuk informasi seputar produk tersebut bisa langsung kunjungi akun {target_handle} ya. "
            f"Terima kasih 🙏"
        )
    else:
        reply_message = (
            f"@{username} Halo {greet}, mohon maaf kami hanya melayani "
            f"seputar {health_phrase}. Untuk produk lain bisa langsung kunjungi akun "
            f"social media yang bersangkutan ya. Terima kasih 🙏"
        )

    time_module.sleep(random.randint(REPLY_DELAY_MIN, REPLY_DELAY_MAX))

    send_resp = requests.post(
        f"https://graph.instagram.com/v24.0/{comment_id}/replies",
        data={"message": reply_message, "access_token": long_access_token},
        timeout=30
    )

    if send_resp.status_code == 200:
        mark_bot_replied(comment_id)
    if send_resp.status_code != 200:
        with comment_lock:
            replied_comments_cache.pop(comment_id, None)
        log_reply_status(
            tracking_id, comment_id, username,
            REPLY_IG_FAILED, "redirect_other_product",
            comment_text=comment_text, permalink=permalink,
            error=f"status={send_resp.status_code} body={send_resp.text}"
        )
        log_final_outcome(
            tracking_id, comment_id, username, REPLY_IG_FAILED,
            comment_text=comment_text, permalink=permalink,
            error=f"IG reply failed status={send_resp.status_code} body={sanitize_ig_error_body(send_resp.text)}",
            brand_id=brand_id
        )
        return False

    log_reply_status(
        tracking_id, comment_id, username,
        REPLY_REDIRECTED, "redirect_other_product",
        comment_text=comment_text, permalink=permalink,
        detail=(
            f"detected={detected_brand_id} | score={detect_score:.4f} | "
            f"handle={target_handle} | type={response_type}"
        )
    )
    log_final_outcome(
        tracking_id, comment_id, username, REPLY_REDIRECTED,
        comment_text=comment_text, permalink=permalink,
        brand_id=brand_id
    )
    return True


# ===============================
# MAIN HANDLER
# ===============================
def handle_comment(
    data,
    key,
    long_access_token,
    category,
    subcategory,
    subcat_detail,
    notes,
    received_at,
    brand_id=None,
    faq_embeddings=None,
    interaksi_type="Informasi",
    gender=None,
    guard_context=None,
    is_offtopic_spam_suspected=False,
    is_negative_sentiment_suspected=False,
    token_acc=None,
    has_cta=None,
):
    """
    has_cta: hasil analisis CTA post (dari detect_complaint via processor).
    None = tidak diketahui -> perilaku lama (regex saja).

    guard_context: dict hasil run_product_guard(), idealnya dipass dari
    processor.py (dihitung SEBELUM classifier, independen dari kategori).
    Kalau None (misal dipanggil standalone / dari path lama), fallback
    hitung ulang di sini supaya tetap aman -- tapi arah yang benar adalah
    SELALU terima dari processor.

    is_offtopic_spam_suspected: hasil field JSON yang sama dari classify
    stage (lihat UNIVERSAL_CLASSIFIER_RULES Poin 7 & engine_wrapper.py).
    Default False (fail-safe) supaya caller lama yang belum pass parameter
    ini tetap jalan seperti sebelumnya -- generation tetap punya fallback
    TES RELEVANSI sendiri di UNIVERSAL_BOT_RULES_STATIC Poin 16 kalau flag
    ini False/tidak ada, JADI TIDAK ADA REGRESI PROTEKSI. Kalau True,
    diteruskan sebagai FAKTA TERVERIFIKASI ke prompt (lihat context_parts
    di bawah) supaya generation tidak perlu re-derive keputusan yang sama
    dari nol -- classify sudah memutuskan, generation tinggal ikut.

    is_negative_sentiment_suspected: hasil field JSON yang sama dari
    classify stage (lihat UNIVERSAL_CLASSIFIER_RULES Poin 8 & engine_wrapper.py)
    -- SUMBER SAMA dengan is_offtopic_spam_suspected, TIDAK menambah API
    call baru. Dipakai buat override jalur is_quiz_ans/CTA (Block A) dan
    jalur category=="SHARING" (Block B) supaya komentar yang genuinely
    komplain/kesal/marah tidak ikut dibalas dengan nada apresiatif "terima
    kasih sudah setia" hanya karena kebetulan lolos heuristic sharing
    (looks_like_sharing/looks_like_quiz_answer) atau ke-default kategori
    SHARING (Poin 3 classifier, tanpa anchor produk jelas). Default False
    (fail-safe) supaya caller lama tetap jalan seperti sebelumnya.

    token_acc: BARU, opsional -- instance database_service.TokenAccumulator
    yang dibuat di processor.py (1 per komentar). Kalau diisi, SEMUA token
    usage dari generate/compliance-check/retry di fungsi ini DIAKUMULASI
    ke situ (bukan insert langsung per stage), lalu di-flush() SEKALI di
    akhir (sukses kirim reply) -> hasilnya 1 baris DB per komentar,
    bukan banyak baris per stage. Kalau None, fallback ke perilaku lama
    (insert langsung tiap stage lewat extract_and_log_token_usage).
    """

    comment_error_context = {
        "root_error": None,
        "stages":     [],
        "details":    []
    }
    # Selalu dideklarasikan di awal karena beberapa jalur (redirect/guard)
    # dapat melewati pengambilan riwayat thread.
    thread_history = ""

    if not brand_id:
        return

    # ======================================================
    # 1. INIT
    # ======================================================
    brand_config = load_brand_config(brand_id) or {}
    db_meta      = brand_config.get("metadata", {})

    change_raw = data.get("changes", [{}])[0]
    if isinstance(change_raw, str):
        try:
            change_raw = json.loads(change_raw)
        except Exception:
            log_reply_status(
                "UNKNOWN", "UNKNOWN", "UNKNOWN",
                REPLY_FAILED, "invalid_change_raw",
                error=str(change_raw)
            )
            return

    import json as _json
    change       = change_raw.get("value", {})
    raw_text     = change.get("text")
    comment_text = raw_text.strip() if raw_text else ""
    is_non_text  = not comment_text
    comment_id   = change.get("id")

    if not comment_id:
        set_error(comment_error_context, "missing_comment_id", "comment_id is empty")
        log_reply_status(
            "UNKNOWN", "UNKNOWN", "UNKNOWN",
            REPLY_FAILED, "missing_comment_id",
            error="comment_id is empty"
        )
        return

    tracking_id       = build_tracking_id(comment_id)
    media_id          = change.get("media", {}).get("id")
    username          = change.get("from", {}).get("username", "")
    parent_comment_id = change.get("parent_id", comment_id)

    if not media_id:
        log_reply_status(
            tracking_id, comment_id, username,
            REPLY_FAILED, "missing_media_id",
            error="media_id is empty"
        )
        log_final_outcome(
            tracking_id, comment_id, username, REPLY_FAILED,
            comment_text=comment_text,
            error="media_id is empty",
            brand_id=brand_id
        )
        return

    # ======================================================
    # 2. DUPLICATE PROTECTION
    # ======================================================
    with comment_lock:
        if comment_id in replied_comments_cache:
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_DUPLICATE, "duplicate_cache",
                detail="comment already processed",
                comment_text=comment_text
            )
            return
        replied_comments_cache[comment_id] = time_module.time()

    with comment_processing_lock(comment_id) as _distributed_lock_acquired:
        if not _distributed_lock_acquired:
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_DUPLICATE, "distributed_lock_held",
                detail="comment sedang diproses instance/proses lain (distributed lock SQL Server)",
                comment_text=comment_text
            )
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            return

        # ======================================================
        # 3. IDENTITAS BOT
        # ======================================================
        BOT_USERNAME = get_my_ig_username(long_access_token, brand_id)

        if not BOT_USERNAME:
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            set_error(comment_error_context, "bot_username_unresolved", "get_my_ig_username returned empty")
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_FAILED, "bot_username_unresolved",
                detail="cannot safely verify bot_already_replied without bot username, aborting to avoid blind duplicate"
            )
            return


        BOT_IG_ID = get_my_ig_id(
            brand_id,
            fallback=(brand_config.get("instagram") or {}).get("ig_user_id"),
        )
        if not BOT_IG_ID:
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            set_error(comment_error_context, "bot_ig_id_unresolved", "get_my_ig_id and config ig_user_id both empty")
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_FAILED, "bot_ig_id_unresolved",
                detail="cannot safely verify bot_already_replied without bot_ig_id, aborting to avoid blind duplicate"
            )
            return

        # ======================================================
        # 3.5. REPLY-THREAD GUARD (bot cuma nimbrung di reply-thread
        # kalau JELAS ditujukan ke bot (di-tag @bot_username di reply-nya),
        # bukan sekadar reply ke sesama user 
        # ======================================================
        is_reply = parent_comment_id != comment_id
        if is_reply:
            mentioned_in_reply = extract_mentioned_usernames(comment_text, exclude_username=None)
            bot_is_tagged = bool(BOT_USERNAME) and BOT_USERNAME.lower() in [m.lower() for m in mentioned_in_reply]
            if not bot_is_tagged:
                with comment_lock:
                    replied_comments_cache.pop(comment_id, None)
                log_reply_status(
                    tracking_id, comment_id, username,
                    REPLY_SKIPPED, "reply_thread_guard",
                    comment_text=comment_text,
                    detail=f"reply ke {parent_comment_id}, bot tidak di-tag -> skip, biarkan user saling balas"
                )
                return

        # ======================================================
        # 3b. DUPLICATE PROTECTION (cross-cek IG, sumber kebenaran asli)
        # ======================================================.
        if bot_already_replied_or_abort(comment_id, long_access_token, BOT_USERNAME, BOT_IG_ID, tracking_id, username, comment_text="", permalink="", stage="bot_already_replied_early"):
            return

        post, media_err_resp = _get_media_info_cached(media_id, long_access_token)

        if post is None:
            media_resp = media_err_resp
            media_error = media_resp.text if media_resp is not None else "Instagram did not return an error response"
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            set_error(comment_error_context, "get_media_failed", media_error)
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_FAILED, "get_media",
                comment_text=comment_text,
                error=media_error
            )
            log_final_outcome(
                tracking_id, comment_id, username, REPLY_FAILED,
                comment_text=comment_text,
                error=f"get_media failed: {media_error}",
                brand_id=brand_id
            )
            return

        post_published_at = format_post_timestamp(post.get("timestamp", ""))

        # Collab guard
        if post.get("username", "").lower() != BOT_USERNAME:
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_SKIPPED, "collab_guard",
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                detail="not owned post"
            )
            return

        # Self-reply guard
        if username.lower() == BOT_USERNAME:
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_SKIPPED, "self_reply_guard",
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                detail="self comment"
            )
            return

        # Resolve greet & closing sekali di sini
        greet   = get_metadata_value(db_meta.get("greetings"), gender or "default")
        closing = get_metadata_value(db_meta.get("closing_statement"))

        # ======================================================
        # NON-TEXT HANDLING (sticker/gif/emoji-only)
        # ======================================================
        if is_non_text:
            reply_message = random.choice([
                f"@{username} Halo {greet}, terima kasih atas responnya yaa 😊. {closing}",
                f"@{username} Halo {greet}, terima kasih sudah ikut meramaikan yaa 😊. {closing}",
                f"@{username} Halo {greet}, senang sekali kamu mampir dan ikut berinteraksi di sini 😊. {closing}",
            ])

            time_module.sleep(_reply_delay_seconds(change))
            # cek ulang TEPAT sebelum POST (setelah sleep) supaya celah race minimal
            if bot_already_replied_or_abort(comment_id, long_access_token, BOT_USERNAME, BOT_IG_ID, tracking_id, username, comment_text=comment_text, permalink=post.get("permalink", "")):
                return


            send_resp = requests.post(
                f"https://graph.instagram.com/v24.0/{comment_id}/replies",
                data={"message": reply_message, "access_token": long_access_token},
                timeout=30
            )

            if send_resp.status_code == 200:
                mark_bot_replied(comment_id)
            if send_resp.status_code != 200:
                with comment_lock:
                    replied_comments_cache.pop(comment_id, None)
                log_reply_status(
                    tracking_id, comment_id, username,
                    REPLY_IG_FAILED, "non_text_reply",
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    error=f"status={send_resp.status_code} body={send_resp.text}"
                )
                log_final_outcome(
                    tracking_id, comment_id, username, REPLY_IG_FAILED,
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    error=f"IG reply failed status={send_resp.status_code} body={sanitize_ig_error_body(send_resp.text)}",
                    brand_id=brand_id
                )
                return

            with comment_lock:
                replied_comments_cache[comment_id] = time_module.time()

            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_SUCCESS, "non_text_reply",
                confidence=1.0,
                detail="non-text auto reply sent"
            )
            log_final_outcome(
                tracking_id, comment_id, username, REPLY_SUCCESS,
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                confidence=1.0,
                brand_id=brand_id
            )

            cs_ans_date = now_wib()
            cs_rec_date = timestamp_to_wib(received_at) if received_at else cs_ans_date
            sla_seconds = int((cs_ans_date - cs_rec_date).total_seconds())

            insert_socmed_question(
                CustomerName=username.upper(),
                AccountName=f"https://www.instagram.com/{username}/",
                QuestionLink=post.get("permalink", ""),
                QuestionDate=cs_rec_date,
                CSReceiveDate=cs_rec_date,
                CSAnswerDate=cs_ans_date,
                Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
                Category=category,
                SubCategory=subcategory,
                SubCategoryDetail=subcat_detail,
                Note=notes,
                CustomerQuestion="NON_TEXT (STICKER/GIF)",
                CSAnswered=reply_message.upper(),
                TrafficGroup="1",
                Leads="NO",
                SocmedCategory="INSTAGRAM",
                SocmedSubCategory="COMMENT",
                NamaSocmed=db_meta.get("db_brand_name", brand_id.upper()),
                Product=None,
                Brand=db_meta.get("db_group", "GENERAL-GRP"),
                PegawaiID="Bot123_DSA",
                Logbook=None,
                LOB=db_meta.get("branch_code", "DEFAULT"),
                txtCreatedby="BOT_DSA",
                dtCreated=now_wib(),
                SLA=sla_seconds,
                SLARTH=sla_seconds,
                SLARTM=sla_seconds,
                txtKontakID=None,
                txtUpdatedBy=None,
                dtUpdated=None,
                txtCaseID=None,
                txtJenisInteraksi="INBOUND",
                txtKategoriInteraksi=interaksi_type if interaksi_type else "Informasi",
                txtStatusComplaint=None,
                txtNodataImage=None,
                txtSentiment=None,
                txtRoomId=None,
                QualifiedConfidenceScore=1.0,
                OverallStatus="no_rag",
                ReplyStatus="no_rag",
                ConfidenceSource="no_rag",
                tracking_id=tracking_id
            )
            return

        # ======================================================
        # 4. QUIZ / EVENT GUARD
        # ======================================================
        is_event      = detect_event_caption(post.get("caption", ""))
        if is_event and EVENT_REQUIRES_CTA and has_cta is False:
            logger.warning(
                f"[EVENT_FROM_CTA] regex event dibatalkan: analisis CTA bilang post tanpa CTA | "
                f"tracking_id={tracking_id}"
            )
            is_event = False
        quiz_keywords = db_meta.get("quiz_keywords", [])
        is_quiz_ans   = looks_like_quiz_answer(comment_text, quiz_keywords) or (
            looks_like_sharing(comment_text) and is_event
        )

        # ── CTA PARTICIPATION MARKER (dari engine_wrapper.py) ──
        cta_participation_confirmed = bool(notes) and "CTA_PARTICIPATION_COMPLIED" in notes

        # ======================================================
        # 4.5. CONTEXT RESOLUTION
        # ======================================================
        comment_text_for_detection = re.sub(
            rf"@{re.escape(BOT_USERNAME)}\b", "", comment_text, flags=re.IGNORECASE
        ).strip() if BOT_USERNAME else comment_text

        # ── PRODUCT VALIDATION GUARD (product + discontinued + family) ──
        if guard_context is None:
            logger.warning(
                f"[PRODUCT_GUARD] guard_context tidak dipass dari processor -- "
                f"fallback hitung ulang di handle_comment | tracking_id={tracking_id}"
            )

            thread_history = (
                get_thread_history(parent_comment_id, long_access_token)
                if parent_comment_id != comment_id
                else ""
            )
            guard_context = run_product_guard(
                comment_text_for_detection, brand_id, key, caption=post.get("caption", ""),
                thread_history=thread_history,
                username=username, tracking_id=tracking_id, token_acc=token_acc,
            )

        product_guard       = guard_context["product_guard"]
        discontinued_guard  = guard_context["discontinued_guard"]
        family_guard        = guard_context["family_guard"]
        guard_instruction    = guard_context["instruction"]
        has_relevant_guard   = guard_context.get("has_relevant_guard", False)

        if product_guard["has_unknown_product"]:
            logger.info(
                f"[PRODUCT_GUARD] tracking_id={tracking_id} | brand={brand_id} | "
                f"unknown={product_guard['unknown_terms']} | comment={comment_text[:150]}"
            )
        if discontinued_guard["has_discontinued_product"]:
            logger.info(
                f"[DISCONTINUED_PRODUCT_GUARD] tracking_id={tracking_id} | brand={brand_id} | "
                f"discontinued={discontinued_guard['discontinued_terms']} | comment={comment_text[:150]}"
            )
        if family_guard["has_family_mention"]:
            logger.info(
                f"[FAMILY_PRODUCT_GUARD] tracking_id={tracking_id} | brand={brand_id} | "
                f"matches={family_guard['matches']} | comment={comment_text[:150]}"
            )

        # ── MENTION/TAG DETECTION (programatik, bukan andalin LLM notice sendiri) ──
        mentioned_usernames = extract_mentioned_usernames(comment_text, exclude_username=BOT_USERNAME)

        # is_quiz_ans WAJIB disertai is_event: "jawaban kuis" tidak bermakna
        # kalau postingannya sendiri tidak punya kuis/program. Tanpa syarat ini,
        # is_quiz_ans bisa menyala sendirian (lihat log komentar
        # CMT-ACCOUNT_ID_PLACEHOLDER, "brand_3 mommy vanila stoknya ada?", dengan
        # is_event=False dan cta_participation_confirmed=False) dan menarik
        # blok GERBANG A-E (5.366 char) plus kedua modul aturan penuh
        # (16.323 char) ke prompt generate untuk satu pertanyaan stok biasa
        # (~6.000 token tanpa relevansi).
        # Risiko tambahan kalau is_event=False: baris di bawah menyuntikkan
        # no_program_fact ("caption TIDAK mengandung indikasi program") ke
        # prompt yang sama dengan blok gerbang partisipasi -- dua instruksi
        # yang saling bertabrakan.
        # cta_participation_confirmed berdiri sendiri (tidak ikut disyaratkan
        # is_event) karena CTA bisa ada di postingan yang bukan event, jadi itu
        # tetap bukti partisipasi yang sah tanpa caption event.
        if ((is_quiz_ans and is_event) or cta_participation_confirmed) and category not in ("PERBANDINGAN DG KOMPETITOR", "KELUHAN PRODUK", "PRODUCT KNOWLEDGE"):
            logger.info(
                f"[CONTEXT_RESOLVE] jalur=quiz_event | is_event={is_event} | "
                f"cta_participation_confirmed={cta_participation_confirmed} | "
                f"mentioned_usernames={mentioned_usernames} | "
                f"tracking_id={tracking_id} | comment={comment_text[:100]}"
            )

            if mentioned_usernames:
                mention_fact = (
                    f"[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                    f"komentar user ini men-tag {len(mentioned_usernames)} akun lain "
                    f"({', '.join('@' + u for u in mentioned_usernames)}). INI ADALAH "
                    f"partisipasi tag-teman CTA. JANGAN balas dengan kalimat generik "
                    f"apapun (mis. 'terima kasih sudah mampir dan ikut berkomentar') -- "
                    f"WAJIB terapkan LOGIKA DETEKSI PROGRAM/EVENT LANGKAH 3: apresiasi "
                    f"singkat + doakan beruntung dalam program/giveaway karena user SUDAH "
                    f"tag teman.] "
                )
            else:
                mention_fact = (
                    "[FAKTA TERVERIFIKASI SISTEM: komentar user ini TIDAK mengandung "
                    "tag akun lain apapun.] "
                )


            if is_negative_sentiment_suspected:
                sentiment_fact = (
                    "[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                    "komentar user ini SUDAH DIANALISIS dan terindikasi berisi KOMPLAIN/"
                    "KEKECEWAAN/KEMARAHAN yang genuine terhadap brand/produk/program -- "
                    "TERLEPAS apakah kata-katanya kebetulan mirip pola partisipasi/sharing "
                    "(mis. menyebut 'poin', 'ikut', 'dapet'). JANGAN kasih apresiasi/ucapan "
                    "'terima kasih sudah setia'/selamat apa pun. Minta maaf singkat atas "
                    "ketidaknyamanannya dan arahkan untuk menghubungi kami melalui DM "
                    "Instagram agar bisa ditindaklanjuti. JANGAN lanjut ke logika partisipasi "
                    "CTA/pujian di bawah ini.] "
                )
            else:
                sentiment_fact = ""

            period_status, period_info = detect_caption_period_status(
                post.get("caption", ""), now_wib()
            )
            logger.info(
                f"[PERIOD_CHECK] tracking_id={tracking_id} | status={period_status} | "
                f"info={period_info} | now={now_wib().isoformat()} | "
                f"caption_snippet={post.get('caption', '')[:300]!r}"
            )
            if period_status == "ENDED":
                period_fact = (
                    f"[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                    f"periode program di caption ini SUDAH BERAKHIR pada {period_info}. "
                    f"JANGAN kasih apresiasi 'semoga beruntung' seolah masih berjalan -- "
                    f"beri tahu customer dengan sopan bahwa periode sudah berakhir, tetap "
                    f"ucapkan terima kasih atas partisipasinya.] "
                )
            elif period_status == "NOT_STARTED":
                period_fact = (
                    f"[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                    f"periode program di caption ini BELUM MULAI, mulai {period_info}. "
                    f"Beri tahu customer program belum dimulai dan kapan mulainya sesuai "
                    f"caption.] "
                )
            else:
                period_fact = ""

            if not is_event:
                no_program_fact = (
                    "[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                    "caption postingan ini TIDAK mengandung indikasi program/giveaway/"
                    "kuis/challenge apa pun. JANGAN mengarang mekanisme partisipasi apa "
                    "pun (mis. 'tag teman', 'jawab kuis', syarat & ketentuan) yang TIDAK "
                    "disebutkan di caption. JANGAN ucapkan 'semoga beruntung' atau "
                    "kalimat sejenis yang mengasumsikan ada program yang sedang "
                    "berjalan. Balas cukup dengan apresiasi ringan atas minat/komentar "
                    "user, dan arahkan untuk terus memantau akun/postingan resmi kami "
                    "untuk info program yang berlaku.] "
                )
            else:
                no_program_fact = ""
        
            context_data = {
                "faq_context":    "cant_answer",
                "faq_confidence": 0.0,
                "override_facts": no_program_fact + mention_fact + sentiment_fact + period_fact,
                "pk_context": (
                    no_program_fact + mention_fact + sentiment_fact + period_fact +
                    # [TOKEN] Teks gerbang di bawah dipadatkan (~47% lebih pendek dari versi
                    # asli) dengan menghapus kata penekanan berulang dan contoh duplikat --
                    # semua 5 gerbang, semua syarat dan sub-kasus tetap dipertahankan utuh,
                    # cuma redaksinya diringkas. Diinjeksikan ke SETIAP komentar di postingan
                    # yang terdeteksi event/giveaway, jadi tiap karakter di sini dikali jumlah
                    # komentar pada postingan itu.
                    "[POSTINGAN SHARING/GIVEAWAY/CHALLENGE -- IKUTI GERBANG A-E BERURUTAN, "
                    "STOP begitu satu gerbang match, JANGAN lanjut ke gerbang berikutnya. "
                    "Dugaan awal sistem: komentar ini kemungkinan partisipasi/reaksi "
                    "program-giveaway-challenge -- ini BARU DUGAAN, verifikasi ulang lewat "
                    "gerbang di bawah, JANGAN langsung dipercaya. (Kecuali ada FAKTA "
                    "TERVERIFIKASI SISTEM soal sentimen negatif/status periode/bukan "
                    "program -- kalau ada, abaikan semua gerbang, ikuti fakta itu langsung.) "
                    "GERBANG A -- SPAM/JUDOL (cek pertama): ada kode/angka mencurigakan "
                    "nempel di sapaan (pola judi online, mis. 'juragan 98', 'bos 88') yang "
                    "BUKAN bagian CTA caption? -> balas pola aman-netral (Poin 16), TANPA "
                    "apresiasi/terima kasih apa pun. STOP. "
                    "GERBANG B -- NADA NEGATIF/KRITIK/BANDING: menyebut atribut produk/"
                    "brand dengan nada negatif/kritik/keluhan ringan, atau membandingkan & "
                    "lebih memilih brand lain? -> BUKAN pujian, JANGAN ikuti Poin 6-iv. "
                    "Balas tenang-netral: terima kasih atas masukan, jangan membantah/"
                    "defensif/jelekkan kompetitor, tutup emoticon ramah '😊🙏'. Ini belum "
                    "level komplain (bukan alur minta-maaf/arahkan-DM). STOP. "
                    "GERBANG C -- NIAT vs BUKTI PARTISIPASI (paling penting, sering salah "
                    "-- baca teliti): apakah user TERBUKTI sudah melakukan aksi CTA konkret "
                    "(tag teman/jawab kuis-vote dengan jawaban jelas/bilang 'sudah ikut')? "
                    "ATAU komentar ini cuma NIAT/PERTANYAAN ikut tanpa bukti aksi ('mau "
                    "ikutan', 'gimana caranya', atau gaya bahasa apa pun yang intinya niat "
                    "bukan sudah-ikut)? Kalau HANYA NIAT -> batalkan dugaan partisipasi, "
                    "JANGAN apresiasi-seolah-sudah-ikut/doakan beruntung -- perlakukan "
                    "sebagai PERTANYAAN INFO genuine: langsung ke GERBANG E (SKIP D), "
                    "jelaskan cara ikut dulu, apresiasi ringan boleh ditambah setelahnya. "
                    "GERBANG D -- KLASIFIKASI JENIS (hanya kalau C memastikan SUDAH ada "
                    "bukti aksi CTA, bukan niat): "
                    "- Pujian spesifik ke produk/konten TANPA partisipasi CTA -> ikuti "
                    "Poin 6-iv (parafrase pujian), jangan paksa ke Langkah 3. "
                    "- Partisipasi CTA konkret terbukti -> LOGIKA PROGRAM/EVENT LANGKAH 3 "
                    "(apresiasi selaras isi komentar + ajak tag kalau belum/doakan "
                    "beruntung kalau sudah, tetap ikuti FAKTA STATUS PERIODE). "
                    "- Merujuk tokoh/momen spesifik di caption -> apresiasi singkat "
                    "merujuk momen itu. "
                    "GERBANG E -- PERTANYAAN/INFO genuine (juga tujuan dari C kalau "
                    "niat-only): bukan pujian spesifik maupun partisipasi nyata, tapi "
                    "pertanyaan/permintaan info apa pun topiknya (promo/hadiah/cara ikut/"
                    "stok/pengetahuan produk) -> jawab dulu pakai pengetahuan produk umum "
                    "(OTORITAS PENGETAHUAN -- kamu AHLI PRODUK, jangan mengaku tidak tahu) "
                    "atau Poin 2/3/4 untuk stok/promo, baru apresiasi singkat setelahnya "
                    "-- jangan paksa ke 6-iv/Langkah 3, jangan diabaikan hanya karena "
                    "tidak ada RAG. KHUSUS kalau ditanya CARA IKUT program: WAJIB sebutkan "
                    "langkah konkret disadur ULANG dari caption (baca & ringkas, JANGAN "
                    "cuma 'cek captionnya ya' tanpa isi -- itu jawaban kosong, DILARANG). "
                    "Kalau caption memang tidak punya rincian, baru boleh arahkan cek "
                    "caption/DM sebagai pengecualian. "
                    "SEMUA GERBANG: jangan pakai kalimat template kosong ('terima kasih "
                    "sudah mampir') -- wajib nyambung konkret ke isi komentar. Jangan "
                    "sebut/redirect brand lain. Jangan tanya keluhan/data apa pun.]"
                    # guard_instruction TIDAK ditempel di sini: sudah ditambahkan sekali
                    # sebagai blok "=== ATURAN PRODUK ===" saat context_parts dirakit.
                ),
                "pk_confidence": 1.0,
                "confidence":    1.0,
                "status":       "no_rag",
                "reply_status": "no_rag",
                "qualified_confidence": 1.0,      
                "confidence_quality":   "high",   
                "confidence_source":    "no_rag"
            }
            # confidence=1.0 SENGAJA: jalur ini tidak memanggil search_context(),
            # jadi tidak ada angka RAG asli untuk dipakai.

        elif category == "SHARING":
            logger.info(
                f"[CONTEXT_RESOLVE] jalur=sharing | via=gemini_category | "
                f"tracking_id={tracking_id} | comment={comment_text[:100]}"
            )

            gemini_client_classify = get_gemini_client(key)
            try:
                prompt_mod_for_sanitize = importlib.import_module(
                    f"brands.{brand_id}.prompts.comment_prompts"
                )
            except Exception:
                prompt_mod_for_sanitize = None
            praise_reply_style = (
                getattr(prompt_mod_for_sanitize, "PRAISE_REPLY_STYLE", "")
                if prompt_mod_for_sanitize else ""
            )
            # SATU call gabungan (klasifikasi pujian + generate
            # balasan sekaligus) menggantikan 2 call terpisah (detect_specific_praise
            # + generate_praise_reply) -- sebelumnya SELALU 1 call, dan kadang 2
            # call kalau ada pujian spesifik. Sekarang SELALU 1 call untuk kedua
            # kasus (pola sama seperti merge CTA+classify di tempat lain).
            has_specific_praise, jawaban_ai, praise_response = detect_and_generate_praise_reply(
                comment_text, greet, closing, guard_instruction,
                gemini_client_classify, brand_config["model"]["name"],
                caption=post.get("caption", ""),
                opening=get_greeting_prefix(brand_id),
                allow_light_reaction=PRAISE_LIGHT_REACTION,
                brand_rules=_brand_short_rules(brand_id, greet),
                reply_style=praise_reply_style,
            )
            # Emoji saja (fastpath tanpa classify) tidak boleh jatuh ke generate aturan penuh.
            if not (has_specific_praise and jawaban_ai) and "TRIVIAL_REACTION_FASTPATH" in str(notes or ""):
                try:
                    jawaban_ai = TRIVIAL_REACTION_TEMPLATE.format(
                        opening=get_greeting_prefix(brand_id), greet=greet, closing=closing or "",
                    ).strip()
                except Exception:
                    jawaban_ai = f"{get_greeting_prefix(brand_id)} {greet}, terima kasih banyak atas dukungannya ya."
                has_specific_praise = True
                logger.info(f"[TRIVIAL_REACTION_FASTPATH] tracking_id={tracking_id} | praise tidak membalas -> template, tanpa generate")
            logger.info(
                f"[PRAISE_CLASSIFIER] tracking_id={tracking_id} | "
                f"has_specific_praise={has_specific_praise} | comment={comment_text[:100]}"
            )
            if token_acc is not None and praise_response is not None:
                token_acc.add(praise_response, stage="praise_classify_generate")

            if has_specific_praise:
                if jawaban_ai:
                    sanitize_fn = getattr(prompt_mod_for_sanitize, "sanitize_response", None) if prompt_mod_for_sanitize else None
                    jawaban_clean = re.sub(rf"@{re.escape(username)}", "", jawaban_ai, flags=re.IGNORECASE).strip()
                    if sanitize_fn:
                        jawaban_clean = sanitize_fn(jawaban_clean)
                    reply_message = f"@{username} {jawaban_clean}"

                    time_module.sleep(_reply_delay_seconds(change))
                    # cek ulang TEPAT sebelum POST (setelah sleep) supaya celah race minimal
                    if bot_already_replied_or_abort(comment_id, long_access_token, BOT_USERNAME, BOT_IG_ID, tracking_id, username, comment_text=comment_text, permalink=post.get("permalink", "")):
                        return

                    send_resp = requests.post(
                        f"https://graph.instagram.com/v24.0/{comment_id}/replies",
                        data={"message": reply_message, "access_token": long_access_token},
                        timeout=30
                    )

                    if send_resp.status_code == 200:
                        mark_bot_replied(comment_id)
                    if send_resp.status_code != 200:
                        with comment_lock:
                            replied_comments_cache.pop(comment_id, None)
                        log_reply_status(
                            tracking_id, comment_id, username,
                            REPLY_IG_FAILED, "praise_reply_send",
                            comment_text=comment_text, permalink=post.get("permalink", ""),
                            error=f"status={send_resp.status_code} body={send_resp.text}"
                        )
                        log_final_outcome(
                            tracking_id, comment_id, username, REPLY_IG_FAILED,
                            comment_text=comment_text, permalink=post.get("permalink", ""),
                            error=f"IG reply failed status={send_resp.status_code} body={sanitize_ig_error_body(send_resp.text)}", brand_id=brand_id
                        )
                        return

                    with comment_lock:
                        replied_comments_cache[comment_id] = time_module.time()

                    log_reply_status(
                        tracking_id, comment_id, username, REPLY_SUCCESS, "praise_reply_sent",
                        confidence=1.0, comment_text=comment_text, permalink=post.get("permalink", "")
                    )
                    log_final_outcome(
                        tracking_id, comment_id, username, REPLY_SUCCESS,
                        comment_text=comment_text, permalink=post.get("permalink", ""),
                        confidence=1.0, brand_id=brand_id
                    )

                    cs_ans_date = now_wib()
                    cs_rec_date = timestamp_to_wib(received_at) if received_at else cs_ans_date
                    sla_seconds = int((cs_ans_date - cs_rec_date).total_seconds())

                    insert_socmed_question(
                        CustomerName=username.upper(),
                        AccountName=f"https://www.instagram.com/{username}/",
                        QuestionLink=post.get("permalink", ""),
                        QuestionDate=cs_rec_date, CSReceiveDate=cs_rec_date, CSAnswerDate=cs_ans_date,
                        Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
                        Category=category, SubCategory=subcategory, SubCategoryDetail=subcat_detail, Note=notes,
                        CustomerQuestion=comment_text, CSAnswered=reply_message.upper(),
                        TrafficGroup="1", Leads="NO", SocmedCategory="INSTAGRAM", SocmedSubCategory="COMMENT",
                        NamaSocmed=db_meta.get("db_brand_name", brand_id.upper()), Product=None,
                        Brand=db_meta.get("db_group", "GENERAL-GRP"), PegawaiID="Bot123_DSA", Logbook=None,
                        LOB=db_meta.get("branch_code", "DEFAULT"), txtCreatedby="BOT_DSA", dtCreated=now_wib(),
                        SLA=sla_seconds, SLARTH=sla_seconds, SLARTM=sla_seconds,
                        txtKontakID=None, txtUpdatedBy=None, dtUpdated=None, txtCaseID=None,
                        txtJenisInteraksi="INBOUND", txtKategoriInteraksi=interaksi_type or "Informasi",
                        txtStatusComplaint=None, txtNodataImage=None, txtSentiment=None, txtRoomId=None,
                        QualifiedConfidenceScore=1.0, OverallStatus="no_rag",
                        ReplyStatus="no_rag", ConfidenceSource="no_rag",
                        tracking_id=tracking_id
                    )
                    if token_acc is not None:
                        token_acc.username = username
                        token_acc.flush(jenis="comment", prompt_input=comment_text, prompt_output=reply_message)
                    return  

            # kalau bukan pujian spesifik (atau generate_praise_reply gagal),
            # lanjut jalur lama seperti biasa
            context_data = {
                "faq_context":    "cant_answer",
                "faq_confidence": 0.0,
                "pk_context": (
                    "[POSTINGAN SHARING/GIVEAWAY/CHALLENGE -- WAJIB BACA ISI KOMENTAR USER "
                    "APA ADANYA SEBELUM MEMBALAS. "
                    "CEK DULU GERBANG SPAM/JUDOL (paling prioritas): komentar mengandung kode/ "
                    "angka mencurigakan menempel di sapaan (pola judi online, mis. 'juragan 98', "
                    "'juragan 99', 'bos 88', sejenisnya) yang BUKAN bagian CTA caption eksplisit? "
                    "Kalau ya, balas singkat-sopan-netral sesuai UNIVERSAL_BOT_RULES Poin 16 (POLA "
                    "AMAN: 'akun kami berfokus pada informasi seputar produk dan layanan brand "
                    "kami ya'), JANGAN apresiasi/terima kasih apapun, JANGAN lanjut ke (a)/(b)/(c) "
                    "di bawah. "
                    "Kalau lolos gerbang di atas, nilai isi komentar user, lalu pilih SATU: "
                    "(a) CERITA/PENGALAMAN POSITIF atau PUJIAN (rasa/kualitas/konten) -> berikan "
                    "apresiasi hangat & tulus yang NYAMBUNG dengan isi cerita/pujian spesifik "
                    "user (bukan kalimat template kosong seperti 'terima kasih sudah mampir'), "
                    "ikuti Poin 6-iii/6-iv UNIVERSAL_BOT_RULES sesuai jenisnya. "
                    "(b) KRITIK/KELUHAN RINGAN atau MEMBANDINGKAN & LEBIH MEMILIH produk/brand "
                    "LAIN (mis. 'nggak enak', 'kurang worth it dibanding produk sebelah', "
                    "'bagusan produk X') -> INI BUKAN PUJIAN, JANGAN pakai pola 'senang mendengar/ "
                    "mengetahui {greet} suka/menikmati...' (kontradiktif dengan isi kritik). Balas "
                    "TENANG-SOPAN-NETRAL sesuai D-NEGATIF: terima kasih dan akui aspek spesifik "
                    "yang dikritik beserta arah penilaiannya sebagai persepsi user, jangan membantah "
                    "isi kritik, jangan defensif, jangan balik menjelekkan kompetitor, gunakan emoticon ramah diakhir kalimat '😊🙏'. Belum level "
                    "komplain serius -> tetap nada netral singkat, BUKAN alur minta-maaf/arahkan-DM. "
                    "(c) KOMPLAIN SERIUS/melaporkan sesuatu SALAH/TIDAK BERES terkait "
                    "produk/program (bukan sekadar kritik ringan/perbandingan) -> mohon maaf "
                    "singkat atas ketidaknyamanan, arahkan DM Instagram resmi, jangan konfirmasi/ "
                    "bantah isi laporan, nada serius-tapi-ramah (bukan antusias), JANGAN apresiasi. "
                    "(d) PERTANYAAN/PERMINTAAN INFO genuine (apapun topiknya, mis. kecocokan "
                    "untuk diet/kondisi tertentu, kandungan, promo, stok) -> jawab pertanyaannya "
                    "dulu pakai OTORITAS PENGETAHUAN/UNIVERSAL_BOT_RULES Poin 2/3/4 sesuai isi, "
                    "apresiasi boleh ditambah singkat setelahnya, bukan menggantikan jawaban. "
                    "(e) JAWABAN/PARTISIPASI TEBAKAN ATAU TANTANGAN SESUAI CAPTION -- baca dulu "
                    "CAPTION postingan ini (tersedia di bagian lain prompt): kalau caption "
                    "mengajukan tebakan/tantangan/permintaan hitung-menghitung (mis. 'tebak ada "
                    "berapa X di foto ini'), dan komentar user SECARA SUBSTANSI adalah upaya "
                    "menjawabnya (mis. menyebut angka/hasil hitungan), meski dibungkus cerita/nada "
                    "antusias -> JANGAN pakai pola (a) cerita/pujian generik. Apresiasi SPESIFIK "
                    "terhadap UPAYA MENJAWAB tersebut (mis. 'wah teliti sekali', 'sudah dihitung "
                    "detail ya'), JANGAN konfirmasi benar/salah jawabannya kalau tidak ada data "
                    "pasti jumlah yang benar, JANGAN pura-pura ini sekadar cerita personal biasa. "
                    "JANGAN sebut atau redirect ke brand/produk lain. "
                    "JANGAN sebut nama program/fitur/istilah loyalty apa pun, "
                    "KECUALI KOMENTAR USER SENDIRI (bukan caption) secara eksplisit menyinggungnya lebih dulu. "
                    "TIDAK BOLEH menyisipkan istilah program yang tak relevan. "
                    "JANGAN tanya keluhan atau data sensitif apa pun secara detail di kolom "
                    "komentar publik.]"
                    # guard_instruction TIDAK ditempel di sini (lihat catatan jalur PROGRAM).
                ),
                "pk_confidence": 1.0,
                "confidence":    1.0,
                "status":       "no_rag",
                "reply_status": "no_rag",
                "qualified_confidence": 1.0,
                "confidence_quality":   "high",
                "confidence_source":    "no_rag"
                }
            # confidence=1.0 SENGAJA, sama seperti jalur quiz/event.

        else:
            logger.info(
                f"[PRODUCT_DETECT] Pre-processing | tracking_id={tracking_id} | "
                f"bot={BOT_USERNAME} | original={comment_text[:100]} | "
                f"stripped={comment_text_for_detection[:100]}"
            )

            if ENABLE_PRODUCT_REDIRECT:
                detected_brand_id, detect_score, is_other_product, via_explicit = \
                    _detect_complaint_product(comment_text_for_detection, brand_id)

                if is_other_product and via_explicit:
                    if _is_brand_in_mapping(detected_brand_id):
                        logger.info(
                            f"[PRODUCT_DETECT] via=explicit | detected={detected_brand_id} | "
                            f"in_mapping=True | action=redirect | tracking_id={tracking_id}"
                        )
                        redirected = _handle_redirect_comment(
                            comment_id, username, comment_text, post.get("permalink", ""),
                            greet, detected_brand_id, detect_score, via_explicit,
                            long_access_token, tracking_id, brand_id
                        )
                        if redirected:
                            with comment_lock:
                                replied_comments_cache[comment_id] = time_module.time()
                        return
                    else:
                        logger.info(
                            f"[PRODUCT_DETECT] via=explicit | detected={detected_brand_id} | "
                            f"in_mapping=False | action=skip | tracking_id={tracking_id}"
                        )
                else:
                    logger.info(
                        f"[PRODUCT_DETECT] via_explicit={via_explicit} | is_other={is_other_product} | "
                        f"action=treat_own_product | tracking_id={tracking_id}"
                    )
            else:
                logger.info(
                    f"[PRODUCT_DETECT] Redirect feature disabled (ENABLE_PRODUCT_REDIRECT=False) | "
                    f"tracking_id={tracking_id} | comment={comment_text_for_detection[:100]}"
                )

            if "thread_history" not in locals():
                thread_history = (
                    get_thread_history(parent_comment_id, long_access_token)
                    if parent_comment_id != comment_id
                    else ""
                )

            rag_thread_history = _thread_history_for_rag(thread_history, BOT_USERNAME)
            query_for_rag = f"{rag_thread_history} {comment_text}".strip()
            is_reply      = parent_comment_id != comment_id

            user_mentioned_products = detect_products_in_text(comment_text_for_detection, brand_id)
            NO_PRODUCT_SIGNAL_CATEGORIES = ("SHARING", "LAIN-LAIN", "UCAPAN TERIMA KASIH")
            allow_caption_anchor = bool(user_mentioned_products) or category not in NO_PRODUCT_SIGNAL_CATEGORIES
            enrich_enabled = bool(user_mentioned_products) or category not in NO_PRODUCT_SIGNAL_CATEGORIES

            caption_products = (
                detect_products_in_text(post.get("caption", ""), brand_id)
                if not user_mentioned_products and allow_caption_anchor else []
            )
            anchor_products = user_mentioned_products or caption_products

            if anchor_products:
                logger.info(
                    f"[PRODUCT_ANCHOR] tracking_id={tracking_id} | "
                    f"source={'user' if user_mentioned_products else 'caption'} | "
                    f"matched={anchor_products}"
                )
                context_data = search_context(query_for_rag, brand_id=brand_id, pk_product_filter=anchor_products,
                                               enrich_enabled=enrich_enabled,
                                               product_status=guard_context.get("product_status"))
            else:
                logger.info(f"[PRODUCT_ANCHOR] tracking_id={tracking_id} | no anchor found, PK retrieval blocked")
                context_data = search_context(query_for_rag, brand_id=brand_id, pk_product_filter=[],
                                               enrich_enabled=enrich_enabled,
                                               product_status=guard_context.get("product_status"))

            # ── GERBANG STATUS PRODUK DI JALUR RAG ──
            # rag_service MEMBUANG item retrieval yang topiknya milik SKU
            # discontinued (berapa pun confidence-nya) dan, kalau ada, memakai item
            # SKU aktif sebagai pengganti dari kandidat yang SAMA -- tanpa retrieval
            # tambahan. Di sini hasilnya diterjemahkan jadi instruksi SINGKAT ke model.
            #
            # Kenapa perlu: tanpa instruksi ini model tidak tahu kenapa konteksnya
            # berubah, sehingga bisa diam soal status produk padahal customer
            # menanyakannya -- contoh: FAQ "Berapa Harga brand_3 Mommy Almond
            # Soya?" lolos dengan confidence 0.9049 dan mengutip harga lama,
            # padahal SKU itu sudah discontinued.
            #
            # Dibatasi 3 nama supaya tidak menggembungkan prompt, dan hanya
            # muncul kalau gerbangnya memang kena -- komentar biasa nol tambahan.
            _rag_disc_all = context_data.get("discontinued_topics") or []
            _rag_sub  = context_data.get("substituted_active") or []

            # ── SARING RELEVANSI SEBELUM DIPAKAI ──
            # Retrieval ikut menarik FAQ milik SKU LAIN, jadi gerbang status
            # bisa membuang SKU yang TIDAK ditanyakan customer. Kalau nama itu
            # diteruskan apa adanya, pertanyaan tentang Lactamom dijawab dengan
            # status Mommy -- persis kasus komentar "brand_3 Lactamom Almond
            # Soya masih tersedia?" yang dibalas "sudah tidak tersedia" padahal
            # yang mati adalah Mommy Almond Soya.
            #
            # Sebuah SKU dianggap relevan kalau:
            #   - ADA anchor  : SKU harus SEGARIS dengan salah satu anchor --
            #     anchor induk dari SKU, atau SKU induk dari anchor. Kalau
            #     keduanya hanya BERSAUDARA (saling bukan subset), itu produk
            #     lain dan statusnya tidak boleh ikut. Ini juga menutup kasus
            #     komentar yang menyebut produk LEBIH SPESIFIK dari SKU mati:
            #     "brand_3 mommy UHT almond soya" memuat seluruh token
            #     "brand_3 mommy almond soya", padahal UHT lini berbeda.
            #   - TANPA anchor: hanya kalau seluruh token SKU benar-benar
            #     disebut di komentar.
            # Lewat anchor inilah komentar bertipo tetap tertangkap, tanpa
            # fuzzy matching dan tanpa retrieval tambahan.
            # Tokenizer diambil dari paket status yang SUDAH dikirim guard,
            # jadi tidak ada aturan tokenisasi kedua yang bisa menyimpang.
            _status_pkg = (guard_context or {}).get("product_status") or {}
            _tok = _status_pkg.get("tokenize")
            _rag_disc = list(_rag_disc_all)
            if _rag_disc_all and callable(_tok):
                try:
                    _ctext_tokens = set(cast(Any, _tok(comment_text or "")) or [])
                    _anchor_token_sets = [
                        set(cast(Any, _tok(a)) or []) for a in (anchor_products or []) if _tok(a)
                    ]
                    _relevant = []
                    for _name in _rag_disc_all:
                        _sku_tokens = set(cast(Any, _tok(_name)) or [])
                        if not _sku_tokens:
                            continue
                        if (
                            any(
                                _a.issubset(_sku_tokens) or _sku_tokens.issubset(_a)
                                for _a in _anchor_token_sets
                            )
                            if _anchor_token_sets
                            else _sku_tokens.issubset(_ctext_tokens)
                        ):
                            _relevant.append(_name)
                    _rag_disc = _relevant
                except Exception:
                    logger.warning(
                        f"[RAG_STATUS_RELEVANCE_FAILED] tracking_id={tracking_id} | "
                        f"saringan relevansi gagal, pakai daftar apa adanya",
                        exc_info=True,
                    )
                    _rag_disc = list(_rag_disc_all)

            _rag_disc_ignored = [n for n in _rag_disc_all if n not in _rag_disc]
            if _rag_disc_ignored:
                logger.info(
                    f"[RAG_STATUS_GATE_IRRELEVANT] tracking_id={tracking_id} | "
                    f"brand={brand_id} | diabaikan={_rag_disc_ignored} | "
                    f"anchor={anchor_products} | comment={comment_text[:150]} | "
                    f"SKU dibuang dari retrieval tapi BUKAN yang ditanyakan customer"
                )

            if _rag_disc:
                # Pertahankan keputusan status dari retrieval agar tidak hilang
                # ketika request dirutekan ke handle_fallback(). Ini hanya nama
                # SKU yang dibuang RAG status gate DAN relevan dengan pertanyaan.
                guard_context = dict(guard_context or {})
                guard_context["rag_discontinued_topics"] = list(_rag_disc)
            if _rag_disc:
                logger.info(
                    f"[RAG_STATUS_GATE] tracking_id={tracking_id} | brand={brand_id} | "
                    f"dropped_discontinued={_rag_disc} | substituted_active={_rag_sub} | "
                    f"status_substituted={context_data.get('status_substituted')} | "
                    f"comment={comment_text[:150]}"
                )
                _disc_names = ", ".join(_rag_disc[:3])
                if _rag_sub:
                    guard_instruction += (
                        f"\n\nSTATUS PRODUK (dari data katalog, WAJIB dipatuhi): "
                        f"{_disc_names} SUDAH TIDAK DIPRODUKSI. Sampaikan itu SEKALI "
                        f"dengan sopan, DILARANG menyebut angka harga/stok produk "
                        f"tersebut, lalu lanjut jawab pertanyaan customer untuk varian "
                        f"yang masih tersedia: {', '.join(_rag_sub[:3])} -- gunakan data "
                        f"di konteks, jangan mengarang angka."
                    )
                else:
                    guard_instruction += (
                        f"\n\nSTATUS PRODUK (dari data katalog, WAJIB dipatuhi): "
                        f"{_disc_names} SUDAH TIDAK DIPRODUKSI. Sampaikan dengan sopan "
                        f"dan DILARANG menyebut angka harga/stok produk tersebut. "
                        f"Arahkan ke varian lain yang tersedia di konteks, atau ke "
                        f"DM/CS resmi kalau tidak ada."
                    )

            # ── Inject product guard + discontinued guard + family guard ke jalur RAG juga ──
            # ── Simpan guard_instruction terpisah, JANGAN dicampur ke pk_context ──
            is_discontinued_rescue_case = (
            discontinued_guard["has_discontinued_product"]
            and not guard_context.get("catalog_cold_start")
            and context_data.get("status") in ("no_data", "below_threshold")
            )

            # ── SHORT-CIRCUIT: discontinued + katalog aktif brand ini KOSONG ──
            active_catalog_empty = is_discontinued_rescue_case and not guard_context.get("active_catalog")
            _disc_template_first = bool(
                DISCONTINUED_TEMPLATE_FIRST
                and discontinued_guard["has_discontinued_product"]
                and discontinued_guard.get("customer_message_template")
                and not guard_context.get("catalog_cold_start")
                and not has_cta
            )
            _shortcut_tag = (
                "discontinued_empty_catalog_shortcut" if active_catalog_empty
                else "discontinued_template_first"
            )
            if active_catalog_empty or _disc_template_first:
                logger.info(
                    f"[DISCONTINUED_SHORTCIRCUIT] tracking_id={tracking_id} | brand={brand_id} | "
                    f"terms={discontinued_guard['discontinued_terms']} | katalog aktif kosong -> "
                    f"langsung fallback, skip generate+compliance"
                )
                set_error(comment_error_context, _shortcut_tag,
                        "discontinued product -- shortcut ke template/fallback tanpa generate")
                log_reply_status(
                    tracking_id, comment_id, username,
                    REPLY_FALLBACK, _shortcut_tag,
                    confidence=1.0, comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    detail=f"terms={discontinued_guard['discontinued_terms']}"
                )
                return handle_fallback(
                    data=data, key=key, long_access_token=long_access_token,
                    label="comment", category=category, subcategory=subcategory,
                    subcat_detail=subcat_detail, notes=notes, received_at=received_at,
                    brand_id=brand_id, interaksi_type=interaksi_type, gender=gender,
                    source=_shortcut_tag, confidence_score=1.0,
                    rag_status="no_rag", guard_context=guard_context, api_key=key,
                    token_acc=token_acc,
                    is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                    already_locked=True,
                    has_cta=has_cta,
                )

            if has_relevant_guard and (
                context_data.get("status") == "no_data" or is_discontinued_rescue_case
            ):
                context_data["status"] = "no_rag"
                context_data["reply_status"] = "no_rag"
                context_data["confidence_source"] = "guard_instruction"
                context_data["confidence"] = 1.0
                context_data["qualified_confidence"] = 1.0
                context_data["confidence_quality"] = "high"

            logger.info(
                f"[RAG] tracking_id={tracking_id} | "
                f"PK={safe_confidence(context_data.get('pk_confidence', 0.0))} | "
                f"FAQ={safe_confidence(context_data.get('faq_confidence', 0.0))} | "
                f"FINAL={safe_confidence(context_data.get('confidence', 0.0))} | "
                f"STATUS={context_data.get('status')} | "
                f"REPLY_STATUS={context_data.get('reply_status')}"
            )

        # ======================================================
        # Resolve thread_history & query_for_rag untuk jalur sharing/kuis
        # ======================================================
        if "thread_history" not in locals():
            thread_history = (
                get_thread_history(parent_comment_id, long_access_token)
                if parent_comment_id != comment_id
                else ""
            )
        if "query_for_rag" not in locals():
            questions     = split_questions(comment_text)
            user_query    = " ".join(questions) if questions else comment_text
            rag_thread_history = _thread_history_for_rag(thread_history, BOT_USERNAME)
            query_for_rag = f"{rag_thread_history} {user_query}" if rag_thread_history else user_query

        faq_context      = context_data.get("faq_context", "cant_answer")
        pk_context       = context_data.get("pk_context", "cant_answer")
        override_facts   = context_data.get("override_facts", "")
        pinned_facts = _resolve_pinned_facts(
            brand_config, brand_id, category, subcategory
        )
        if pinned_facts:
            override_facts = f"{override_facts}{pinned_facts}"
            logger.info(
                "[PINNED_FACTS] applied | tracking_id=%s | brand=%s | category=%s | subcategory=%s",
                tracking_id, brand_id, category, subcategory,
            )
        faq_confidence   = context_data.get("faq_confidence", 0.0)
        pk_confidence    = context_data.get("pk_confidence", 0.0)
        confidence_score      = context_data.get("confidence", 0.0)              # raw, tetap dipakai untuk ConfidenceScore
        qualified_confidence  = context_data.get("qualified_confidence", 0.0)    # baru
        confidence_quality    = context_data.get("confidence_quality", "none")
        rag_status = context_data.get("status", "no_data")
        # reply_status adalah keputusan FINAL "lanjut generate jawaban
        # atau reroute ke handle_fallback()". Nilai yang mungkin:
        #   - "rag"      : match RAG asli, quality cukup (medium/high) -> lanjut ke Gemini
        #   - "no_rag"   : jalur quiz/event/sharing, ATAU RAG gagal tapi diselamatkan
        #                  guard instruction -- valid, tapi bukan hasil RAG murni,
        #                  tetap lanjut ke Gemini pakai context/instruction yang ada
        #   - "fallback" : RAG gagal / quality rendah TANPA guard instruction apapun
        #                  -> ke handle_fallback()
        # Default "fallback" kalau field ini tidak ada sama sekali (fail-safe).
        reply_status = context_data.get("reply_status", "fallback")
        confidence_source = context_data.get(
            "confidence_source",
            "rag" if reply_status == "rag" else "no_rag"
        )

        context_parts = []
        critic_priority_parts = []
        if pk_context != "cant_answer":
            context_parts.append(f"=== PRODUCT KNOWLEDGE ===\n{pk_context}")
        if faq_context != "cant_answer":
            context_parts.append(f"=== FAQ ===\n{faq_context}")
        if guard_instruction:
            _guard_part = f"=== ATURAN PRODUK (SELALU BERLAKU) ===\n{guard_instruction}"
            context_parts.append(_guard_part)
            critic_priority_parts.append(_guard_part)
        if is_offtopic_spam_suspected:
            _offtopic_part = (
                "[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                "komentar ini SUDAH DIKONFIRMASI oleh tahap klasifikasi sebagai "
                "off-topic/tidak relevan dengan konteks postingan (lihat Poin 16 "
                "UNIVERSAL_BOT_RULES). JANGAN re-analisis relevansinya dari awal -- "
                "langsung ikuti instruksi 'KALAU TERINDIKASI OFF-TOPIC' di Poin 16: "
                "set is_offtopic_spam_suspected=true, JANGAN balas dengan nada "
                "apresiatif/merayakan, dan gunakan POLA AMAN yang mengarahkan "
                "kembali ke topik produk/brand.]"
            )
            context_parts.append(_offtopic_part)
            critic_priority_parts.append(_offtopic_part)
        context = "\n\n".join(context_parts) if context_parts else "cant_answer"
        # Konteks untuk critic: aturan guard/fakta sistem DULU, baru PK/FAQ, karena
        # critic memotong konteks di COMPLIANCE_CONTEXT_CHARS (urutan lama menaruh
        # guard paling belakang sehingga sering terpotong habis).
        _critic_priority_set = set(critic_priority_parts)
        critic_context = "\n\n".join(
            critic_priority_parts + [p for p in context_parts if p not in _critic_priority_set]
        ) if context_parts else "cant_answer"

        # ======================================================
        # 8. RAG FAIL / QUALITY RENDAH → FALLBACK
        # ======================================================
        if not context or context == "cant_answer" or reply_status == "fallback":
            set_error(comment_error_context, "rag_fallback", "RAG returned cant_answer or low-quality match")
            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_FALLBACK, "rag_fallback",
                confidence=confidence_score,
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                detail=(
                    f"RAG cant_answer or fallback | status={rag_status} | "
                    f"reply_status={reply_status} | quality={confidence_quality} | "
                    f"qualified_confidence={qualified_confidence}"
                )
            )
            log_final_outcome(
                tracking_id, comment_id, username, REPLY_FALLBACK,
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                confidence=confidence_score,
                brand_id=brand_id
            )

            return handle_fallback(
                data=data, key=key, long_access_token=long_access_token,
                label="comment", category=category, subcategory=subcategory,
                subcat_detail=subcat_detail, notes=notes, received_at=received_at,
                brand_id=brand_id, interaksi_type=interaksi_type, gender=gender,
                source="after_not_complaint", confidence_score=confidence_score,
                rag_status=rag_status, guard_context=guard_context, api_key=key,
                token_acc=token_acc,
                is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                already_locked=True,
                has_cta=has_cta,
            )

        # ======================================================
        # 9. GENERATE JAWABAN
        # ======================================================
        gemini_client = None
        try:
            gemini_client = get_gemini_client(key)

            prompt_mod  = importlib.import_module(f"brands.{brand_id}.prompts.comment_prompts")
            sanitize_fn = getattr(prompt_mod, "sanitize_response", None)

            prompt = prompt_mod.comment_answer(
            caption=post.get("caption", ""),
            username=username,
            comment_text=comment_text,
            thread_history=thread_history,
            category=category,
            subcategory=subcategory,
            subcat_detail=subcat_detail,
            notes=notes,
            context=context,
            confidence_score=confidence_score,
            parent_comment_id=parent_comment_id,
            brand_id=brand_id,
            greet=greet,
            closing=closing,
            rag_status=rag_status,
            post_published_at=post_published_at   
        )

            hard_fact_overrides = getattr(prompt_mod, "HARD_FACT_OVERRIDES", "")
            if hard_fact_overrides and hard_fact_overrides.strip() not in prompt:
                prompt = f"{prompt}\n\n{hard_fact_overrides}"

            # ── OPTIMASI TOKEN: UNIVERSAL_BOT_RULES_STATIC di-cache via
            # Gemini CachedContent, bukan dikirim ulang penuh tiap request.
            # Kalau caching gagal eligible/error, get_cached_content_name
            # return None dan kita fallback ke penyisipan manual (rules ditempel
            # langsung ke prompt, bukan lewat referensi cache).
            # Modul "event_logic" dilewati hanya kalau BOT_RULES_MODULAR aktif DAN
            # pipeline sudah memastikan ini bukan event/kuis/partisipasi CTA.
            # is_quiz_ans TIDAK diikutkan sendirian di ekspresi ini -- flag itu
            # hanya bermakna ketika postingannya memang punya kuis/program, dan
            # kondisi itu sudah diwakili is_event, jadi "is_quiz_ans and is_event"
            # seluruhnya tercakup oleh is_event saja. is_quiz_ans tanpa is_event
            # bisa menyala sendirian (lihat log komentar CMT-ACCOUNT_ID_PLACEHOLDER)
            # dan menarik modul event + reaksi penuh (16.323 char) ke prompt
            # untuk pertanyaan stok biasa.
            _needs_event_logic = bool(is_event or cta_participation_confirmed)
            # Poin 6 (komentar singkat/reaksi) dilewati HANYA kalau classifier sudah
            # memberi sinyal produk/pertanyaan (category di luar kategori "tanpa sinyal
            # produk" yang sama dipakai di jalur enrich) dan bukan event/kuis/CTA/SHARING.
            _NO_SIGNAL_CATS = ("SHARING", "LAIN-LAIN", "UCAPAN TERIMA KASIH")
            _needs_reaction_logic = bool(
                _needs_event_logic or not category
                # Taksonomi memuat "LAIN - LAIN" dan "LAIN-LAIN"; samakan sebelum dibandingkan.
                or re.sub(r"\s*-\s*", "-", str(category)).strip().upper() in _NO_SIGNAL_CATS
                or category in ("off_topic_spam", "suspicious_warning", "unclear_needs_dm")
            )
            _rules_text = get_static_rules(
                brand_id, include_event_logic=_needs_event_logic,
                include_reaction_logic=_needs_reaction_logic,
            )
            logger.info(
                f"[RULES_MEASURE] tracking_id={tracking_id} | brand={brand_id} | category={category} | "
                f"event_logic={_needs_event_logic} | reaction_logic={_needs_reaction_logic} | "
                f"rules_chars={len(_rules_text)}"
            )
            bot_rules_cache_name = get_cached_content_name(
                brand_id=get_rules_cache_key(brand_id), api_key=key,
                model_name=brand_config["model"]["name"],
                static_text=_rules_text,
            )
            dynamic_footer = UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER.format(
                greet=greet, closing=closing,
                post_published_at=post_published_at,
                waktu_saat_ini=format_waktu_saat_ini_wib(),
            )
            # ── Tempel aturan universal di akhir prompt ──
            # Sengaja diletakkan SETELAH prompt brand-specific supaya jadi
            # instruksi paling akhir yang dibaca model (bobot lebih kuat,
            # tidak ketimpa prompt brand).
            if bot_rules_cache_name:
                # UNIVERSAL_BOT_RULES_STATIC SUDAH ada di cache Gemini -- jangan diulang
                prompt = f"{prompt}\n\n{dynamic_footer}"
            else:
                prompt = f"{prompt}\n\n{_rules_text}{dynamic_footer}"

            # [TOKEN] fakta yang sudah tertanam utuh di prompt (awalan pk_context jalur
            # kuis/CTA) tidak dikirim ulang di blok pengingat; sisanya (mis. pinned_facts)
            # tetap dikirim. REMINDER_DEDUPE_FACTS=0 -> perilaku lama.
            if REMINDER_DEDUPE_FACTS and override_facts:
                _facts_for_reminder = _dedupe_override_facts(override_facts, prompt)
                _facts_already_in_prompt = bool(override_facts.strip()) and not _facts_for_reminder
            else:
                _facts_for_reminder = override_facts
                _facts_already_in_prompt = False
            if override_facts or comment_text:
                if _facts_already_in_prompt:
                    reminder_block = (
                        "\n\n[PENGINGAT -- BACA ULANG SEBELUM MENULIS JAWABAN]\n"
                        f"KOMENTAR USER PERSIS (kata demi kata): \"{comment_text}\"\n"
                        "FAKTA TERVERIFIKASI SISTEM yang tertulis di atas WAJIB diikuti apa adanya "
                        "(mengalahkan kesan umum instruksi lain bila konflik); rule brand lain tetap berlaku penuh.\n"
                    )
                elif override_facts:
                    reminder_block = (
                        "\n\n[PENGINGAT -- BACA ULANG SEBELUM MENULIS JAWABAN, INI PALING "
                        "AKURAT & PALING BARU, LEBIH DIUTAMAKAN DARIPADA KESAN UMUM DARI "
                        "INSTRUKSI DI ATAS KALAU ADA KONFLIK]\n"
                        f"KOMENTAR USER PERSIS (kata demi kata): \"{comment_text}\"\n"
                        f"FAKTA YANG SUDAH DIVERIFIKASI SISTEM UNTUK KOMENTAR INI: {_facts_for_reminder}\n"
                        f"^ HANYA FAKTA SPESIFIK DI ATAS YANG WAJIB DIIKUTI APA ADANYA, TIDAK BOLEH "
                        f"DIABAIKAN, WALAUPUN KESANNYA BERTENTANGAN DENGAN NADA UMUM INSTRUKSI "
                        f"SEBELUMNYA. Di luar fakta spesifik ini, SEMUA rule dari instruksi brand "
                        f"di atas (comment_prompts.py) TETAP berlaku penuh -- override ini TIDAK "
                        f"boleh dipakai sebagai alasan mengabaikan rule brand yang tidak "
                        f"bersinggungan langsung dengan fakta di atas.\n"
                    )
                else:
                    reminder_block = (
                        "\n\n[PENGINGAT -- BACA ULANG SEBELUM MENULIS JAWABAN]\n"
                        f"KOMENTAR USER PERSIS (kata demi kata): \"{comment_text}\"\n"
                        "Ini cuma pengingat untuk membaca teks komentar dengan teliti "
                        "(bukan menebak/parafrase). TIDAK ADA fakta terverifikasi yang perlu "
                        "menang di sini -- SEMUA rule dari instruksi brand di atas "
                        "(comment_prompts.py) dan aturan universal TETAP berlaku penuh apa "
                        "adanya, tidak ada yang boleh dinomor-duakan.\n"
                    )
                prompt = f"{prompt}{reminder_block}"

            _closing_reinforcement = getattr(prompt_mod, "CLOSING_REINFORCEMENT", "")
            # Pastikan penegasan brand benar-benar menjadi instruksi paling akhir.
            # Sebagian comment_answer() (termasuk brand_3) sudah menempelkannya
            # di prompt dasar, tetapi prompt universal + reminder ditambahkan
            # setelah itu. Hapus salinan awal agar _build_final_prompt() dapat
            # menempelkan ulang reinforcement setelah seluruh instruksi lain.
            if _closing_reinforcement and _closing_reinforcement.strip() in prompt:
                prompt = prompt.replace(_closing_reinforcement.strip(), "").rstrip()

            # ======================================================
            # 🔍 DEBUG: LOG CONTEXT & VARIABLES SEBELUM KE GEMINI
            # ======================================================
            logger.info(
                f"[INPUT] tracking_id={tracking_id} | user={username} | "
                f"comment={comment_text} | is_event={is_event} | is_quiz={is_quiz_ans} | "
                f"category={category} | subcategory={subcategory} | "
                f"confidence={confidence_score} | status={rag_status} | context={context[:500]}"
            )

            # Jalur RAG murni tanpa event/kuis/CTA tidak punya gerbang bernama -> suffix lean.
            _use_lean_suffix = bool(
                LEAN_SELF_CHECK_SUFFIX and confidence_source == "rag" and not _needs_event_logic
            )
            _self_check_suffix = (
                _SELF_CHECK_COMPLIANCE_JSON_SUFFIX_LEAN if _use_lean_suffix
                else _SELF_CHECK_COMPLIANCE_JSON_SUFFIX
            )
            response = call_gemini_until_success(
                gemini_client, _build_final_prompt(prompt, _self_check_suffix, _closing_reinforcement), brand_config["model"]["name"],
                cached_content=bot_rules_cache_name, static_fallback_text=_rules_text,
                token_acc=token_acc, stage="generate",
            )
            if token_acc is not None:
                token_acc.add(response, stage="generate")

            raw_text = (response.text or "").strip() if response else ""
            jawaban_raw, self_compliance_ok, self_reason, participation_status, kutipan_bukti, jalur_dipilih = _parse_self_check_response(raw_text, tracking_id=tracking_id, username=username, brand_id=brand_id)
            logger.info(
                f"[PARTICIPATION_SELF_CHECK] tracking_id={tracking_id} | "
                f"user={username} | jalur_dipilih={jalur_dipilih!r} | "
                f"participation_status={participation_status} | "
                f"kutipan_bukti={kutipan_bukti!r} | "
                f"self_compliance_ok={self_compliance_ok} | self_reason={self_reason} | "
                f"comment={comment_text[:150]}"
            )

            # jawaban_raw kosong = JSON self-check gagal diparse DAN isi field
            # "jawaban" tidak bisa diselamatkan (lihat
            # _parse_self_check_response). is_cant_answer("") mengembalikan
            # False, jadi kekosongan WAJIB diperiksa eksplisit di sini --
            # tanpa ini balasan kosong ("@user ") ikut ter-post.
            if not response or not raw_text or not jawaban_raw or is_cant_answer(jawaban_raw):
                set_error(comment_error_context, "gemini_generation_failed", "empty or cant_answer")
                log_reply_status(
                    tracking_id, comment_id, username,
                    REPLY_AI_FAILED, "gemini_generation",
                    confidence=confidence_score,
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    detail="empty or cant_answer after retries"
                )
                log_final_outcome(
                    tracking_id, comment_id, username, REPLY_FALLBACK,
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    confidence=confidence_score,
                    brand_id=brand_id
                )
                # FIX: api_key=None -> api_key=key (sama seperti fix di Step 8 di atas).
                return handle_fallback(
                    data=data, key=key, long_access_token=long_access_token,
                    label="comment", category=category, subcategory=subcategory,
                    subcat_detail=subcat_detail, notes=notes, received_at=received_at,
                    brand_id=brand_id, interaksi_type=interaksi_type, gender=gender,
                    source="after_not_complaint", confidence_score=confidence_score,
                    rag_status=rag_status, guard_context=guard_context, api_key=key,
                    token_acc=token_acc,
                    is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                    already_locked=True,
                    has_cta=has_cta,
                )

            # ======================================================
            # VERIFIKASI KEPATUHAN INSTRUKSI
            # ======================================================
            needs_independent_critic = (
                (CRITIC_ALWAYS_ON_RAG and confidence_source in ("rag", "guard_instruction"))
                or has_relevant_guard
                or is_offtopic_spam_suspected
                or is_negative_sentiment_suspected
                or participation_status == "intent_only"
            )

            if self_compliance_ok and not needs_independent_critic:
                compliance_ok, compliance_reason = True, ""
                logger.info(
                    f"[SELF_CHECK_COMPLIANCE_PASSED] tracking_id={tracking_id} | user={username} | "
                    f"-> self-check lolos, kasus rendah-risiko "
                    f"(confidence_source={confidence_source}, no guard/spam/sentiment flag) "
                    f"-> skip critic independen"
                )
            elif self_compliance_ok and needs_independent_critic:
                logger.info(
                    f"[SELF_CHECK_COMPLIANCE_PASSED_BUT_RISKY] tracking_id={tracking_id} | "
                    f"user={username} | self-check lolos TAPI kasus berisiko "
                    f"(confidence_source={confidence_source}, guard={has_relevant_guard}, "
                    f"offtopic_spam={is_offtopic_spam_suspected}, "
                    f"negative_sentiment={is_negative_sentiment_suspected}) "
                    f"-> tetap jalankan critic independen (jangan andalkan self-grading model "
                    f"yang sama yang baru saja generate jawabannya)"
                )
                compliance_ok, compliance_reason = verify_reply_compliance(
                    critic_context, comment_text, jawaban_raw,
                    gemini_client, brand_config["model"]["name"],
                    brand_id=brand_id, username=username, tracking_id=tracking_id,
                    stage="compliance_check", token_acc=token_acc,
                )
            else:
                logger.info(
                    f"[SELF_CHECK_COMPLIANCE_FLAGGED] tracking_id={tracking_id} | user={username} | "
                    f"self_reason={self_reason or 'n/a'} -> tetap jalankan critic independen "
                    f"(verify_reply_compliance) sebagai jaring pengaman kedua"
                )
                compliance_ok, compliance_reason = verify_reply_compliance(
                    critic_context, comment_text, jawaban_raw,
                    gemini_client, brand_config["model"]["name"],
                    brand_id=brand_id, username=username, tracking_id=tracking_id,
                    stage="compliance_check", token_acc=token_acc,
                )


            if not compliance_ok and COMPLIANCE_RETRY_MODE == "off":
                # Tanpa retry: balasan yang ditolak critic diganti template DM tetap (0 token),
                # bukan generate ulang (~8rb) atau reroute fallback LLM (~8rb).
                logger.warning(
                    f"[COMPLIANCE_CHECK_FAILED] tracking_id={tracking_id} | user={username} | "
                    f"comment={comment_text[:150]} | jawaban_ditolak={jawaban_raw[:150]} | "
                    f"reason={compliance_reason} -> template DM (COMPLIANCE_RETRY_MODE=off)"
                )
                set_error(comment_error_context, "compliance_check_failed_template", compliance_reason)
                _cat_norm = re.sub(r"\s*-\s*", "-", str(category or "")).strip().upper()
                _is_reaction_reply = (
                    _cat_norm in _REACTION_CATS_NORM and not _QUESTION_HINT_RE.search(comment_text or "")
                )
                try:
                    jawaban_raw = (
                        REACTION_FAIL_TEMPLATE.format(opening=get_greeting_prefix(brand_id), greet=greet, closing=closing or "")
                        if _is_reaction_reply else
                        COMPLIANCE_FAIL_TEMPLATE.format(greet=greet, closing=closing or "")
                    )
                except Exception:
                    jawaban_raw = (
                        f"Halo {greet}, untuk pertanyaan/informasi ini kami perlu bantu cek lebih lanjut ya. "
                        f"Silakan DM kami agar bisa dibantu dengan lebih tepat."
                    )
                compliance_ok = True

            if not compliance_ok:
                logger.warning(
                    f"[COMPLIANCE_CHECK_FAILED] tracking_id={tracking_id} | user={username} | "
                    f"comment={comment_text[:150]} | jawaban_original={jawaban_raw[:150]} | "
                    f"reason={compliance_reason} -> regenerate 1x"
                )
                retry_prompt = (
                    f"{prompt}\n\n=== PERHATIAN: JAWABAN SEBELUMNYA DITOLAK ===\n"
                    f"Jawaban sebelumnya BELUM benar-benar memenuhi instruksi di atas "
                    f"(alasan: {compliance_reason}). WAJIB tulis ulang jawaban baru yang "
                    f"benar-benar patuh terhadap SEMUA instruksi di atas, terutama soal "
                    f"kehangatan/kespesifikan yang diminta terhadap isi partisipasi/"
                    f"pujian/pertanyaan user -- JANGAN ulangi kalimat basa-basi generik "
                    f"yang tidak nyambung ke isi komentar user."
                )
                if RETRY_SELF_CHECK_ONLY:
                    retry_prompt = f"{retry_prompt}{_self_check_suffix}"
                retry_response = call_gemini_until_success(
                    gemini_client, retry_prompt, brand_config["model"]["name"],
                    cached_content=bot_rules_cache_name, static_fallback_text=_rules_text,
                    token_acc=token_acc, stage="generate_retry",
                )

                if token_acc is not None:
                    token_acc.add(retry_response, stage="generate_retry")
                else:
                    extract_and_log_token_usage(
                        retry_response, "instagram", brand_id, username,
                        retry_prompt, (retry_response.text if retry_response else ""),
                        jenis="comment", stage="generate_retry", tracking_id=tracking_id,
                    )

                retry_ok = (
                    retry_response and retry_response.text
                    and not is_cant_answer(retry_response.text)
                )
                if retry_ok and RETRY_SELF_CHECK_ONLY:
                    # Terima hanya kalau JSON ter-parse DAN model melaporkan self_compliance_ok=true
                    # (parse gagal -> self_ok dipaksa False -> reroute fallback, tetap fail-safe).
                    (jawaban_retry, retry_self_ok, retry_self_reason, _rp, _rk, _rj
                     ) = _parse_self_check_response(retry_response.text.strip(), tracking_id=tracking_id, username=username, brand_id=brand_id)
                    if retry_self_ok and jawaban_retry and not is_cant_answer(jawaban_retry):
                        jawaban_raw = jawaban_retry
                        compliance_ok = True
                        response = retry_response
                    else:
                        compliance_reason = retry_self_reason or compliance_reason
                elif retry_ok:
                    # retry_prompt dibangun dari prompt yang SAMA (termasuk
                    # suffix JSON self-check), jadi retry_response.text juga
                    # berbentuk JSON. WAJIB diparse dulu -- memakai .text
                    # mentah di sini membuat scaffold self-check ikut ke-post
                    # ke IG, bug yang sama seperti di _parse_self_check_response.
                    (jawaban_retry, _retry_self_ok, _retry_self_reason,
                     _rp, _rk, _rj) = _parse_self_check_response(
                        retry_response.text.strip(), tracking_id=tracking_id, username=username, brand_id=brand_id
                    )
                    if not jawaban_retry:
                        compliance_reason = (
                            _retry_self_reason or "retry_self_check_unparseable"
                        )
                    else:
                        compliance_ok_2, compliance_reason_2 = verify_reply_compliance(
                            critic_context, comment_text, jawaban_retry,
                            gemini_client, brand_config["model"]["name"],
                            brand_id=brand_id, username=username, tracking_id=tracking_id,
                            stage="compliance_check_retry", token_acc=token_acc,
                        )
                        if compliance_ok_2:
                            jawaban_raw = jawaban_retry
                            compliance_ok = True
                            response = retry_response
                        else:
                            compliance_reason = compliance_reason_2

                if not compliance_ok:
                    logger.warning(
                        f"[COMPLIANCE_CHECK_FAILED_TWICE] tracking_id={tracking_id} | "
                        f"user={username} | comment={comment_text[:150]} | "
                        f"reason={compliance_reason} -> reroute ke handle_fallback"
                    )
                    set_error(comment_error_context, "compliance_check_failed", compliance_reason)
                    log_reply_status(
                        tracking_id, comment_id, username,
                        REPLY_FALLBACK, "compliance_check_failed",
                        confidence=confidence_score,
                        comment_text=comment_text,
                        permalink=post.get("permalink", ""),
                        detail=compliance_reason
                    )
                    log_final_outcome(
                        tracking_id, comment_id, username, REPLY_FALLBACK,
                        comment_text=comment_text,
                        permalink=post.get("permalink", ""),
                        confidence=confidence_score,
                        brand_id=brand_id
                    )
                    return handle_fallback(
                        data=data, key=key, long_access_token=long_access_token,
                        label="comment", category=category, subcategory=subcategory,
                        subcat_detail=subcat_detail, notes=notes, received_at=received_at,
                        brand_id=brand_id, interaksi_type=interaksi_type, gender=gender,
                        source="after_not_complaint", confidence_score=confidence_score,
                        rag_status=rag_status, guard_context=guard_context, api_key=key,
                        token_acc=token_acc,
                        is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                        already_locked=True,
                        has_cta=has_cta,
                    )

            # 🛡️ Sanitize output
            jawaban = jawaban_raw
            if sanitize_fn:
                jawaban_before = jawaban
                jawaban = sanitize_fn(jawaban)
                if jawaban != jawaban_before:
                    logger.info(
                        f"[SANITIZE] tracking_id={tracking_id} | user={username} | "
                        f"produk sensitif terdeteksi dan diganti di output LLM"
                    )

            # ======================================================
            # 🔍 DEBUG: LOG JAWABAN DARI GEMINI
            # ======================================================
            logger.info(
                f"[OUTPUT] tracking_id={tracking_id} | user={username} | "
                f"comment={comment_text} | jawaban={jawaban}"
            )

            jawaban_clean = re.sub(
                rf"@{re.escape(username)}", "", jawaban, flags=re.IGNORECASE
            ).strip()
            reply_message = f"@{username} {jawaban_clean}"

            time_module.sleep(_reply_delay_seconds(change))
            # cek ulang TEPAT sebelum POST (setelah sleep) supaya celah race minimal
            if bot_already_replied_or_abort(comment_id, long_access_token, BOT_USERNAME, BOT_IG_ID, tracking_id, username, comment_text=comment_text, permalink=post.get("permalink", "")):
                return


            send_resp = requests.post(
                f"https://graph.instagram.com/v24.0/{comment_id}/replies",
                data={"message": reply_message, "access_token": long_access_token},
                timeout=30
            )

            if send_resp.status_code == 200:
                mark_bot_replied(comment_id)
            if send_resp.status_code != 200:
                with comment_lock:
                    replied_comments_cache.pop(comment_id, None)
                set_error(comment_error_context, "instagram_reply_failed", send_resp.text)
                log_reply_status(
                    tracking_id, comment_id, username,
                    REPLY_IG_FAILED, "instagram_reply",
                    confidence=confidence_score,
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    error=f"status={send_resp.status_code} body={send_resp.text}"
                )
                log_final_outcome(
                    tracking_id, comment_id, username, REPLY_IG_FAILED,
                    comment_text=comment_text,
                    permalink=post.get("permalink", ""),
                    error=f"IG reply failed status={send_resp.status_code} body={sanitize_ig_error_body(send_resp.text)}",
                    brand_id=brand_id
                )
                return

            with comment_lock:
                replied_comments_cache[comment_id] = time_module.time()

            log_reply_status(
                tracking_id, comment_id, username,
                REPLY_SUCCESS, "instagram_reply",
                confidence=confidence_score,
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                detail=f"status={send_resp.status_code}"
            )
            log_final_outcome(
                tracking_id, comment_id, username, REPLY_SUCCESS,
                comment_text=comment_text,
                permalink=post.get("permalink", ""),
                confidence=confidence_score,
                brand_id=brand_id
            )

            # ==================================================
            # LOG TOKEN & LOG DB
            # ==================================================

            if token_acc is not None:
                token_acc.username = username
                token_acc.flush(jenis="comment", prompt_input=prompt, prompt_output=reply_message)
            else:
                # fallback lama: 1 baris per stage, cuma stage "generate" ini
                extract_and_log_token_usage(
                    response, "instagram", brand_id, username,
                    prompt, reply_message,
                    jenis="comment", stage="generate", tracking_id=tracking_id,
                )

            cs_ans_date          = now_wib()
            cs_rec_date          = timestamp_to_wib(received_at) if received_at else cs_ans_date
            sla_seconds          = int((cs_ans_date - cs_rec_date).total_seconds())
            final_interaksi_type = interaksi_type if interaksi_type else "Informasi"

            db_success = insert_socmed_question(
                CustomerName=username.upper(),
                AccountName=f"https://www.instagram.com/{username}/",
                QuestionLink=post.get("permalink", ""),
                QuestionDate=cs_rec_date,
                CSReceiveDate=cs_rec_date,
                CSAnswerDate=cs_ans_date,
                Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
                Category=category,
                SubCategory=subcategory,
                SubCategoryDetail=subcat_detail,
                Note=notes,
                CustomerQuestion=comment_text,
                CSAnswered=reply_message.upper(),
                TrafficGroup="1",
                Leads="NO",
                SocmedCategory="INSTAGRAM",
                SocmedSubCategory="COMMENT",
                NamaSocmed=db_meta.get("db_brand_name", brand_id.upper()),
                Product=None,
                Brand=db_meta.get("db_group", "GENERAL-GRP"),
                PegawaiID="Bot123_DSA",
                Logbook=None,
                LOB=db_meta.get("branch_code", "DEFAULT"),
                txtCreatedby="BOT_DSA",
                dtCreated=now_wib(),
                SLA=sla_seconds,
                SLARTH=sla_seconds,
                SLARTM=sla_seconds,
                txtKontakID=None,
                txtUpdatedBy=None,
                dtUpdated=None,
                txtCaseID=None,
                txtJenisInteraksi="INBOUND",
                txtKategoriInteraksi=final_interaksi_type,
                txtStatusComplaint=None,
                txtNodataImage=None,
                txtSentiment=None,
                txtRoomId=safe_confidence(confidence_score),
                QualifiedConfidenceScore=qualified_confidence,
                OverallStatus=rag_status,
                ReplyStatus=reply_status,
                ConfidenceSource=confidence_source,
                tracking_id=tracking_id
            )

            if db_success:
                logger.info(
                    f"[DB_LOG_SUCCESS] tracking_id={tracking_id} | comment_id={comment_id} | "
                    f"user={username} | brand={brand_id} | category={category} | "
                    f"subcategory={subcategory} | comment={comment_text} | "
                    f"reply={reply_message} | post={post.get('permalink', '')}"
                )
            else:
                set_error(comment_error_context, "db_insert_failed", "insert_socmed_question failed")
                logger.error(
                    f"[DB_LOG_FAILED] tracking_id={tracking_id} | comment_id={comment_id} | "
                    f"user={username} | brand={brand_id} | comment={comment_text} | "
                    f"reply={reply_message} | post={post.get('permalink', '')}",
                    exc_info=True,
                    extra={
                        "error": "DB_LOG_FAILED",
                        "tracking_id": tracking_id,
                        "comment_id": comment_id
                    }
                )

        except Exception as e:
            set_error(comment_error_context, "handle_comment_exception", str(e))
            with comment_lock:
                replied_comments_cache.pop(comment_id, None)

            has_post         = "post" in locals() and isinstance(locals().get("post"), dict)
            actual_permalink = locals().get("post", {}).get("permalink") if has_post else None

            log_reply_status(
                tracking_id, comment_id, username, REPLY_FAILED,
                "handle_comment_exception",
                confidence=locals().get("confidence_score"),
                comment_text=comment_text if "comment_text" in locals() else None,
                permalink=actual_permalink,
                error=str(e)
            )
            log_final_outcome(
                tracking_id, comment_id, username, REPLY_FAILED,
                comment_text=comment_text if "comment_text" in locals() else None,
                permalink=actual_permalink,
                error=str(e),
                brand_id=brand_id
            )

        finally:
            if gemini_client is not None:
                try: del gemini_client
                except: pass

            gc.collect()
