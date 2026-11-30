import re
import json
import requests
import logging
import random
import threading
import time as time_module
import gc
import google.genai as genai
from datetime import datetime, timezone, timedelta, time
from core.config_loader import load_brand_config, load_account_mapping, get_greeting_prefix
from services.database_service import insert_socmed_question, extract_and_log_token_usage
from services.utils.parse_timestamp import timestamp_to_wib

from services.utils.product_detection import (
    FUZZY_ALIAS_THRESHOLD,
    FUZZY_MIN_WORD_LEN,
    _detect_complaint_product,
    _detect_brand_by_alias_fuzzy,
    _resolve_product_handle,
    _should_redirect,
    _get_health_phrase,
    _get_brand_hierarchy,
    _get_parent_of,
    _get_children_of,
    _get_word_candidates,
    _is_brand_in_mapping,
    _tokenize,
)

logger = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))

ENABLE_PRODUCT_REDIRECT = False

replied_complaints_cache = {}
CACHE_TTL      = 7200
complaint_lock = threading.Lock()

def get_opening(brand_id, greet):
    """Sapaan pembuka per brand: "<greeting_prefix> <greet>" (default prefix "Dear").
    Prefix dibaca dari brand_config['metadata']['greeting_prefix'] (mis. brand_3 = "Hai")."""
    return f"{get_greeting_prefix(brand_id)} {greet}"


def _start_complaint_cache_cleanup():
    def _loop():
        while True:
            time_module.sleep(1800)
            try:
                with complaint_lock:
                    now_ts  = time_module.time()
                    expired = [
                        cid for cid, ts in replied_complaints_cache.items()
                        if now_ts - ts > CACHE_TTL
                    ]
                    for cid in expired:
                        del replied_complaints_cache[cid]
                    if expired:
                        logger.info(
                            f"[ComplaintCache] Periodic cleanup: "
                            f"removed={len(expired)} | "
                            f"remaining={len(replied_complaints_cache)}"
                        )
            except Exception:
                logger.warning("[ComplaintCache] Periodic cleanup failed", exc_info=True)

    t = threading.Thread(target=_loop, daemon=True, name="complaint-cache-cleanup")
    t.start()
    logger.info("[ComplaintCache] Background cleanup thread started")

_start_complaint_cache_cleanup()

def get_my_username(long_access_token, brand_id):
    try:
        res = requests.get(
            "https://graph.instagram.com/me",
            params={"fields": "username", "access_token": long_access_token},
            timeout=30
        )
        return res.json().get("username", "").lower() if res.status_code == 200 else ""
    except Exception:
        logger.exception(f"[ComplaintService] Failed to fetch /me for brand={brand_id}")
        return ""

COMPLAINT_SUCCESS        = "SUCCESS"
COMPLAINT_FAILED         = "FAILED"
COMPLAINT_SKIPPED        = "SKIPPED"
COMPLAINT_DUPLICATE      = "DUPLICATE"
COMPLAINT_DM_FAILED      = "DM_FAILED"
COMPLAINT_COMMENT_FAILED = "COMMENT_FAILED"
COMPLAINT_REDIRECTED     = "REDIRECTED"
COMPLAINT_PRODUCT_GUARD  = "PRODUCT_GUARD"

def get_metadata_value(config_value, gender_key="default"):
    if isinstance(config_value, str):  return config_value
    if isinstance(config_value, list): return random.choice(config_value)
    if isinstance(config_value, dict): return config_value.get(gender_key, config_value.get("default", "Sahabat"))
    return "Sahabat"

def build_tracking_id(unique_id):
    return f"CPL-{unique_id}"

def log_complaint_status(
    tracking_id, unique_id, username, status, stage,
    detail=None, error=None, comment_text=None, permalink=None, extra=None
):
    msg = (
        f"[COMPLAINT_REPLY] "
        f"tracking_id={tracking_id} | unique_id={unique_id} | "
        f"user={username} | status={status} | stage={stage} | "
        f"comment={comment_text} | post={permalink} | detail={detail} | error={error}"
    )
    if error:
        logger.error(msg, exc_info=True, extra=extra or {
            "error": error, "tracking_id": tracking_id, "unique_id": unique_id,
            "username": username, "status": status, "stage": stage
        })
    else:
        logger.info(msg)

def log_final_outcome(
    tracking_id, unique_id, username, status,
    label=None, comment_text=None, permalink=None, error=None, brand_id=None
):
    is_failure = status in (
        COMPLAINT_FAILED, COMPLAINT_DM_FAILED, COMPLAINT_COMMENT_FAILED
    )
    if is_failure:
        logger.error(
            f"[COMPLAINT_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | unique_id={unique_id} | "
            f"user={username} | status={status} | channel={label} | "
            f"comment={comment_text} | post={permalink} | error={error}",
            extra={
                "tracking_id": tracking_id, "unique_id": unique_id,
                "error": error or status,   "username": username,
                "status": status,           "stage": "final_outcome",
                "brand_id": brand_id,       "channel": label
            }
        )
    else:
        logger.info(
            f"[COMPLAINT_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | unique_id={unique_id} | "
            f"user={username} | status={status} | channel={label} | "
            f"comment={comment_text} | post={permalink}"
        )

# ======================================================================
# GEMINI CLIENT HELPERS
# ======================================================================
def get_gemini_client(api_key):
    return genai.Client(api_key=api_key)

MAX_INTENT_RETRIES = 3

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


def call_gemini_until_success(client, prompt, model_name, max_retries=MAX_INTENT_RETRIES, token_acc=None, stage=None):
    # token_acc/stage (opsional): response yang diterima tapi text-nya kosong tetap
    # ditagih Gemini -> dicatat sebagai "<stage>_empty_retry" supaya total di DB akurat.
    blocked_count = 0
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config={"temperature": 0.0}
            )
            if response and response.text:
                return response
            if token_acc is not None and response is not None:
                token_acc.add(response, stage=f"{stage or 'intent_detect'}_empty_retry")
            if response is not None and _is_blocked_response(response):
                blocked_count += 1
                if blocked_count > MAX_BLOCKED_RETRIES:
                    logger.warning(f"[INTENT_DETECT] stage={stage} response diblok berulang -- stop retry")
                    return None
        except Exception as e:
            logger.warning(f"[INTENT_DETECT_RETRY] attempt {attempt + 1}/{max_retries}: {e}")
        time_module.sleep(min(2 ** attempt, 10))
    logger.error("[INTENT_DETECT] Gemini retries exhausted — giving up")
    return None


