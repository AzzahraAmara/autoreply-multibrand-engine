import time
import logging
import traceback
import os
import re
import requests
from datetime import datetime, timezone, timedelta

from core.config_loader import get_brand_from_account, load_brand_config
from core.engine_wrapper import classify, detect_complaint
from services.comment_service import (
    handle_comment, get_thread_history, get_my_ig_username,
    _get_media_info_cached, replied_comments_cache, comment_lock,
)
from services.complaint_service import handle_complaint
from services.fallback_service import handle_fallback
from services.interaction_service import story_mention
from services.utils.agency_checker import is_agency_turn
from services.database_service import insert_socmed_question, TokenAccumulator, is_comment_processed
from services.complaint_service import replied_complaints_cache, complaint_lock
from services.fallback_service import replied_fallback_cache, fallback_lock
from services.utils.text_processing import extract_mentioned_usernames
# ── PRODUCT CATALOG GUARD ──
from services.product_catalog_service import run_product_guard
from core.bot_rules import set_rules_context, clear_rules_context

# 1 = classify + guard digabung jadi satu call LLM (hemat 1 call per komentar produk).
# 0 = perilaku lama (guard dan classify dua call terpisah).
GUARD_CLASSIFY_MERGED = os.getenv("GUARD_CLASSIFY_MERGED", "1") != "0"

# Hanya berlaku kalau GUARD_SKIP_MODE=on. 1 = komentar yang dilewati gerbang kode TAPI
# classifier bilang needs_product_guard=true dijalankan lewat guard terpisah (fail-open,
# menambah 1 call hanya pada kasus itu). 0 (default) = tidak ada call tambahan; kasusnya
# hanya dicatat di log [GUARD_SKIPPED] supaya bisa diukur dulu.
GUARD_SKIP_FAILOPEN_CALL = os.getenv("GUARD_SKIP_FAILOPEN_CALL", "0") == "1"

# Komentar emoji/simbol saja -> tanpa classify LLM (lihat [TRIVIAL_REACTION_FASTPATH]).
TRIVIAL_REACTION_FASTPATH = os.getenv("TRIVIAL_REACTION_FASTPATH", "1") != "0"
_TRIVIAL_ALNUM_RE = re.compile(r"[A-Za-z0-9@]")

logger = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))

def now_wib():
    return datetime.now(WIB).replace(tzinfo=None)


# ===============================================================
# GUARD CONTEXT SAFETY NET
# ===============================================================
_EMPTY_SUB_GUARD = {
    "product_guard": {
        "has_unknown_product": False,
        "unknown_terms": [],
        "instruction": "",
        "customer_message_template": None,
        "suggested_alternatives": [],
    },
    "discontinued_guard": {
        "has_discontinued_product": False,
        "discontinued_terms": [],
        "instruction": "",
        "customer_message_template": None,
    },
    "family_guard": {
        "has_family_mention": False,
        "matches": [],
        "instruction": "",
    },
    "other_brand_guard": {
        "has_other_brand_mention": False,
        "brand_name": None,
        "term": None,
        "instruction": "",
        "customer_message_template": None,
    },
}


def _normalize_guard_context(guard_context):
    """
    Jamin guard_context SELALU punya semua key yang diharapkan caller
    (processor.py & handle_comment/handle_complaint/handle_fallback),
    apapun yang di-return oleh run_product_guard(). Kalau ada key yang
    hilang, isi dengan struktur kosong yang aman -- JANGAN pernah biarkan
    KeyError menjalar ke pipeline utama gara-gara guard tambahan ini.
    """
    if not isinstance(guard_context, dict):
        logger.warning(
            f"[processor] run_product_guard() mengembalikan tipe tidak "
            f"terduga ({type(guard_context)}), fallback ke guard kosong."
        )
        guard_context = {}

    guard_context.setdefault("instruction", "")
    guard_context.setdefault("has_guard", False)

    for key, default_val in _EMPTY_SUB_GUARD.items():
        if key not in guard_context or not isinstance(guard_context.get(key), dict):
            if key in guard_context:
                logger.warning(
                    f"[processor] guard_context['{key}'] hilang/tidak valid "
                    f"dari run_product_guard() -- fallback ke default kosong."
                )
            guard_context[key] = dict(default_val)

    return guard_context


def _extract_comment_text(entry):
    """
    Ambil teks komentar mentah dari entry, tanpa bergantung pada label/step
    apapun. Dipakai buat gate produk yang jalan SEBELUM Step 1 & Step 2.
    Fail-safe: return "" kalau struktur payload gak sesuai ekspektasi
    (misal event bukan comment), guard function sendiri sudah handle text
    kosong dengan aman.
    """
    try:
        return (
            entry.get("changes", [{}])[0]
            .get("value", {})
            .get("text", "")
            or ""
        ).strip()
    except Exception:
        return ""


def _extract_commenter_username(entry):
    """
    Ambil username pengirim komentar LANGSUNG dari payload webhook, tanpa
    API call apapun. Dipakai buat self-reply/echo guard paling awal.
    Fail-safe: return "" kalau struktur payload gak sesuai ekspektasi (misal
    event ini DM, bukan comment) -- guard di process_event sudah handle
    string kosong dengan aman (skip check, lanjut seperti biasa).
    """
    try:
        return (
            entry.get("changes", [{}])[0]
            .get("value", {})
            .get("from", {})
            .get("username", "")
            or ""
        ).strip().lower()
    except Exception:
        return ""