# ======================================================================
# DM-BELUM-DIBALAS DETECTION
#
# _DM_NOUNS / _DM_VERBS / _DM_CONTEXTS / is_complaint_dm_belum_dibalas()
# TIDAK dihapus. Fungsi-fungsi ini sekarang berperan sebagai FALLBACK saja —
# dipakai kalau Gemini gagal merespon (timeout/error/invalid JSON)
#
# Primary detection sekarang prompt-based (detect_complaint_channel_status),
# dengan satu aturan keras di level prompt (hanya true kalau customer benar2 
# menyatakan DM sebelumnya belum dibalas).
# ======================================================================

# Wajib ada salah satu dari ini di comment — anchor utama / gate pertama.

_DM_NOUNS = [
    "dm", "d m", "dm nya", "dmnya", "dm ku", "dmku", "dm saya", "dm aku", "dmku",
    "pesannya", "pesan saya", "pesan ku",
    "chat", "chatnya", "chat saya", "chat ku",
    "inbox", "inboxnya",
    "pm", "japri",
]

# Verb soal (tidak)/(belum) direspon-nya DM. 
_DM_VERBS = [
    "dibalas", "di balas", "dibales", "di bales",
    "dibls",   "di bls",   "dbls",    "d bls",    "bls",
    "dijawab", "di jawab",
    "dijwb",   "di jwb",   "djwb",    "d jwb",    "jwb",
    "direspon", "di respon",
    "ditanggapi",  "di tanggapi",
    "ditanggapin", "di tanggapin",
    "ditanggepin", "di tanggepin",
    "dibaca", "diseen", "di seen",
    "diabaikan", "di abaikan", "diacuhkan",
    "diignore",  "di ignore",
    "dibiarkan", "ditinggal", "digantungin", "di gantungin",
    "balas", "jawab", "respon",
    "tanggapi", "tanggapin", "tanggepin",
    "baca", "seen", "cek", "cekin", "liat", "lihat",
]

# Indikator belum selesai/nunggu — pendukung, dicek OR dengan verb (bukan
# pemicu utama, karena _DM_NOUNS sudah wajib ada duluan).

_DM_CONTEXTS = [
    "tidak", "tdk", "belum", "blm",
    "ga", "gak", "nggak", "ngga",
    "engga", "enggak", "kagak", "ndak", "tak",
    "kenapa", "knp", "kok", "masa",
    "kapan", "sampe kapan", "sampai kapan",
    "tolong", "mohon", "harap", "coba", "tlg",
    "please", "pls", "pliss", "plis", "pliz",
    "dong",
]

_DM_NOUN_PATTERNS = [
    re.compile(rf'\b{re.escape(n)}\b', re.IGNORECASE)
    for n in _DM_NOUNS
]

_DM_CONTEXT_PATTERNS = [
    re.compile(rf'\b{re.escape(ctx)}\b', re.IGNORECASE)
    for ctx in _DM_CONTEXTS
]

_DM_VERB_PATTERNS = [
    re.compile(rf'\b{re.escape(v)}\b', re.IGNORECASE)
    for v in _DM_VERBS
]

def is_complaint_dm_belum_dibalas(text: str) -> bool:
    """
    Fallback keyword-based detector (dipakai hanya kalau Gemini gagal).
    Wajib ada anchor kata DM/pesan (_DM_NOUNS) DULU — tanpa itu, verb/context
    apapun tidak akan trigger. Ini yang mencegah false positive seperti
    "tanggung jawab dong" (komplain produk basi, bukan soal DM).
    """
    tl = text.lower()

    has_dm_noun = any(p.search(tl) for p in _DM_NOUN_PATTERNS)
    if not has_dm_noun:
        return False

    has_verb    = any(p.search(tl) for p in _DM_VERB_PATTERNS)
    has_context = any(p.search(tl) for p in _DM_CONTEXT_PATTERNS)

    return has_verb or has_context


CHANNEL_COMPLAINT_INTENT_PROMPT = """Kamu adalah classifier intent untuk comment Instagram sebuah brand.

Tugas kamu: baca makna utuh comment customer berikut, lalu tentukan salah satu dari 3
status soal channel komunikasi yang customer keluhkan BELUM dibalas/direspon:

- "dm_belum_dibalas": customer menyatakan mereka SUDAH mengirim DM Instagram
  sebelumnya dan itu belum dibalas/direspon/dibaca oleh tim.
- "channel_lain_belum_direspon": customer mengeluhkan channel LAIN (email, telepon,
  WhatsApp/WA, SMS, dll) yang belum dibalas/direspon oleh tim -- BUKAN DM Instagram.
- "none": bukan keluhan soal channel komunikasi yang belum dibalas sama sekali
  (mis. keluhan produk biasa, atau cuma nanya cara kontak tanpa keluhan).

ATURAN KERAS (wajib dipatuhi):
1. "dm_belum_dibalas" HANYA kalau customer secara implisit/eksplisit menyatakan bahwa
   mereka sudah mengirim DM sebelumnya dan itu belum dibalas/direspon/dibaca oleh tim —
   termasuk bahasa informal, singkatan, atau typo (mis. "blm dibls", "kok gak di bls",
   "dm ku diignore ya", "udah dm dari kemarin ga di bales2").
2. Jangan pilih "dm_belum_dibalas" hanya karena kata "DM" muncul tanpa konteks belum
   dibalas (mis. "boleh dm aja?" itu cuma nanya cara kontak, bukan keluhan -> "none").
3. "none" untuk keluhan produk biasa yang tidak menyinggung channel apa pun yang belum
   direspon (mis. keluhan soal kualitas produk, efek samping, dsb).
4. "channel_lain_belum_direspon" kalau customer secara eksplisit menyebut channel LAIN
   (email, telepon, WhatsApp/WA, SMS) sebagai yang belum dibalas -- walau ada kata yang
   mirip "pesan" (mis. "sudah pesan tiket namun tidak ada balasan email" itu keluhan
   soal EMAIL, "pesan" di situ artinya "order/memesan", bukan pesan/message DM).
5. Kalau ragu/ambigu, jawab "none" (default aman, jangan over-trigger).

Balas HANYA JSON valid, tanpa markdown fence, tanpa teks lain, dengan format persis:
{{"channel_status": "dm_belum_dibalas"|"channel_lain_belum_direspon"|"none", "reasoning": "alasan singkat 1 kalimat"}}

Comment customer:
\"\"\"{comment_text}\"\"\"
"""