# ===============================================================
# PRE-LLM GATES (tanpa Gemini, tanpa applock)
# ===============================================================
# Gerbang murah yang dulu baru jalan di dalam handle_comment/handle_complaint/
# handle_fallback, SESUDAH guard + classify (+cta) sudah dibayar. Dipindah ke
# sini supaya komentar yang pasti di-skip tidak membayar token sama sekali.
#
# SENGAJA tidak mengambil comment_processing_lock di sini: applock SQL Server
# milik handler dan tidak reentrant antar koneksi (handler akan gagal
# "distributed_lock_held" kalau processor sudah memegangnya). Di sini hanya
# cek baca-saja.
PRE_LLM_GATES_ENABLED = os.getenv("PRE_LLM_GATES_ENABLED", "1") == "1"
PRE_GATE_DB_CHECK     = os.getenv("PRE_GATE_DB_CHECK", "1") == "1"


def _inflight_or_recent(comment_id):
    """Peek (tanpa menulis) ke cache in-memory ketiga handler."""
    for cache, lock in (
        (replied_comments_cache,  comment_lock),
        (replied_complaints_cache, complaint_lock),
        (replied_fallback_cache,  fallback_lock),
    ):
        with lock:
            if comment_id in cache:
                return True
    return False


def pre_llm_gates(entry, brand_id, access_token, flow_group, *, check_thread_and_owner=True):
    """
    Return (skip_reason, media_post).
      skip_reason : str kalau komentar HARUS di-skip, None kalau lanjut.
      media_post  : dict info media dari cache (caption, username, permalink,
                    timestamp) atau None; dipakai ulang _fetch_guard_context
                    supaya tidak GET media dua kali.

    Fail-open: error/data tidak lengkap -> lanjut (handler tetap punya gerbang
    yang sama sebagai pengaman).
    Perilaku disamakan dengan handler:
      - reply-thread guard: sama dengan handle_comment (3.5)
      - owner != bot: skip hanya bila bot TIDAK di-mention. Kalau di-mention
        lanjut, karena handle_complaint masih memprosesnya.
    """
    try:
        change = entry.get("changes", [{}])[0].get("value", {})
    except Exception:
        return None, None

    comment_id = change.get("id")
    if not comment_id:
        return None, None

    comment_text = (change.get("text") or "").strip()
    parent_id    = change.get("parent_id", comment_id)
    media_id     = (change.get("media") or {}).get("id")

    # 1. duplikat in-flight / baru selesai (instance ini)
    if _inflight_or_recent(comment_id):
        return "duplicate_inflight", None

    bot_username = get_my_ig_username(access_token, brand_id) if check_thread_and_owner else ""

    # 2. reply-thread guard
    if check_thread_and_owner and bot_username and parent_id != comment_id:
        mentioned = [m.lower() for m in extract_mentioned_usernames(comment_text, exclude_username=None)]
        if bot_username.lower() not in mentioned:
            return "reply_thread_guard", None

    # 3. owner post != bot (media info di-cache 1 jam, dipakai ulang handler)
    media_post = None
    if media_id:
        try:
            media_post, _err = _get_media_info_cached(media_id, access_token)
        except Exception:
            logger.warning("[PRE_GATE] gagal ambil media info, lanjut fail-open", exc_info=True)
            media_post = None

    if check_thread_and_owner and media_post and bot_username:
        owner = (media_post.get("username") or "").lower()
        is_mentioned = f"@{bot_username}" in comment_text.lower()
        if owner and owner != bot_username and not is_mentioned:
            return "collab_guard", media_post

    # 4. sudah punya baris di DB (webhook vs reconciliation yang balapan)
    if PRE_GATE_DB_CHECK:
        try:
            if is_comment_processed(comment_id, on_error=False):
                return "already_processed_db", media_post
        except Exception:
            logger.warning("[PRE_GATE] is_comment_processed error, lanjut fail-open", exc_info=True)

    return None, media_post


def _fetch_guard_context(entry, access_token, media_post=None):
    """
    Ambil CAPTION postingan + THREAD HISTORY (kalau komentar ini reply)
    SEBELUM guard jalan, supaya guard punya konteks yang sama seperti yang
    dipakai buat generate jawaban akhir nanti (bukan cuma teks komentar
    mentah tanpa konteks apapun).

    Kenapa ini penting: komentar pendek/ambigu
    gak bisa ditentukan relevan/nggaknya terhadap brand cuma dari teksnya,
    perlu tahu postingannya lagi bahas apa, atau apakah ini
    balasan dari percakapan yang sudah menyinggung produk brand ini.

    Fail-safe: return ("", "") kalau struktur payload gak sesuai ekspektasi
    atau API call gagal -- guard TETAP jalan (cuma tanpa konteks tambahan),
    gak boleh bikin seluruh pipeline gagal gara-gara ini.
    """
    caption = ""
    thread_history = ""
    permalink = ""  

    try:
        change = entry.get("changes", [{}])[0].get("value", {})
        media_id          = change.get("media", {}).get("id")
        comment_id        = change.get("id")
        parent_comment_id = change.get("parent_id", comment_id)
    except Exception:
        logger.warning("[processor] Gagal parse entry untuk guard context", exc_info=True)
        return caption, thread_history, permalink   

    if isinstance(media_post, dict) and media_post:
        # pakai hasil cache dari pre_llm_gates -> hemat 1 GET
        caption   = media_post.get("caption", "") or ""
        permalink = media_post.get("permalink", "") or ""
    elif media_id and access_token:
        try:
            media_resp = requests.get(
                f"https://graph.instagram.com/{media_id}",
                params={"fields": "caption,permalink", "access_token": access_token},  
                timeout=30
            )
            if media_resp.status_code == 200:
                _data = media_resp.json()
                caption   = _data.get("caption", "") or ""
                permalink = _data.get("permalink", "") or ""   
            else:
                logger.warning(
                    f"[processor] Fetch caption untuk guard context gagal | "
                    f"status={media_resp.status_code} | media_id={media_id}"
                )
        except Exception:
            logger.warning("[processor] Exception saat fetch caption untuk guard context", exc_info=True)

    if parent_comment_id and comment_id and parent_comment_id != comment_id and access_token:
        try:
            thread_history = get_thread_history(parent_comment_id, access_token)
        except Exception:
            logger.warning("[processor] Exception saat fetch thread_history untuk guard context", exc_info=True)

    return caption, thread_history, permalink