def detect_complaint_channel_status(gemini_client, model_name, comment_text, tracking_id=None, token_acc=None, brand_id=None, username=None):
    """
    Primary detector: prompt-based intent classification via Gemini -- yang
    membaca MAKNA UTUH komentar untuk bedakan 3 status: DM belum dibalas,
    channel lain (email/telepon/WA) belum direspon, atau tidak relevan.
    SATU call yang sama seperti sebelumnya (cuma skema output JSON diperluas
    dari boolean jadi enum 3-nilai) -- tidak ada tambahan call Gemini.

    Token: call ini sebelumnya TIDAK pernah tercatat di DS_BOY_AR. Sekarang
    dicatat sebagai stage "complaint_channel_detect": ke token_acc kalau diberikan
    (digabung ke baris komentar), kalau tidak, insert 1 baris sendiri
    (butuh brand_id + tracking_id; username opsional).

    Keyword-based check (is_complaint_dm_belum_dibalas) HANYA dipakai sebagai
    fallback murni kalau Gemini benar-benar tidak bisa dipakai (client None,
    call gagal/timeout, atau respons gagal di-parse) -- BUKAN untuk
    meng-override hasil Gemini yang berhasil merespons. Fallback ini cuma
    bisa mendeteksi status "dm_belum_dibalas" (tidak ada keyword list untuk
    channel lain -- itu memang sengaja, biar tidak menambah hardcode; kalau
    Gemini tidak tersedia, komentar soal channel lain akan jatuh ke jalur
    komplain generik biasa, bukan patah sama sekali).
    """
    keyword_result = "dm_belum_dibalas" if is_complaint_dm_belum_dibalas(comment_text) else "none"

    if gemini_client is None:
        logger.warning(
            f"[INTENT_DETECT] tracking_id={tracking_id} | gemini_client None, "
            f"pakai keyword-based detection saja | result={keyword_result}"
        )
        return keyword_result

    prompt = CHANNEL_COMPLAINT_INTENT_PROMPT.format(comment_text=comment_text)
    response = call_gemini_until_success(
        gemini_client, prompt, model_name,
        token_acc=token_acc, stage="complaint_channel_detect",
    )

    # Catat token call ini (fail-open, tidak boleh mengganggu alur komplain).
    try:
        if response is not None:
            if token_acc is not None:
                token_acc.add(response, stage="complaint_channel_detect")
            elif brand_id and tracking_id:
                extract_and_log_token_usage(
                    response, "instagram", brand_id, username or "",
                    comment_text, getattr(response, "text", "") or "",
                    "comment", "complaint_channel_detect", tracking_id=tracking_id,
                )
    except Exception as e:
        logger.warning(f"[INTENT_DETECT] tracking_id={tracking_id} | gagal catat token: {e}")

    if not response or not response.text:
        logger.warning(
            f"[INTENT_DETECT] tracking_id={tracking_id} | Gemini gagal, "
            f"pakai keyword-based detection | result={keyword_result} | "
            f"comment={comment_text[:100]}"
        )
        return keyword_result

    raw = re.sub(r"^```json|```$", "", response.text.strip(), flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(raw)
        gemini_result = parsed.get("channel_status", "none")
        if gemini_result not in ("dm_belum_dibalas", "channel_lain_belum_direspon", "none"):
            gemini_result = "none"
        final_result = gemini_result

        # Keyword TIDAK meng-override Gemini yang berhasil merespons --
        # cuma dilog untuk monitoring/tuning prompt ke depannya kalau
        # polanya berulang (lihat docstring fungsi ini).
        if keyword_result == "dm_belum_dibalas" and gemini_result != "dm_belum_dibalas":
            logger.info(
                f"[INTENT_DETECT_MISMATCH] tracking_id={tracking_id} | "
                f"gemini={gemini_result} (dipakai) tapi keyword=dm_belum_dibalas -> "
                f"tetap ikuti Gemini, cuma dilog untuk monitoring | "
                f"reasoning={parsed.get('reasoning')} | comment={comment_text[:100]}"
            )

        logger.info(
            f"[INTENT_DETECT] tracking_id={tracking_id} | gemini_result={gemini_result} | "
            f"keyword_result={keyword_result} | final={final_result} | "
            f"reasoning={parsed.get('reasoning')} | comment={comment_text[:100]}"
        )
        return final_result
    except Exception as e:
        logger.warning(
            f"[INTENT_DETECT] tracking_id={tracking_id} | JSON parse failed: {e} | "
            f"raw={raw[:200]} | pakai keyword-based | result={keyword_result}"
        )
        return keyword_result


def _handle_dm_belum_dibalas(
    tracking_id, unique_id, username, comment_id, comment_text, permalink,
    greet, final_closing, label, category, subcategory, subcat_detail, notes,
    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
    long_access_token, brand_id
):
    logger.info(
        f"[complaint_service] DM-belum-dibalas detected | "
        f"tracking_id={tracking_id} | user={username} | comment={comment_text}"
    )

    jawaban_comment = (
        f"{get_opening(brand_id, greet)}, Mohon maaf atas ketidaknyamanannya mengenai DM yang belum terjawab, "
        f"mohon berkenan menunggu dahulu sesuai dengan antrian kami ya, terima kasih. "
        f"{final_closing} 🙏"
    )

    time_module.sleep(random.randint(5, 12))

    reply_url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"
    resp      = requests.post(
        reply_url,
        params={"message": jawaban_comment, "access_token": long_access_token},
        timeout=30
    )

    if resp.status_code != 200:
        with complaint_lock: replied_complaints_cache.pop(unique_id, None)
        log_complaint_status(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            "send_comment_reply_dm_queue",
            comment_text=comment_text, permalink=permalink,
            error=f"status={resp.status_code} body={resp.text}"
        )
        log_final_outcome(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            label=label, comment_text=comment_text, permalink=permalink,
            error=f"IG comment reply failed status={resp.status_code}", brand_id=brand_id
        )
        return

    log_complaint_status(
        tracking_id, unique_id, username, COMPLAINT_SUCCESS, "complaint_handled_dm_queue",
        comment_text=comment_text, permalink=permalink,
        detail=f"channel={label} | reason=dm_belum_dibalas"
    )
    log_final_outcome(
        tracking_id, unique_id, username, COMPLAINT_SUCCESS,
        label=label, comment_text=comment_text, permalink=permalink, brand_id=brand_id
    )

    q_date      = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
    cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
    shifting    = "OFFICE HOUR" if time(8, 0) <= q_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
    sla         = int((cs_ans_date - q_date).total_seconds())

    _db_log(
        tracking_id, unique_id, username, label,
        comment_text, jawaban_comment, permalink,
        q_date, cs_ans_date, shifting, sla,
        category, subcategory, subcat_detail, notes,
        db_brand, db_group, bot_id, branch_code, agent_code,
        channel_type="COMMENT"
    )


def _handle_channel_lain_belum_direspon(
    tracking_id, unique_id, username, comment_id, comment_text, permalink,
    greet, final_closing, label, category, subcategory, subcat_detail, notes,
    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
    long_access_token, brand_id
):
    """
    Kasus customer mengeluhkan channel LAIN (email/telepon/WA/SMS) yang belum
    dibalas/direspon -- BEDA dari DM Instagram yang belum dibalas
    (_handle_dm_belum_dibalas): di sini kita arahkan customer untuk follow-up
    lewat DM Instagram dulu (channel yang bot ini bisa proses), bukan minta
    tunggu antrian channel yang bahkan tidak bisa dipantau bot ini.
    """
    logger.info(
        f"[complaint_service] Channel-lain-belum-direspon detected | "
        f"tracking_id={tracking_id} | user={username} | comment={comment_text}"
    )

    jawaban_comment = (
        f"{get_opening(brand_id, greet)}, mohon maaf atas ketidaknyamanannya. Untuk keluhan yang belum "
        f"terespon tersebut, mohon berkenan hubungi kami melalui DM Instagram ini "
        f"terlebih dahulu ya agar bisa segera kami bantu tindak lanjuti. "
        f"{final_closing} 🙏"
    )

    time_module.sleep(random.randint(5, 12))

    reply_url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"
    resp      = requests.post(
        reply_url,
        params={"message": jawaban_comment, "access_token": long_access_token},
        timeout=30
    )

    if resp.status_code != 200:
        with complaint_lock: replied_complaints_cache.pop(unique_id, None)
        log_complaint_status(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            "send_comment_reply_other_channel",
            comment_text=comment_text, permalink=permalink,
            error=f"status={resp.status_code} body={resp.text}"
        )
        log_final_outcome(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            label=label, comment_text=comment_text, permalink=permalink,
            error=f"IG comment reply failed status={resp.status_code}", brand_id=brand_id
        )
        return

    log_complaint_status(
        tracking_id, unique_id, username, COMPLAINT_SUCCESS, "complaint_handled_other_channel",
        comment_text=comment_text, permalink=permalink,
        detail=f"channel={label} | reason=channel_lain_belum_direspon"
    )
    log_final_outcome(
        tracking_id, unique_id, username, COMPLAINT_SUCCESS,
        label=label, comment_text=comment_text, permalink=permalink, brand_id=brand_id
    )

    q_date      = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
    cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
    shifting    = "OFFICE HOUR" if time(8, 0) <= q_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
    sla         = int((cs_ans_date - q_date).total_seconds())

    _db_log(
        tracking_id, unique_id, username, label,
        comment_text, jawaban_comment, permalink,
        q_date, cs_ans_date, shifting, sla,
        category, subcategory, subcat_detail, notes,
        db_brand, db_group, bot_id, branch_code, agent_code,
        channel_type="COMMENT"
    )
#
# guard_context disiapkan oleh processor.py setelah classifier. Product Guard
# hanya dijalankan bila classifier memberi needs_product_guard=True; bila tidak,
# processor mengirim guard kosong yang valid. Handler ini tidak menghitung ulang
# Product Guard dan hanya menindaklanjuti dua sub-guard bila tersedia:
#   - discontinued_guard : user nyebut produk yang PERNAH ada tapi sekarang
#     sudah tidak diproduksi -> jangan dibiarkan lewat sebagai komplain biasa,
#     harus dikasih tahu eksplisit bahwa produknya sudah discontinued.
#   - product_guard (unknown product) : user nyebut produk yang gak ada di
#     katalog sama sekali (bukan brand ini, bukan sibling brand) -> jangan
#     dikonfirmasi seolah ada.
#
# family_guard SENGAJA tidak dipakai di sini: itu bagian dari fitur redirect
# lintas-brand yang statusnya masih ENABLE_PRODUCT_REDIRECT=False. Isinya
# cuma "instruction" buat prompt LLM generatif, sedangkan balasan complaint
# di service ini semuanya template fixed (bukan LLM-generated), jadi tidak
# ada tempat yang bisa memakainya kalau redirect feature masih off.
# ===============================
def _handle_product_catalog_guard(
    tracking_id, unique_id, username, comment_id, comment_text, permalink,
    greet, final_closing, label, category, subcategory, subcat_detail, notes,
    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
    long_access_token, brand_id, guard_context
):
    """
    Return True kalau guard ini yang sudah menangani (dan mengirim) balasan --
    caller WAJIB return setelah ini kalau True, supaya tidak lanjut ke jalur
    komplain generik / DM-request-data.
    Return False kalau tidak ada yang perlu ditindaklanjuti di sini (lanjut
    ke jalur complaint normal).
    """
    if not guard_context:
        return False

    discontinued = guard_context.get("discontinued_guard") or {}
    unknown      = guard_context.get("product_guard") or {}

    # Prioritas: discontinued dicek duluan, konsisten sama urutan prioritas
    # yang sudah dipakai di product_catalog_service.py (aktif -> discontinued
    # -> family -> unknown).
    if discontinued.get("has_discontinued_product") and discontinued.get("customer_message_template"):
        template = discontinued["customer_message_template"]
        reason   = "discontinued_product"
        terms    = discontinued.get("discontinued_terms", [])
    elif unknown.get("has_unknown_product") and unknown.get("customer_message_template"):
        template = unknown["customer_message_template"]
        reason   = "unknown_product"
        terms    = unknown.get("unknown_terms", [])
    else:
        return False

    logger.info(
        f"[complaint_service] Product-catalog guard triggered | reason={reason} | "
        f"tracking_id={tracking_id} | user={username} | terms={terms} | "
        f"comment={comment_text}"
    )

    try:
        jawaban_comment = template.format(greet=greet, closing=final_closing)
    except Exception:
        logger.warning(
            f"[complaint_service] Gagal format template guard | reason={reason} | "
            f"tracking_id={tracking_id}"
        )
        return False

    time_module.sleep(random.randint(5, 12))

    reply_url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"
    resp      = requests.post(
        reply_url,
        params={"message": jawaban_comment, "access_token": long_access_token},
        timeout=30
    )

    if resp.status_code != 200:
        with complaint_lock: replied_complaints_cache.pop(unique_id, None)
        log_complaint_status(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            f"send_comment_reply_product_guard_{reason}",
            comment_text=comment_text, permalink=permalink,
            error=f"status={resp.status_code} body={resp.text}"
        )
        log_final_outcome(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            label=label, comment_text=comment_text, permalink=permalink,
            error=f"IG comment reply failed status={resp.status_code}", brand_id=brand_id
        )
        return True

    log_complaint_status(
        tracking_id, unique_id, username, COMPLAINT_PRODUCT_GUARD,
        f"complaint_handled_product_guard_{reason}",
        comment_text=comment_text, permalink=permalink,
        detail=f"channel={label} | reason={reason} | terms={terms}"
    )
    log_final_outcome(
        tracking_id, unique_id, username, COMPLAINT_SUCCESS,
        label=label, comment_text=comment_text, permalink=permalink, brand_id=brand_id
    )

    q_date      = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
    cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
    shifting    = "OFFICE HOUR" if time(8, 0) <= q_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
    sla         = int((cs_ans_date - q_date).total_seconds())

    _db_log(
        tracking_id, unique_id, username, label,
        comment_text, jawaban_comment, permalink,
        q_date, cs_ans_date, shifting, sla,
        category, subcategory,
        f"{subcat_detail} | product_guard_reason={reason} | terms={terms}",
        notes,
        db_brand, db_group, bot_id, branch_code, agent_code,
        channel_type="COMMENT"
    )
    return True


def _handle_redirect_other_product(
    tracking_id, unique_id, username, comment_id, comment_text, permalink,
    greet, final_closing, label, category, subcategory, subcat_detail, notes,
    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
    long_access_token, brand_id, detected_brand_id, detect_score, via_explicit
):
    target_handle = _resolve_product_handle(detected_brand_id)
    response_type = "specific" if (via_explicit and target_handle) else "generic"
    health_phrase = _get_health_phrase(brand_id, greet)

    logger.info(
        f"[complaint_service] Other-product redirect | "
        f"tracking_id={tracking_id} | user={username} | "
        f"detected={detected_brand_id} | score={detect_score:.4f} | "
        f"via_explicit={via_explicit} | handle={target_handle} | "
        f"response_type={response_type} | comment={comment_text}"
    )

    if response_type == "specific":
        jawaban_comment = (
            f"Mohon maaf atas ketidaknyamanannya, {greet}. Kami hanya melayani seputar {health_phrase}. "
            f"Untuk keluhan terkait produk ini, mohon berkenan untuk menghubungi "
            f"melalui DM pada {target_handle} ya agar dapat segera ditindaklanjuti "
            f"oleh tim terkait. Terima kasih 🙏"
        )
    else:
        jawaban_comment = (
            f"{get_opening(brand_id, greet)}, mohon maaf kami hanya melayani produk seputar {health_phrase}. "
            f"Untuk keluhan produk yang {greet} hadapi, bisa menghubungi langsung ke akun "
            f"social media yang bersangkutan ya. Terima kasih 🙏"
        )

    time_module.sleep(random.randint(5, 12))

    reply_url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"
    resp      = requests.post(
        reply_url,
        params={"message": jawaban_comment, "access_token": long_access_token},
        timeout=30
    )

    if resp.status_code != 200:
        with complaint_lock: replied_complaints_cache.pop(unique_id, None)
        log_complaint_status(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            "send_comment_reply_redirect_product",
            comment_text=comment_text, permalink=permalink,
            error=f"status={resp.status_code} body={resp.text}"
        )
        log_final_outcome(
            tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
            label=label, comment_text=comment_text, permalink=permalink,
            error=f"IG comment reply failed status={resp.status_code}", brand_id=brand_id
        )
        return

    log_complaint_status(
        tracking_id, unique_id, username, COMPLAINT_REDIRECTED,
        "complaint_redirected_other_product",
        comment_text=comment_text, permalink=permalink,
        detail=(
            f"channel={label} | detected={detected_brand_id} | "
            f"score={detect_score:.4f} | via_explicit={via_explicit} | "
            f"handle={target_handle} | response_type={response_type}"
        )
    )
    log_final_outcome(
        tracking_id, unique_id, username, COMPLAINT_REDIRECTED,
        label=label, comment_text=comment_text, permalink=permalink, brand_id=brand_id
    )

    q_date      = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
    cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
    shifting    = "OFFICE HOUR" if time(8, 0) <= q_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
    sla         = int((cs_ans_date - q_date).total_seconds())

    _db_log(
        tracking_id, unique_id, username, label,
        comment_text, jawaban_comment, permalink,
        q_date, cs_ans_date, shifting, sla,
        category, subcategory,
        f"{subcat_detail} | redirect_to={detected_brand_id} | via_explicit={via_explicit}",
        notes,
        db_brand, db_group, bot_id, branch_code, agent_code,
        channel_type="COMMENT"
    )

def _db_log(
    tracking_id, unique_id, username, label,
    question_text, answer_text, permalink,
    q_date, cs_ans_date, shifting, sla,
    category, subcategory, subcat_detail, notes,
    db_brand, db_group, bot_id, branch_code, agent_code,
    channel_type="COMMENT", interaksi_type="Keluhan", status_complaint="COMPLAINT"
):
    profile_url = f"https://www.instagram.com/{username}/"
    post_url    = permalink if channel_type == "COMMENT" else "UNKNOWN"

    db_success = insert_socmed_question(
        username.upper(), profile_url, post_url,
        q_date, q_date, cs_ans_date, shifting,
        category, subcategory, subcat_detail, notes,
        question_text, answer_text.upper(),
        "1", "NO", "INSTAGRAM", channel_type,
        db_brand, None, db_group, bot_id, None, branch_code, agent_code,
        cs_ans_date, sla, sla, sla,
        None, None, None, None,
        "INBOUND", interaksi_type, status_complaint, None, None, None,
        QualifiedConfidenceScore=1.0,
        OverallStatus="guarded",
        ReplyStatus="fallback",
        ConfidenceSource="complaint",
        tracking_id=tracking_id
    )

    if db_success:
        logger.info(
            f"[DB_LOG_SUCCESS] tracking_id={tracking_id} | unique_id={unique_id} | "
            f"user={username} | channel={label} | comment={question_text} | post={permalink}"
        )
    else:
        logger.error(
            "[DB_LOG_FAILED]", exc_info=True,
            extra={
                "tracking_id": tracking_id, "unique_id": unique_id,
                "user": username,           "channel": label,
                "comment": question_text,   "reply": answer_text,
                "post": permalink,          "status": "DB_FAILED"
            }
        )
    return db_success


# ===============================
# MAIN HANDLER
# ===============================
def handle_complaint(
    data, long_access_token, brand_id, key=None, label=None,
    category="", subcategory="", subcat_detail="", notes="",
    received_at=None, interaksi_type=None, gender=None, guard_context=None, token_acc=None, **kwargs 
):
    """
    parameter `key` (Gemini API key) ditambahkan untuk keperluan
    prompt-based intent detection (detect_complaint_channel_status).

    parameter `guard_context` disiapkan di processor.py setelah classifier.
    Product Guard hanya dijalankan bila needs_product_guard=True, sehingga hasilnya
    dapat berupa guard aktif atau guard kosong yang valid. Service ini tidak
    memanggil ulang Product Guard. Nilai None juga diperlakukan sebagai tidak ada
    guard agar jalur complaint tetap fail-open dan tidak menambah Gemini call.
    independen dari klasifikasi jenis komplain. Dipakai di sini untuk
    menangkap kasus user komplain sambil nyebut produk yang sudah
    discontinued atau produk yang gak dikenal sama sekali, supaya bot
    tidak mengonfirmasi/mengabaikan begitu saja lewat jawaban komplain
    generik.
    """
    logger.info(f"[complaint_service] Start Processing | Brand: {brand_id} | Label: {label}")

    if label == "comment":
        unique_id = data.get("changes", [{}])[0].get("value", {}).get("id")
    else:
        unique_id = data["messaging"][0]["message"].get("mid")

    if not unique_id:
        logger.warning(f"[complaint_service] unique_id not found | brand={brand_id} label={label}")
        return

    tracking_id = build_tracking_id(unique_id)

    with complaint_lock:
        if unique_id in replied_complaints_cache:
            log_complaint_status(
                tracking_id, unique_id, "UNKNOWN", COMPLAINT_DUPLICATE,
                "duplicate_cache", detail="complaint already handled"
            )
            return
        replied_complaints_cache[unique_id] = time_module.time()

    brand_config = load_brand_config(brand_id) or {}
    db_meta      = brand_config.get("metadata", {})

    # Gemini client untuk intent detection (dibuat sekali per request)
    gemini_client = None
    gemini_model  = brand_config.get("model", {}).get("name")
    if key:
        try:
            gemini_client = get_gemini_client(key)
        except Exception:
            logger.warning(
                f"[complaint_service] Failed to init Gemini client | brand={brand_id} | "
                f"tracking_id={tracking_id}"
            )
            gemini_client = None
    else:
        logger.warning(
            f"[complaint_service] Gemini API key (`key`) tidak diberikan ke handle_complaint | "
            f"brand={brand_id} | tracking_id={tracking_id} | "
            f"intent detection akan fallback ke keyword-based"
        )

    user_gender  = gender if gender else "default"
    greet        = get_metadata_value(db_meta.get("greetings"), user_gender)
    closing_raw  = get_metadata_value(db_meta.get("closing_statement"))

    try:    final_closing = closing_raw.format(greet=greet)
    except: final_closing = closing_raw

    bot_id      = db_meta.get("bot_id",        "Bot123_DSA")
    agent_code  = db_meta.get("agent_code",    "BOT_DSA")
    db_brand    = db_meta.get("db_brand_name", brand_id.upper())
    db_group    = db_meta.get("db_group",      "GENERAL-GRP")
    branch_code = db_meta.get("branch_code",   "DEFAULT")

    if label == "comment":
        user_id = data.get("entry", [{}])[0].get("id")
    else:
        user_id = data["messaging"][0]["recipient"]["id"]

    username         = "UNKNOWN"
    comment_text     = ""
    permalink        = ""
    dm_text_received = ""

    try:
        if label == "comment":
            value        = data["changes"][0]["value"]
            comment_id   = value["id"]
            sender_id    = value["from"]["id"]
            username     = value["from"].get("username", "Customer")
            comment_text = value.get("text", "")
            media_id     = value.get("media", {}).get("id", "")

            post_owner_utama = ""
            if media_id:
                r = requests.get(
                    f"https://graph.instagram.com/{media_id}",
                    params={"fields": "permalink,username", "access_token": long_access_token},
                    timeout=30
                )
                if r.status_code == 200:
                    res_data         = r.json()
                    permalink        = res_data.get("permalink", "")
                    post_owner_utama = res_data.get("username", "").lower()

            my_username = get_my_username(long_access_token, brand_id)

            is_mentioned = (
                my_username and
                f"@{my_username}" in comment_text.lower()
            )

            if my_username and my_username != post_owner_utama and not is_mentioned:
                with complaint_lock: replied_complaints_cache.pop(unique_id, None)
                log_complaint_status(
                    tracking_id, unique_id, username, COMPLAINT_SKIPPED, "collab_guard",
                    comment_text=comment_text, permalink=permalink,
                    detail=f"bot={my_username} owner={post_owner_utama} mentioned={is_mentioned}"
                )
                return

            if my_username and username.lower() == my_username:
                with complaint_lock: replied_complaints_cache.pop(unique_id, None)
                log_complaint_status(
                    tracking_id, unique_id, username, COMPLAINT_SKIPPED, "self_reply_guard",
                    comment_text=comment_text, permalink=permalink,
                    detail="commenter is bot itself"
                )
                return

            channel_status = detect_complaint_channel_status(
                gemini_client, gemini_model, comment_text, tracking_id,
                token_acc=token_acc, brand_id=brand_id, username=username,
            )
            if channel_status == "dm_belum_dibalas":
                _handle_dm_belum_dibalas(
                    tracking_id, unique_id, username, comment_id, comment_text, permalink,
                    greet, final_closing, label, category, subcategory, subcat_detail, notes,
                    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
                    long_access_token, brand_id
                )
                return
            elif channel_status == "channel_lain_belum_direspon":
                _handle_channel_lain_belum_direspon(
                    tracking_id, unique_id, username, comment_id, comment_text, permalink,
                    greet, final_closing, label, category, subcategory, subcat_detail, notes,
                    received_at, db_brand, db_group, bot_id, branch_code, agent_code,
                    long_access_token, brand_id
                )
                return

            # --- PRODUCT CATALOG GUARD: discontinued / unknown product ---
            # Dicek SEBELUM redirect & sebelum jawaban komplain generik, supaya
            # user yang nyebut produk discontinued/tidak dikenal langsung
            # dikasih jawaban yang sesuai, bukan jawaban komplain umum yang
            # seolah-olah mengonfirmasi produknya ada/valid.
            if _handle_product_catalog_guard(
                tracking_id, unique_id, username, comment_id, comment_text, permalink,
                greet, final_closing, label, category, subcategory, subcat_detail, notes,
                received_at, db_brand, db_group, bot_id, branch_code, agent_code,
                long_access_token, brand_id, guard_context
            ):
                return

            if ENABLE_PRODUCT_REDIRECT:
                detected_brand_id, detect_score, is_other_product, via_explicit = \
                    _detect_complaint_product(comment_text, brand_id)

                if is_other_product and via_explicit and _is_brand_in_mapping(detected_brand_id):
                    _handle_redirect_other_product(
                        tracking_id, unique_id, username, comment_id, comment_text, permalink,
                        greet, final_closing, label, category, subcategory, subcat_detail, notes,
                        received_at, db_brand, db_group, bot_id, branch_code, agent_code,
                        long_access_token, brand_id, detected_brand_id, detect_score, via_explicit
                    )
                    return
            else:
                logger.info(
                    f"[complaint_service] Product redirect feature disabled "
                    f"(ENABLE_PRODUCT_REDIRECT=False) | tracking_id={tracking_id} | "
                    f"comment={comment_text[:100]}"
                )

            jawaban_dm = (
                f"Halo {greet} {username},\n\n"
                f"Mohon maaf atas ketidaknyamanannya. Untuk membantu kami menindaklanjuti keluhan {greet}, "
                f"mohon lengkapi data berikut ya:\n\n"
                f"Nama:\nAlamat:\nNo. Telepon:\nDetail Keluhan:\n\n"
                f"Terima kasih. {final_closing} 🙏"
            )
            dm_url  = f"https://graph.instagram.com/v24.0/{user_id}/messages"
            headers = {"Authorization": f"Bearer {long_access_token}", "Content-Type": "application/json"}
            dm_resp = requests.post(
                dm_url, headers=headers,
                json={"recipient": {"id": sender_id}, "message": {"text": jawaban_dm}},
                timeout=30
            )
            dm_berhasil = (dm_resp.status_code == 200)

            if dm_berhasil:
                logger.info(f"[IG_DM] Success | user={username} | sender_id={sender_id}")
                jawaban_comment = (
                    f"Mohon maaf atas ketidaknyamanannya, {greet}. "
                    f"Agar bisa kami tindaklanjuti, silakan cek DM yang sudah kami kirimkan ya. "
                    f"{final_closing} 🙏"
                )
            else:
                logger.info(
                    f"[COMPLAINT_DM_FALLBACK] user={username} | sender_id={sender_id} | "
                    f"reason=instagram_permission_restriction | fallback=comment_reply"
                )
                jawaban_comment = (
                    f"Mohon maaf atas ketidaknyamanannya, {greet}. "
                    f"Untuk menindaklanjuti keluhan ini, mohon hubungi kami melalui DM Instagram "
                    f"terlebih dahulu ya agar data {greet} tetap aman. {final_closing} 🙏"
                )

            time_module.sleep(random.randint(5, 12))

            reply_url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"
            resp      = requests.post(
                reply_url,
                params={"message": jawaban_comment, "access_token": long_access_token},
                timeout=30
            )

            if resp.status_code != 200:
                with complaint_lock: replied_complaints_cache.pop(unique_id, None)
                log_complaint_status(
                    tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED, "send_comment_reply",
                    comment_text=comment_text, permalink=permalink,
                    error=f"status={resp.status_code} body={resp.text}"
                )
                log_final_outcome(
                    tracking_id, unique_id, username, COMPLAINT_COMMENT_FAILED,
                    label=label, comment_text=comment_text, permalink=permalink,
                    error=f"IG comment reply failed status={resp.status_code}", brand_id=brand_id
                )
                return

            log_complaint_status(
                tracking_id, unique_id, username, COMPLAINT_SUCCESS, "complaint_handled",
                comment_text=comment_text, permalink=permalink, detail=f"channel={label}"
            )
            log_final_outcome(
                tracking_id, unique_id, username, COMPLAINT_SUCCESS,
                label=label, comment_text=comment_text, permalink=permalink, brand_id=brand_id
            )

            q_date      = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
            cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
            shifting    = "OFFICE HOUR" if time(8, 0) <= q_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
            sla         = int((cs_ans_date - q_date).total_seconds())

            _db_log(
                tracking_id, unique_id, username, label,
                comment_text, jawaban_comment, permalink,
                q_date, cs_ans_date, shifting, sla,
                category, subcategory, subcat_detail, notes,
                db_brand, db_group, bot_id, branch_code, agent_code,
                channel_type="COMMENT"
            )

        else:
            messaging        = data["messaging"][0]
            sender_id        = messaging["sender"]["id"]
            dm_text_received = messaging.get("message", {}).get("text", "")

            if sender_id == user_id:
                with complaint_lock: replied_complaints_cache.pop(unique_id, None)
                return

            p_res    = requests.get(
                f"https://graph.instagram.com/{sender_id}",
                params={"fields": "username", "access_token": long_access_token},
                timeout=30
            )
            username = "Customer"
            if p_res.status_code == 200:
                try:    username = p_res.json().get("username", "Customer")
                except: username = "Customer"

            time_module.sleep(random.randint(3, 8))

            jawaban_dm = (
                f"Halo {greet} {username},\n\n"
                f"Mohon maaf atas ketidaknyamanannya. Untuk membantu kami menindaklanjuti keluhan {greet}, "
                f"mohon lengkapi data berikut ya:\n\n"
                f"Nama:\nAlamat:\nNo. Telepon:\nDetail Keluhan:\n\n"
                f"Terima kasih. {final_closing} 🙏"
            )
            dm_url  = f"https://graph.instagram.com/v24.0/{user_id}/messages"
            headers = {"Authorization": f"Bearer {long_access_token}", "Content-Type": "application/json"}
            dm_resp = requests.post(
                dm_url, headers=headers,
                json={"recipient": {"id": sender_id}, "message": {"text": jawaban_dm}},
                timeout=30
            )

            if dm_resp.status_code != 200:
                with complaint_lock: replied_complaints_cache.pop(unique_id, None)
                logger.error(
                    f"[COMPLAINT_DM_FAILED] user={username} sender_id={sender_id} "
                    f"status={dm_resp.status_code}",
                    exc_info=True,
                    extra={"error": "COMPLAINT_DM_FAILED", "tracking_id": tracking_id,
                           "unique_id": unique_id}
                )
                log_final_outcome(
                    tracking_id, unique_id, username, COMPLAINT_DM_FAILED,
                    label=label, comment_text=dm_text_received, permalink="DM",
                    error=f"IG DM failed status={dm_resp.status_code}", brand_id=brand_id
                )
                return

            logger.info(f"[IG_DM] Success | user={username} | sender_id={sender_id}")

            try:    cs_rec_date = timestamp_to_wib(received_at) if received_at else datetime.now(WIB).replace(tzinfo=None)
            except: cs_rec_date = datetime.now(WIB).replace(tzinfo=None)

            cs_ans_date = datetime.now(WIB).replace(tzinfo=None)
            shifting    = "OFFICE HOUR" if time(8, 0) <= cs_rec_date.time() < time(17, 0) else "AFTER OFFICE HOUR"
            sla         = int((cs_ans_date - cs_rec_date).total_seconds())

            db_success = _db_log(
                tracking_id, unique_id, username, label,
                dm_text_received, jawaban_dm, "DM",
                cs_rec_date, cs_ans_date, shifting, sla,
                category, subcategory, subcat_detail, notes,
                db_brand, db_group, bot_id, branch_code, agent_code,
                channel_type="DM"
            )

            if db_success:
                log_final_outcome(
                    tracking_id, unique_id, username, COMPLAINT_SUCCESS,
                    label=label, comment_text=dm_text_received, permalink="DM", brand_id=brand_id
                )

    except Exception as e:
        if unique_id:
            with complaint_lock: replied_complaints_cache.pop(unique_id, None)

        safe_username = locals().get("username", "UNKNOWN")
        safe_comment  = locals().get("comment_text") if label == "comment" else locals().get("dm_text_received")
        safe_link     = locals().get("permalink")    if label == "comment" else "DM"

        log_complaint_status(
            tracking_id, unique_id or "UNKNOWN", safe_username, COMPLAINT_FAILED,
            "handle_complaint_exception",
            comment_text=safe_comment, permalink=safe_link, error=str(e)
        )
        log_final_outcome(
            tracking_id, unique_id or "UNKNOWN", safe_username, COMPLAINT_FAILED,
            label=label, comment_text=safe_comment, permalink=safe_link,
            error=str(e), brand_id=brand_id
        )

    finally:
        if gemini_client is not None:
            try: del gemini_client
            except: pass
        gc.collect()