def _fetch_media_permalink(entry, access_token):
    """
    Versi ringan _fetch_guard_context(): hanya ambil permalink postingan
    (1 GET), tanpa caption & thread_history. Dipakai jalur handover agency
    policy "all", yang tidak butuh konteks guard tapi tetap butuh QuestionLink
    untuk DB. Fail-safe: return "" kalau gagal.
    """
    try:
        media_id = entry.get("changes", [{}])[0].get("value", {}).get("media", {}).get("id")
        if not (media_id and access_token):
            return ""
        resp = requests.get(
            f"https://graph.instagram.com/{media_id}",
            params={"fields": "permalink", "access_token": access_token},
            timeout=30
        )
        if resp.status_code == 200:
            return resp.json().get("permalink", "") or ""
    except Exception:
        logger.warning("[processor] Gagal fetch permalink untuk handover agency", exc_info=True)
    return ""

def _process_event_impl(data, ctx):
    try:
        received_at = time.time()
        
        if not data or "entry" not in data:
            return
        
        entry = data["entry"][0]

        # =====================================================
        # QUESTION_DATE TIMESTAMP (khusus jalur reconciliation)
        # =====================================================
        # received_at (di atas) = waktu proses BERJALAN -- dipakai apa
        # adanya untuk is_agency_turn() (logic office-hour tetap ngikut
        # kondisi SEKARANG, bukan histori comment). Tapi untuk QuestionDate
        # yang di-insert ke DB (dipakai comment_service.py/complaint_service.py/
        # fallback_service.py lewat parameter received_at yang DIOPER ke
        # handler di bawah), kalau payload ini datang dari reconciliation
        # (punya field "original_comment_timestamp", webhook asli Meta tidak
        # punya field ini), pakai timestamp comment ASLI itu -- supaya gap
        # QuestionDate vs CSAnswerDate di DB reflect keterlambatan
        # reconciliation yang sebenarnya, bukan selalu keliatan kecil.
        question_date_ts = received_at
        try:
            _orig_ts = (
                entry.get("changes", [{}])[0]
                .get("value", {})
                .get("original_comment_timestamp")
            )
            if _orig_ts:
                question_date_ts = datetime.fromisoformat(
                    _orig_ts.replace("Z", "+00:00")
                ).timestamp()
        except Exception:
            logger.warning(
                "[processor] Gagal parse original_comment_timestamp, fallback ke received_at",
                exc_info=True,
            )
            question_date_ts = received_at

        # =====================================================
        # FLOW GROUP
        # =====================================================
        flow_group = "UNKNOWN_FLOW"

        try:
            if "changes" in entry:
                flow_unique_id = (
                    entry.get("changes", [{}])[0]
                    .get("value", {})
                    .get("id")
                )
                if flow_unique_id:
                    flow_group = flow_unique_id
        except Exception:
            pass

        ig_account_id = entry.get("id")

        if not ig_account_id:
            logger.warning("[processor] IG account id not found")
            return
        
        try:
            if "changes" in entry:
                flow_unique_id = (
                    entry.get("changes", [{}])[0]
                    .get("value", {})
                    .get("id")
                )
                if flow_unique_id:
                    flow_group = f"FLOW-{flow_unique_id}"
        except Exception:
            pass

        ig_account_id = entry.get("id")

        # =====================================================================
        # 1. Identifikasi Brand
        # =====================================================================
        brand_id = get_brand_from_account(ig_account_id)
        if brand_id is None:
            logger.info(f"[Processor] Event ignored: Account {ig_account_id} is not in pilot brands.")
            return 

        brand_config = load_brand_config(brand_id)
        if brand_config is None:
            return

        # BARU: 1 TokenAccumulator per komentar/event, dibuat SEKALI di sini
        # (brand_id & flow_group udah pasti ada di titik ini) dan diteruskan
        # ke SEMUA fungsi di bawah yang manggil Gemini (guard, classify, CTA,
        # generate, compliance-check, retry, fallback) -- supaya semuanya
        # akumulasi ke SATU tempat, lalu di-flush() jadi SATU baris DB per
        # komentar (bukan banyak baris per stage kayak sebelumnya).
        token_acc = TokenAccumulator(tracking_id=flow_group, brand_id=brand_id)
        ctx["token_acc"] = token_acc                     
        api_key      = os.getenv("GEMINI_API_KEY")
        access_token = brand_config["instagram"]["long_access_token"]
        db_meta      = brand_config.get("metadata", {})

        # =====================================================================
        # 1.4. GERBANG PALING AWAL: Self-Reply / Echo Guard
        # =====================================================================
        commenter_username = _extract_commenter_username(entry)
        if commenter_username:
            bot_username = get_my_ig_username(access_token, brand_id)
            if bot_username and commenter_username == bot_username:
                logger.info(
                    f"[processor] Skip early: comment ini balasan bot sendiri | "
                    f"brand={brand_id} | user={commenter_username} | flow_group={flow_group}"
                )
                return

        # =====================================================================
        # 1.5. Step 1: Klasifikasi Platform 
        # =====================================================================
        label = classify(entry, access_token)
        logger.info(f"[processor] Step 1 Label: {label}")

        if label != "comment":
            logger.info(f"[processor] Skipping non-comment event (Label: {label}) for {brand_id}")
            return

        if label in ("skip", "waiting", "OK") or not label:
            return


        # =====================================================================
        # AGENCY CHECK - Policy ALL: langsung return TANPA Gemini
        # =====================================================================
        # DIPINDAH ke SEBELUM Product Guard (sebelumnya jalan sesudahnya).
        # Alasan: untuk policy "all" saat jam handover, komentar tidak dibalas
        # bot sama sekali, jadi guard_context-nya tidak pernah dipakai -- tapi
        # dulu run_product_guard() (1 call Gemini, ~5-10k token) tetap jalan
        # dan terbuang. is_agency_turn() hanya butuh brand_config + waktu,
        # tidak bergantung pada guard/classifier.
        is_agency   = is_agency_turn(brand_config, timestamp=received_at)
        handoff_cfg = brand_config.get("agency_handoff", {})
        rules       = handoff_cfg.get("handoff_rules", {})
        policy      = rules.get("policy", "none")

        # Diisi ulang oleh _fetch_guard_context() di bawah untuk jalur normal;
        # untuk jalur handover "all" diisi _fetch_media_permalink() (tanpa
        # caption/thread_history yang memang tidak dibutuhkan di sini).
        guard_permalink = ""

        # Helper: ambil data komentar untuk DB log agency
        def _get_agency_comment_data():
            try:
                change = entry.get("changes", [{}])[0].get("value", {})
                return {
                    "username":     change.get("from", {}).get("username", ""),
                    "comment_text": (change.get("text") or "").strip(),
                    "permalink":    change.get("media", {}).get("permalink", "") or guard_permalink,
                }
            except Exception:
                return {"username": "", "comment_text": "", "permalink": guard_permalink or ""}

        if is_agency and policy == "all":
            logger.info(
                f"[ROUTING_DECISION] Brand: {brand_id} | Policy: ALL | "
                f"Action: SILENT MODE (Handed over entirely to Agency)."
            )

            # Permalink untuk kolom QuestionLink di DB: dulu didapat gratis dari
            # _fetch_guard_context(); sekarang cukup 1 GET ringan, hanya kalau
            # payload webhook sendiri tidak membawa permalink.
            try:
                _payload_permalink = (
                    entry.get("changes", [{}])[0].get("value", {})
                    .get("media", {}).get("permalink", "")
                )
            except Exception:
                _payload_permalink = ""
            if not _payload_permalink:
                guard_permalink = _fetch_media_permalink(entry, access_token)

            _d        = _get_agency_comment_data()
            _now      = now_wib()
            _shifting = "OFFICE HOUR" if 8 <= _now.hour < 17 else "AFTER OFFICE HOUR"

            insert_socmed_question(
                _d["username"].upper() or None,
                f"https://www.instagram.com/{_d['username']}/" if _d["username"] else None,
                _d["permalink"] or None,
                _now, _now, None,
                _shifting,
                None, None, None, None,             # Category, SubCategory, SubCategoryDetail, Note
                _d["comment_text"] or None,
                None,                               # CSAnswered
                "1", "NO", "INSTAGRAM", "COMMENT",
                db_meta.get("db_brand_name", brand_id.upper()),
                None,
                db_meta.get("db_group", "GENERAL-GRP"),
                "HANDOVER_AGENCY",            # PegawaiID
                None,
                db_meta.get("branch_code", "DEFAULT"),
                None,
                _now,
                None, None, None,
                None, None, None, None,
                "INBOUND",
                None,                               # txtJenisInteraksi
                None, None, None,                   # txtKategoriInteraksi, txtStatusComplaint, txtNodataImage
                None,
                tracking_id=flow_group
            )
            # Guard TIDAK lagi jalan sebelum titik ini, jadi biasanya token_acc
            # masih kosong. flush() tetap dipanggil supaya perilaku pelaporan
            # (1 baris DS_BOY_AR per komentar, termasuk handover) tidak berubah.
            token_acc.username = _d["username"] or ""
            token_acc.flush(jenis="comment", prompt_input="", prompt_output="")
            return


        # =====================================================================
        # 1.6. GERBANG KEDUA: Product Claim Guard
        # =====================================================================
        # Dijalankan SEBELUM Step 2 (AI classifier kategori), supaya
        # hasilnya TIDAK bergantung pada hasil klasifikasi kategori. Kalau
        # classifier salah kategori (misal komentar sharing malah ke-label
        # "complaint" atau "cant answer"), guard ini tetap sudah terdeteksi
        # duluan dan tetap dipass ke jalur manapun yang akhirnya dipilih di
        # bawah. Sekarang jalan SETELAH label dipastikan "comment", supaya event non-comment tidak ikut bayar guard.

        # =====================================================================
        # 1.55. PRE-LLM GATES (non-LLM): sebelum guard/classify bayar token
        # =====================================================================
        pre_media_post = None
        if PRE_LLM_GATES_ENABLED:
            # policy "filtered" + jam handover: reply antar-user / post collab
            # dulu masih bisa jadi baris HANDOVER_AGENCY lewat classify, jadi
            # untuk kasus itu hanya cek duplikat yang dijalankan.
            _agency_filtered = bool(is_agency and policy == "filtered")
            skip_reason, pre_media_post = pre_llm_gates(
                entry, brand_id, access_token, flow_group,
                check_thread_and_owner=not _agency_filtered,
            )
            if skip_reason:
                logger.info(
                    f"[PRE_GATE] skip reason={skip_reason} | brand={brand_id} | "
                    f"flow_group={flow_group} | "
                    f"comment={_extract_comment_text(entry)[:100]}"
                )
                return

        raw_comment_text = _extract_comment_text(entry)
        guard_caption, guard_thread_history, guard_permalink = _fetch_guard_context(
            entry, access_token, media_post=pre_media_post
        )
        # Konteks untuk aturan universal bersyarat (core/bot_rules.py, Poin 8-14). Murni kode.
        try:
            set_rules_context(raw_comment_text, guard_caption, bool(guard_thread_history))
        except Exception:
            logger.warning("[processor] set_rules_context gagal (aturan dikirim penuh)", exc_info=True)

        # ── MERGED classify+guard: gerbang kode jalan dulu (tanpa LLM). Kalau LLM guard
        # memang dibutuhkan, promptnya dititipkan ke call classify (1 call total).
        guard_prep = None
        guard_context = None
        resolved_api_key = api_key or ""

        def _call_guard(parsed_override=None, prepare_only=False,
                        classifier_needs_guard=None, force_llm=False):
            try:
                if parsed_override is None:
                    return run_product_guard(
                        raw_comment_text, brand_id, resolved_api_key,
                        caption=guard_caption, thread_history=guard_thread_history,
                        token_acc=token_acc, tracking_id=flow_group,
                        prepare_only=prepare_only,
                        classifier_needs_guard=classifier_needs_guard, force_llm=force_llm,
                    )
                return run_product_guard(
                    raw_comment_text, brand_id, resolved_api_key,
                    caption=guard_caption, thread_history=guard_thread_history,
                    token_acc=token_acc, tracking_id=flow_group,
                    prepare_only=prepare_only, parsed_override=parsed_override,
                    classifier_needs_guard=classifier_needs_guard, force_llm=force_llm,
                )
            except Exception:
                logger.warning(
                    f"[processor] run_product_guard() melempar exception -- "
                    f"fallback ke guard kosong | brand={brand_id} | flow_group={flow_group}"
                )
                return {}

        def _post_guard(gc):
            # Normalisasi WAJIB: jamin semua key yang dibutuhkan di bawah selalu ada.
            gc = _normalize_guard_context(gc)
            if gc["has_guard"]:
                logger.info(
                    f"[PRODUCT_GUARD][PRE_CLASSIFIER] brand={brand_id} | "
                    f"flow_group={flow_group} | "
                    f"unknown={gc['product_guard'].get('unknown_terms')} | "
                    f"discontinued={gc['discontinued_guard'].get('discontinued_terms')} | "
                    f"family_matches={gc['family_guard'].get('matches')} | "
                    f"comment={raw_comment_text[:150]}"
                )
            try:
                logger.info(
                    f"[GUARD_MEASURE] brand={brand_id} | flow_group={flow_group} | "
                    f"product_related={gc.get('product_related')} | "
                    f"has_guard={gc.get('has_guard')} | "
                    f"guard_tokens={token_acc.stage_tokens.get('guard', 0)} | "
                    f"classify_guard_tokens={token_acc.stage_tokens.get('classify+guard', 0)} | "
                    f"comment_len={len(raw_comment_text)}"
                )
            except Exception:
                pass
            return gc

        if GUARD_CLASSIFY_MERGED:
            _prep = _call_guard(prepare_only=True)
            if isinstance(_prep, dict) and _prep.get("_guard_prepared"):
                guard_prep = _prep
            elif isinstance(_prep, dict) and _prep:
                guard_context = _prep  # diputuskan gerbang kode (tanpa LLM)

        if guard_prep is None:
            if guard_context is None:
                guard_context = _call_guard()
            guard_context = _post_guard(guard_context)

        # =====================================================================
        # 2. Step 2: AI Classifier
        # =====================================================================
        try:
            # [TOKEN] Poin 18 (versi aman): komentar yang isinya HANYA emoji/simbol (tanpa huruf,
            # angka, atau @mention) tidak perlu classify LLM -> label reaksi tetap (SHARING) dan
            # dibalas lewat jalur SHARING/pujian yang ringan. TRIVIAL_REACTION_FASTPATH=0 -> classify biasa.
            if (TRIVIAL_REACTION_FASTPATH and guard_prep is None and raw_comment_text.strip()
                    and not _TRIVIAL_ALNUM_RE.search(raw_comment_text)):
                logger.info(
                    f"[TRIVIAL_REACTION_FASTPATH] brand={brand_id} | flow_group={flow_group} | "
                    f"comment={raw_comment_text[:40]!r} -> classify LLM dilewati"
                )
                classifier_result = (
                    raw_comment_text, "not_complaint", "SHARING", "SHARING", "SHARING",
                    "TRIVIAL_REACTION_FASTPATH", "Informasi", "default", False, False, None, None,
                )
            else:
                classifier_result = detect_complaint(
                    entry,
                    label,
                    resolved_api_key,
                    access_token,
                    brand_id,
                    token_acc=token_acc,
                    guard_prep=guard_prep,
                )

            # -------------------------------------------------------------
            # VALIDASI KONTRAK RETURN
            # -------------------------------------------------------------
            # detect_complaint() sebelumnya mengembalikan 9 nilai.
            # Versi baru dapat mengembalikan metadata tambahan.
            #
            # Sembilan nilai pertama tetap dipakai oleh alur lama, sedangkan
            # nilai tambahan ditampung agar tidak terjadi:
            # ValueError: too many values to unpack (expected 9)
            # -------------------------------------------------------------
            if not isinstance(classifier_result, (tuple, list)):
                raise TypeError(
                    "detect_complaint() harus mengembalikan tuple/list, "
                    f"bukan {type(classifier_result).__name__}"
                )

            classifier_result_length = len(classifier_result)

            if classifier_result_length < 9:
                raise ValueError(
                    "detect_complaint() mengembalikan field kurang dari "
                    "kontrak minimum. "
                    f"Expected >= 9, got {classifier_result_length} | "
                    f"result={classifier_result!r}"
                )

            (
                text,
                jenis,
                category,
                subcategory,
                subcat_detail,
                notes,
                interaksi_type,
                gender,
                is_offtopic_spam_suspected,
                *classifier_extra,
            ) = classifier_result

            # -------------------------------------------------------------
            # DEFAULT METADATA CLASSIFIER TAMBAHAN
            # -------------------------------------------------------------
            # Nilai ini disediakan agar nanti dapat dipakai oleh routing
            # tanpa menimbulkan UnboundLocalError.
            #
            # Urutan classifier_extra belum diasumsikan secara paksa.
            # Setelah urutan resmi dari detect_complaint() diketahui,
            # mapping dapat dipindahkan ke kontrak yang lebih eksplisit.
            # -------------------------------------------------------------
            program_gate = None
            needs_human = False
            severity = None
            has_cta = None
            guard_parsed = None
            clf_needs_guard = None

            if classifier_extra:
                logger.info(
                    "[CLASSIFIER_CONTRACT] detect_complaint mengembalikan "
                    "metadata tambahan | brand=%s | flow_group=%s | "
                    "total_values=%s | extra_count=%s | extra_values=%r",
                    brand_id,
                    flow_group,
                    classifier_result_length,
                    len(classifier_extra),
                    classifier_extra,
                )

                # ---------------------------------------------------------
                # MAPPING KOMPATIBEL
                # ---------------------------------------------------------
                # Mapping berikut hanya diterapkan jika posisi tersedia.
                # Tidak menyebabkan IndexError jika versi lama hanya
                # mengembalikan sembilan nilai.
                # ---------------------------------------------------------
                # Kontrak detect_complaint (engine_wrapper): nilai ke-10 =
                # needs_product_guard, nilai ke-11 = has_cta. (Dulu nilai ke-10
                # salah dipetakan ke program_gate; variabel itu hanya dipakai
                # untuk log, jadi tidak ada efek perilaku.)
                clf_needs_guard = bool(classifier_extra[0])   # needs_product_guard

                if len(classifier_extra) >= 2:
                    has_cta = classifier_extra[1]

                # nilai ke-12 = JSON guard dari call gabungan classify+guard
                if len(classifier_extra) >= 3:
                    guard_parsed = classifier_extra[2]

                if len(classifier_extra) > 3:
                    logger.warning(
                        "[CLASSIFIER_CONTRACT] Ada metadata classifier "
                        "tambahan yang belum dipetakan | "
                        "brand=%s | flow_group=%s | "
                        "unmapped_count=%s | unmapped_values=%r",
                        brand_id,
                        flow_group,
                        len(classifier_extra) - 3,
                        classifier_extra[3:],
                    )

            # -------------------------------------------------------------
            # NORMALISASI OUTPUT DASAR
            # -------------------------------------------------------------
            # Menjaga downstream handler dari None atau tipe yang salah.
            # -------------------------------------------------------------
            text = str(text or "").strip()
            jenis = str(jenis or "").strip().lower()
            category = str(category or "GENERAL").strip() or "GENERAL"
            subcategory = (
                str(subcategory or "GENERAL").strip()
                or "GENERAL"
            )
            subcat_detail = (
                str(subcat_detail or "GENERAL").strip()
                or "GENERAL"
            )
            notes = str(notes or "").strip()
            interaksi_type = (
                str(interaksi_type or "Informasi").strip()
                or "Informasi"
            )
            gender = str(gender or "default").strip() or "default"
            is_offtopic_spam_suspected = bool(
                is_offtopic_spam_suspected
            )

            # Samakan kemungkinan variasi output label.
            jenis_aliases = {
                "cant_answer": "cant answer",
                "cant-answer": "cant answer",
                "cannot answer": "cant answer",
                "not complaint": "not_complaint",
                "not-complaint": "not_complaint",
            }
            jenis = jenis_aliases.get(jenis, jenis)

            allowed_jenis = {
                "complaint",
                "not_complaint",
                "cant answer",
                "skip",
            }

            if jenis not in allowed_jenis:
                logger.warning(
                    "[CLASSIFIER_CONTRACT] Nilai jenis tidak dikenali, "
                    "dialihkan ke cant answer | brand=%s | "
                    "flow_group=%s | original_jenis=%r",
                    brand_id,
                    flow_group,
                    jenis,
                )
                jenis = "cant answer"

                if not notes:
                    notes = "UNKNOWN_CLASSIFIER_INTENT"

            logger.info(
                "[processor] Step 2 Intent: %s | Cat: %s | "
                "SubCat: %s | Detail: %s | "
                "program_gate=%r | needs_human=%r | severity=%r",
                jenis,
                category,
                subcategory,
                subcat_detail,
                program_gate,
                needs_human,
                severity,
            )

        except Exception as e:
            logger.warning(
                f"Classifier failed: {e}",
                exc_info=True,
                extra={
                    "tracking_id": flow_group,
                    "unique_id": flow_group.replace("FLOW-", ""),
                    "username": None,
                    "brand_id": brand_id,
                    "channel": label,
                    "stage": "classifier_failed",
                    "status": "FAILED",
                    "error": "CLASSIFIER_FAILED",
                    "flow_group": flow_group,
                },
            )

            text = (
                entry.get("changes", [{}])[0]
                .get("value", {})
                .get("text", "")
            )
            jenis = "cant answer"
            category = "GENERAL"
            subcategory = "GENERAL"
            subcat_detail = "GENERAL"
            notes = "FAILED_TO_CLASSIFY"
            interaksi_type = "Informasi"
            gender = "default"
            is_offtopic_spam_suspected = False

            # Default metadata tambahan untuk jalur exception.
            classifier_extra = []
            program_gate = None
            needs_human = False
            severity = None
            has_cta = None
            guard_parsed = None
            clf_needs_guard = None

        if jenis == "skip":
            logger.info(
                "[processor] Classifier menghasilkan skip | "
                "brand=%s | flow_group=%s",
                brand_id,
                flow_group,
            )
            return

        # ── MERGED: selesaikan guard dari output call classify (tanpa call LLM guard).
        # guard_parsed kosong/tidak valid -> fallback ke call guard terpisah (perilaku lama).
        if guard_prep is not None:
            _ov = guard_parsed if isinstance(guard_parsed, dict) else None
            if _ov is None:
                logger.warning(
                    f"[MERGED_GUARD] fallback guard terpisah | brand={brand_id} | flow_group={flow_group}"
                )
            guard_context = _post_guard(
                _call_guard(parsed_override=_ov, classifier_needs_guard=clf_needs_guard)
            )

        # ── GUARD_SKIP_MODE=on: guard dilewati gerbang kode (classify jalan sendirian).
        # Catat apa kata classifier; fail-open (1 call guard terpisah) hanya kalau flag
        # GUARD_SKIP_FAILOPEN_CALL=1.
        elif isinstance(guard_context, dict) and guard_context.get("guard_skipped"):
            logger.info(
                f"[GUARD_SKIPPED] brand={brand_id} | flow_group={flow_group} | "
                f"clf_needs_guard={clf_needs_guard} | failopen_call={GUARD_SKIP_FAILOPEN_CALL} | "
                f"category={category} | comment={raw_comment_text[:100]!r}"
            )
            if GUARD_SKIP_FAILOPEN_CALL and clf_needs_guard:
                logger.warning(
                    f"[GUARD_SKIP_FAILOPEN] kode: tanpa kandidat, classifier: perlu guard -> "
                    f"jalankan guard terpisah | brand={brand_id} | flow_group={flow_group}"
                )
                guard_context = _post_guard(_call_guard(force_llm=True))

        # =====================================================================
        # AGENCY CHECK - Policy FILTERED: butuh hasil Gemini untuk filter label
        # =====================================================================
        if is_agency and policy == "filtered":
            allowed_labels = rules.get("allowed_labels", [])

            if ((category in allowed_labels) or (subcategory in allowed_labels)):
                logger.info(
                    f"[ROUTING_DECISION] Brand: {brand_id} | Policy: FILTERED | "
                    f"Match Label: {category}/{subcategory} | "
                    f"Action: SILENT MODE (Handed over to Agency)."
                )

                _d        = _get_agency_comment_data()
                _now      = now_wib()
                _shifting = "OFFICE HOUR" if 8 <= _now.hour < 17 else "AFTER OFFICE HOUR"
                insert_socmed_question(
                    _d["username"].upper() or None,
                    f"https://www.instagram.com/{_d['username']}/" if _d["username"] else None,
                    _d["permalink"] or None,
                    _now, _now, None,
                    _shifting,
                    None, None, None, None,         # Category, SubCategory, SubCategoryDetail, Note
                    _d["comment_text"] or None,
                    None,                           # CSAnswered
                    "1", "NO", "INSTAGRAM", "COMMENT",
                    db_meta.get("db_brand_name", brand_id.upper()),
                    None,
                    db_meta.get("db_group", "GENERAL-GRP"),
                    "HANDOVER_AGENCY",        # PegawaiID
                    None,
                    db_meta.get("branch_code", "DEFAULT"),
                    None,
                    _now,
                    None, None, None,
                    None, None, None, None,
                    "INBOUND",
                    None,                           # txtJenisInteraksi
                    None, None, None,               # txtKategoriInteraksi, txtStatusComplaint, txtNodataImage
                    None,
                    tracking_id=flow_group
                )
                # sama seperti policy "all" -- guard/classify sudah kepakai
                # token di atas, flush di sini biar gak ke-orphan.
                token_acc.username = _d["username"] or ""
                token_acc.flush(jenis="comment", prompt_input="", prompt_output="")
                return

            else:
                logger.info(
                    f"[ROUTING_DECISION] Brand: {brand_id} | Policy: FILTERED | "
                    f"No Match Label ({category}/{subcategory}) | "
                    f"Action: PROCEED TO BOT SERVICE."
                )

        if not is_agency:
            logger.info(
                f"[ROUTING_DECISION] Brand: {brand_id} | Policy Config: {policy} | "
                f"Status: Bot 24H or Active Working Hour | Action: PROCEED TO BOT SERVICE."
            )

        # =====================================================================
        # 4. Step 3: Routing ke Service Normal
        # =====================================================================
        # guard_context dipass ke SEMUA jalur di bawah, apapun hasil classifier
        # -- ini kuncinya, supaya false positive/negative classifier tidak lagi
        # bikin guard ke-skip total (SHARING/TESTIMONI
        # yang justru gak lewat handle_comment dengan guard aktif).

        # A. JALUR COMPLAINT via COMMENT
        if jenis == "complaint":

            handle_complaint(
                data=entry,
                long_access_token=access_token,
                brand_id=brand_id,
                key=api_key,
                label=label,
                category=category,
                subcategory=subcategory,
                subcat_detail=subcat_detail,
                notes=notes,
                received_at=question_date_ts,
                interaksi_type=interaksi_type,
                gender=gender,
                guard_context=guard_context,
                token_acc=token_acc,
            )

        # B. JALUR NOT_COMPLAINT via COMMENT
        elif jenis == "not_complaint":
            handle_comment(
                data=entry,
                key=api_key,
                long_access_token=access_token,
                category=category,
                subcategory=subcategory,
                subcat_detail=subcat_detail,
                notes=notes,
                received_at=question_date_ts,
                brand_id=brand_id,
                interaksi_type=interaksi_type,
                gender=gender,
                guard_context=guard_context,
                is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                token_acc=token_acc,
                has_cta=has_cta,
            )

        # C. JALUR CANT ANSWER via COMMENT
        elif jenis == "cant answer":
            handle_fallback(
                data=entry,
                key=api_key,
                long_access_token=access_token,
                label=label,
                category=category,
                subcategory=subcategory,
                subcat_detail=subcat_detail,
                notes=notes,
                received_at=question_date_ts,
                brand_id=brand_id,
                interaksi_type=interaksi_type,
                gender=gender,
                guard_context=guard_context,
                api_key=api_key,  
                token_acc=token_acc,
                is_offtopic_spam_suspected=is_offtopic_spam_suspected,
                has_cta=has_cta,
            )

        logger.info(f"[processor] Done ✓ Brand: {brand_id}")

    except Exception as e:
        safe_flow_group = locals().get("flow_group")
        safe_brand_id = locals().get("brand_id")
        safe_label = locals().get("label")
        logger.error(
            f"[processor] UNHANDLED ERROR: {e}",
            exc_info=True,
            extra={
                "tracking_id": safe_flow_group,
                "unique_id": (
                    str(safe_flow_group).replace("FLOW-", "")
                    if safe_flow_group is not None
                    else None
                ),
                "username": None,
                "brand_id": safe_brand_id,
                "channel": safe_label,
                "stage": "processor_unhandled_exception",
                "status": "FAILED",
                "error": "PROCESSOR_UNHANDLED_EXCEPTION",
                "flow_group": (
                    safe_flow_group
                    if safe_flow_group is not None
                    else "PROCESSOR_UNKNOWN"
                )
            }
        )
        traceback.print_exc()

def _flush_unflushed_tokens(data, ctx):
    """Safety net: token sudah terpakai tapi belum di-flush handler manapun."""
    acc = ctx.get("token_acc")
    if acc is None or acc.is_flushed or not acc.has_usage:
        return
    try:
        entry = data["entry"][0]
        if not acc.username:
            acc.username = _extract_commenter_username(entry)
        acc.flush(
            jenis="comment",
            prompt_input=_extract_comment_text(entry),
            prompt_output="",
        )
        logger.info(
            f"[TOKEN_SAFETY_NET] flush otomatis | tracking_id={acc.tracking_id} | "
            f"stages={acc.stage_summary()}"
        )
    except Exception:
        logger.warning(f"[processor] safety-net flush gagal | tracking_id={acc.tracking_id}", exc_info=True)


def process_event(data):          # nama publik tetap sama; app.py & check_comment_service tidak berubah
    ctx = {}
    try:
        _process_event_impl(data, ctx)
    finally:
        try:
            clear_rules_context()
        except Exception:
            pass
        _flush_unflushed_tokens(data, ctx)
