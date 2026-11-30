import os
import threading
import logging
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

from core.config_loader import load_brand_config, load_account_mapping
from core.processor import process_event
from services.ig_api import get_comments, get_media_list
from services.database_service import is_comment_processed, get_processed_comment_ids, try_acquire_run_lock, release_run_lock, run_lock_still_held
from services.comment_service import bot_already_replied, get_my_ig_username, get_my_ig_id, CommentGoneError
from services.utils.text_processing import extract_mentioned_usernames

logger = logging.getLogger(__name__)

ACTIVE_WINDOW_DAYS = 7

# Reply yang identity pengirimnya kosong tidak boleh diproses ulang: tidak
# aman untuk menganggapnya bukan balasan bot. Instagram akan tetap mengirim
# comment itu di setiap reconciliation selama masih berada di jendela aktif.
# Cache ini mencegah satu anomali yang sama menghasilkan monitoring berulang
# dalam proses scheduler yang sama, tanpa mengubah keputusan fail-closed.
AMBIGUOUS_REPLY_COOLDOWN_SECONDS = int(
    os.getenv("AMBIGUOUS_REPLY_COOLDOWN_SECONDS", "86400")
)
_ambiguous_reply_seen_at = {}
_ambiguous_reply_lock = threading.Lock()

# Comment yang sudah dihapus/di-hide di IG tidak akan pernah punya baris di DB. Kalau masih muncul
# di get_comments, jangan cek ulang (BQ + API call) di setiap siklus.
COMMENT_GONE_COOLDOWN_SECONDS = int(os.getenv("COMMENT_GONE_COOLDOWN_SECONDS", "21600"))
_comment_gone_seen_at = {}
_comment_gone_lock = threading.Lock()

# Satu file untuk dev & prod: environment dibaca dari env var APP_ENV ("dev" / "prod").
# Kalau tidak diset -> dianggap PROD (alert ERROR tetap menyala), supaya alert tidak mati diam-diam.
_IS_DEV_ENV = os.getenv("APP_ENV", "prod").strip().lower() in ("dev", "development", "local", "test")


def _ambiguous_reply_in_cooldown(comment_id):
    """Return True bila anomali payload yang sama sudah dicatat baru-baru ini."""
    now = time.monotonic()
    key = str(comment_id)
    with _ambiguous_reply_lock:
        seen_at = _ambiguous_reply_seen_at.get(key)
        if seen_at is None:
            return False
        if now - seen_at < AMBIGUOUS_REPLY_COOLDOWN_SECONDS:
            return True
        _ambiguous_reply_seen_at.pop(key, None)
    return False


def _remember_ambiguous_reply(comment_id):
    """Catat waktu anomali tanpa menyimpan data user atau payload."""
    with _ambiguous_reply_lock:
        _ambiguous_reply_seen_at[str(comment_id)] = time.monotonic()

def _comment_gone_in_cooldown(comment_id):
    now = time.monotonic()
    key = str(comment_id)
    with _comment_gone_lock:
        seen_at = _comment_gone_seen_at.get(key)
        if seen_at is None:
            return False
        if now - seen_at < COMMENT_GONE_COOLDOWN_SECONDS:
            return True
        _comment_gone_seen_at.pop(key, None)
    return False


def _remember_comment_gone(comment_id):
    with _comment_gone_lock:
        _comment_gone_seen_at[str(comment_id)] = time.monotonic()


def _log_account_not_ready(message: str):
    """ERROR di prod (akun pasti aktif -> alert beneran), WARNING di dev
    (akun testing wajar belum/nonaktif -> jangan spam email)."""
    if _IS_DEV_ENV:
        logger.warning(message)
    else:
        logger.error(message)


RUN_LOCK_HEARTBEAT_SECONDS = int(os.getenv("RUN_LOCK_HEARTBEAT_SECONDS", "60"))
_RUN_LOCK_LOST = threading.Event()


def _run_lock_heartbeat(lock_conn, stop_event):
    while not stop_event.wait(RUN_LOCK_HEARTBEAT_SECONDS):
        if not run_lock_still_held(lock_conn):
            _RUN_LOCK_LOST.set()
            logger.error(
                "[check_comment_service] RUN LOCK HILANG (koneksi lock putus / lock lepas) -- "
                "stop dispatch comment baru di siklus ini supaya tidak jalan paralel dengan siklus lain."
            )
            return

RECONCILE_MAX_WORKERS_PER_BRAND = int(os.getenv("RECONCILE_MAX_WORKERS_PER_BRAND", "20"))
RECONCILE_FETCH_MAX_WORKERS_PER_BRAND = int(os.getenv("RECONCILE_FETCH_MAX_WORKERS_PER_BRAND", "8"))

# Jadwal reconciliation 

# jam tetap 3x/hari (untuk prod) :
# RECONCILIATION_SCHEDULE = {"trigger": "cron", "hour": "8,12,16", "minute": 0}

# interval tiap 15 menit (untuk dev)
RECONCILIATION_SCHEDULE = {"trigger": "interval", "minutes": int(os.getenv("RECONCILIATION_INTERVAL_MINUTES", "5"))}

def get_brand_ids():
    """
    Ambil semua brand_id dari account_mapping.yaml, biar otomatis ikut
    daftar brand yang sudah terdaftar (gak perlu diisi manual).
    """
    mapping = load_account_mapping().get("accounts", {})
    return sorted(set(mapping.values()))


def get_active_posts(access_token, ig_user_id):
    """
    Ambil post yang published dalam ACTIVE_WINDOW_DAYS terakhir.

    Kalau halaman PERTAMA gagal di-fetch (mis. Graph API balikin status
    400/401 karena token invalid/expired atau ig_user_id salah), ini
    dianggap KEGAGALAN FETCH, bukan "memang 0 post aktif" -- makanya
    di-raise. Halaman kedua dst yang kosong/gagal tetap dianggap akhir
    pagination yang wajar.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=ACTIVE_WINDOW_DAYS)
    active = []
    after = None
    first_page = True

    while True:
        resp = get_media_list(ig_user_id, access_token, after=after)
        if not resp or "data" not in resp:
            if first_page:
                raise RuntimeError(
                    f"gagal fetch media list untuk ig_user_id={ig_user_id} "
                    f"(cek log [IG] get_media_list di atas untuk status code-nya)"
                )
            break
        first_page = False

        stop = False
        for post in resp["data"]:
            ts = datetime.fromisoformat(post["timestamp"].replace("Z", "+00:00"))
            if ts < cutoff:
                stop = True
                break
            active.append(post["id"])

        if stop:
            break

        after = resp.get("paging", {}).get("cursors", {}).get("after")
        if not after:
            break

    return active


def build_webhook_payload(comment, media_id, ig_account_id):
    """
    Bentuk payload sesuai format webhook asli, supaya lewat process_event()
    yang sama dengan jalur normal.

    FIX: sebelumnya field username diambil dari comment.get("username", "")
    -- TOP-LEVEL, padahal struktur asli Instagram Graph API menyimpan
    username di dalam objek "from" (comment["from"]["username"]), BUKAN di
    level atas comment (persis bug yang sama ditemukan di
    comment_service.py's bot_already_replied() -- field "username" tidak
    ada di level atas objek comment/reply, selalu bersarang di "from").
    Akibatnya payload hasil rakitan reconciliation ini selalu punya
    from.username="" (beda dari webhook ASLI real-time dari Meta, yang
    strukturnya sudah otomatis benar), lalu di handle_comment() terbaca
    sebagai username="" -> reply jadi "@ Dear Mom..." tanpa tag username
    pengomentar. Sekarang ambil dari comment.get("from", {}) apa adanya
    (fallback ke comment.get("username","") kalau suatu saat get_comments()
    di services/ig_api.py berubah return top-level, supaya tidak regresi
    diam-diam kalau struktur upstream berubah).
    """

    resolved_username = (comment.get("from") or {}).get("username") or comment.get("username", "")
    from_obj = {"username": resolved_username}
    value = {
        "id": comment["id"],
        "text": comment.get("text", ""),
        "from": from_obj,
        "media": {"id": media_id},
    }
    if comment.get("parent_id"):
        value["parent_id"] = comment["parent_id"]
    # Timestamp ASLI comment (kapan user beneran komen di IG) -- field ini
    # SENGAJA cuma ada di payload buatan reconciliation ini, webhook asli
    # dari Meta tidak punya field ini di posisi ini. Dipakai processor.py
    # supaya QuestionDate di DB reflect waktu comment lahir, bukan waktu
    # reconciliation baru sempat memprosesnya (bisa telat berjam-jam).
    if comment.get("timestamp"):
        value["original_comment_timestamp"] = comment["timestamp"]
    return {
        "entry": [{
            "id": ig_account_id,
            "changes": [{
                "field": "comments",
                "value": value
            }]
        }]
    }


def get_recent_comments(media_id, access_token, bot_username=None, bot_ig_id=None):
    """
    Ambil comment TOP-LEVEL dari post ini yang masih dalam ACTIVE_WINDOW_DAYS,
    DITAMBAH reply-reply di dalamnya yang JELAS ditag ke bot (bukan reply
    antar-user biasa) -- supaya konsisten dengan REPLY-THREAD GUARD di
    handle_comment() (bot sengaja tidak nimbrung reply-thread kecuali
    di-tag), sekaligus tetap dapat retry lewat reconciliation kalau
    webhook real-time utk reply yang di-tag itu sempat gagal terkirim.

    Reply diambil dari field expansion "replies{...}" yang sudah diminta
    di get_comments() (services/ig_api.py) -- SATU response yang sama
    dengan comment top-level, TIDAK ADA API call tambahan per comment.

    Filter reply yang di-include ke antrian proses:
    - dalam ACTIVE_WINDOW_DAYS yang sama (pakai timestamp reply sendiri)
    - BUKAN reply dari bot sendiri (from.id != bot_ig_id) -- kalau tidak
      difilter, reply bot sendiri akan diproses ulang sebagai "comment baru"
    - JELAS nge-tag bot_username (extract_mentioned_usernames(), fungsi
      SAMA PERSIS yang dipakai REPLY-THREAD GUARD live di handle_comment()
      -- supaya definisi "layak dibalas" konsisten di kedua jalur)

    Sama seperti get_active_posts(): kegagalan fetch di halaman pertama
    di-raise, bukan ditelan jadi "0 comment".
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=ACTIVE_WINDOW_DAYS)
    comments = []
    after = None
    first_page = True

    while True:
        resp = get_comments(media_id, access_token, after=after)
        if not resp or "data" not in resp:
            if first_page:
                raise RuntimeError(f"gagal fetch comments untuk media_id={media_id}")
            break
        first_page = False

        stop = False
        for c in resp["data"]:
            ts = datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00"))
            if ts < cutoff:
                stop = True
                break
            comments.append(c)

            for reply in (c.get("replies") or {}).get("data", []):
                reply_ts = datetime.fromisoformat(reply["timestamp"].replace("Z", "+00:00"))
                if reply_ts < cutoff:
                    continue

                reply_from_id = (reply.get("from") or {}).get("id", "")
                if bot_ig_id and reply_from_id == bot_ig_id:
                    continue  # reply bot sendiri, bukan yang perlu diproses

                if bot_username:
                    mentioned = extract_mentioned_usernames(reply.get("text", ""), exclude_username=None)
                    if bot_username.lower() not in [m.lower() for m in mentioned]:
                        continue  # bukan reply yang ditujukan ke bot -- skip, biarkan user saling balas

                reply_normalized = dict(reply)
                reply_normalized["parent_id"] = c["id"]
                comments.append(reply_normalized)

        if stop:
            break

        after = resp.get("paging", {}).get("cursors", {}).get("after")
        if not after:
            break

    return comments


def _is_bot_author(comment, bot_username, bot_ids):
    """
    True kalau comment/reply ini ditulis oleh akun bot sendiri.
    Dicocokkan lewat from.id (salah satu dari bot_ids -- kumpulan ID milik
    akun bot: get_my_ig_id() dan ig_user_id dari config) ATAU username
    (case-insensitive), dua-duanya dari objek "from" (bukan field top-level).
    """
    frm = comment.get("from") or {}
    author_id = str(frm.get("id") or "")
    author_username = (frm.get("username") or comment.get("username") or "").lower()
    if author_id and author_id in bot_ids:
        return True
    if bot_username and author_username and author_username == bot_username.lower():
        return True
    return False


def _bot_reply_in_payload(comment, bot_username, bot_ids):
    """
    True kalau di daftar replies yang SUDAH ikut ke-fetch bersama comment ini
    (field replies{...} di get_comments()) ada balasan dari akun bot.

    Gratis: tidak ada API call tambahan, jadi tidak ikut kena rate limit IG
    (beda dengan bot_already_replied() yang 1 API call per comment).
    Hanya dipakai untuk comment top-level -- reply yang di-tag ke bot
    (punya parent_id) tetap bergantung ke cek DB + bot_already_replied().

    FIX (sinyal sama dengan Gerbang 4/bot_already_replied()): reply dengan
    field "from" kosong total (id & username) itu ambigu -- sesuai catatan
    Meta, ini justru ciri khas reply BUATAN BOT SENDIRI yang disembunyikan
    identitasnya, bukan reply user biasa. Sebelumnya kondisi ini diam-diam
    dianggap "bukan bot" (fail-open) karena _is_bot_author() cuma cocokkan
    id/username yang memang kosong -> ambigu ini lolos tanpa terdeteksi.
    Gerbang 2 & 4 secara struktur beda kode tapi pakai SATU sinyal yang
    sama, jadi kalau cuma Gerbang 4 yang dibenerin, Gerbang 2 tetap buta di
    kasus persis yang sama. Sekarang: kalau tidak ada match langsung TAPI
    ada reply ambigu, RAISE supaya caller fail-closed (skip siklus ini),
    JANGAN diam-diam lanjut ke Penjaga 3/4 seolah belum ada reply bot.

    Raises:
        RuntimeError kalau ada reply di payload dengan field 'from' kosong
        total (id & username) dan tidak ada match langsung -- caller WAJIB
        fail-closed (skip, jangan dispatch), sama seperti bot_already_replied().
    """
    replies = (comment.get("replies") or {}).get("data", [])
    ambiguous = False
    for reply in replies:
        if _is_bot_author(reply, bot_username, bot_ids):
            return True
        frm = reply.get("from") or {}
        if not frm.get("id") and not frm.get("username") and not reply.get("username"):
            ambiguous = True

    if ambiguous:
        raise RuntimeError(
            f"comment_id={comment.get('id')}: ada reply di payload dengan field 'from' "
            f"kosong total (id & username) -- tidak bisa dipastikan itu balasan bot "
            f"sendiri atau bukan, fail-closed (jangan anggap 'belum ada reply bot')."
        )

    return False


def _prepare_media(media_id, access_token, ig_account_id, bot_username, bot_ig_id, bot_ids):
    """
    Ambil comment untuk SATU post dan pisahkan mana yang sudah pasti gak
    perlu diproses (Penjaga 0 & 1) dari yang masih perlu di-dispatch.
    TIDAK melakukan dispatch apapun -- itu ditangani terpisah oleh
    _process_one(), supaya comment dari BANYAK post bisa digabung jadi
    satu antrean dan diproses lewat satu pool bersama per-brand (lihat
    run()), bukan pool kecil yang di-reset tiap pindah post.
    """
    comments = get_recent_comments(media_id, access_token, bot_username=bot_username, bot_ig_id=bot_ig_id)
    total_found = len(comments)

    skipped_own_ids = []
    already_processed_ids = []
    unprocessed = []

    non_bot_comments = []
    for c in comments:
        if _is_bot_author(c, bot_username, bot_ids):
            skipped_own_ids.append(c["id"])
        else:
            non_bot_comments.append(c)

    processed_ids = get_processed_comment_ids(
        [c["id"] for c in non_bot_comments], on_error=True  # fail-closed, sama seperti is_comment_processed()
    )

    for c in non_bot_comments:
        if str(c["id"]) in processed_ids:
            already_processed_ids.append(c["id"])
        else:
            unprocessed.append(c)

    logger.info(
        f"[check_comment_service] media_id={media_id} | "
        f"ditemukan={total_found} | komentar_bot_sendiri={len(skipped_own_ids)} | "
        f"sudah_diproses={len(already_processed_ids)} | belum_diproses={len(unprocessed)}"
    )

    return {
        "media_id": media_id,
        "total_found": total_found,
        "skipped_own_ids": skipped_own_ids,
        "already_processed_ids": already_processed_ids,
        "unprocessed": unprocessed,
    }


def _process_one(c, media_id, ig_account_id, access_token, bot_username, bot_ig_id, bot_ids, brand_id):
    """
    Jalankan Penjaga 2-4 + dispatch ke process_event() untuk SATU comment.
    Dipanggil dari worker thread lewat pool bersama per-brand (lihat
    run()) -- JANGAN append ke list shared di sini, cukup return
    outcome-nya, biar semua mutasi list dilakukan di main thread
    (thread-safe by construction, bukan butuh lock tambahan).

    Urutan penjaga sebelum sebuah comment dilempar ke process_event():
      0. comment ditulis akun bot sendiri -> skip (di _prepare_media(), sebelum sini)
      1. is_comment_processed() (snapshot DB di awal, di _prepare_media())
      2. ada balasan bot di replies yang sudah ke-fetch 
      3. is_comment_processed() DIULANG tepat sebelum dispatch -- karena
         beberapa comment lain bisa jadi lagi diproses BERSAMAAN di worker
         lain (bukan lagi murni sekuensial), snapshot di awal bisa basi,
         dan webhook real-time bisa saja sudah membalas comment itu duluan
      4. bot_already_replied() cek live ke IG (fail-closed kalau melempar exception)
    """
    cid = c["id"]
    comment_username = (c.get("from") or {}).get("username") or c.get("username") or "unknown"
    monitoring_extra = {
        "tracking_id": f"CMT-{cid}",
        "username": comment_username,
        "brand_id": brand_id,
        "channel": "check_comment_service",
        "stage": "bot_reply_in_payload",
        "status": "SKIPPED_AMBIGUOUS_REPLY",
    }

    # Penjaga 0: run lock hilang di tengah siklus -> jangan dispatch (belum ter-mark, dicoba ulang siklus berikutnya)
    if _RUN_LOCK_LOST.is_set():
        return ("failed", cid, "run_lock_lost_aborted")

    # Comment sudah diketahui hilang/di-hide (dari Penjaga 4 siklus sebelumnya) -> skip tanpa cek ulang
    if _comment_gone_in_cooldown(cid):
        return ("skipped_gone", cid, None)

    # Penjaga 2: balasan bot sudah kelihatan di data yang barusan di-fetch
    if not c.get("parent_id"):
        if _ambiguous_reply_in_cooldown(cid):
            logger.info(
                f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
                "reason=bot_reply_in_payload_ambiguous_cached -- skip sampai cooldown habis "
                "(fail-closed)",
                extra=monitoring_extra,
            )
            return ("skipped_error", cid, "ambiguous_reply_cooldown")
        try:
            found_in_payload = _bot_reply_in_payload(c, bot_username, bot_ids)
        except Exception as e:
            _remember_ambiguous_reply(cid)
            logger.info(
                f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
                f"reason=bot_reply_in_payload_error ({e}) -- skip siklus ini (fail-closed)",
                extra={**monitoring_extra, "error": "BOT_REPLY_IN_PAYLOAD_AMBIGUOUS"},
            )
            return ("skipped_error", cid, str(e))

        if found_in_payload:
            logger.info(
                f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
                f"reason=bot_reply_in_payload (sudah ada balasan bot di IG, DB belum tercatat)"
            )
            return ("already_replied", cid, None)

    # Penjaga 3: DB dicek ulang tepat sebelum dispatch (snapshot awal bisa basi)
    # username/question_text/question_date diteruskan supaya
    # is_comment_processed() bisa fallback ke content-match (CustomerName +
    # CustomerQuestion + QuestionDate) kalau tracking_id gak ketemu -- ini
    # yang bikin row LAMA (tracking_id NULL/kosong, dari sebelum kolom ini
    # mulai diisi) tetap kedeteksi "sudah diproses"
    _c_username = (c.get("from") or {}).get("username")
    _c_timestamp = c.get("timestamp")
    _c_question_date = None
    if _c_timestamp:
        try:
            _c_question_date = datetime.fromisoformat(_c_timestamp.replace("Z", "+00:00"))
        except Exception:
            _c_question_date = None

    if is_comment_processed(
        cid,
        on_error=True,  # fail-closed
        username=_c_username,
        question_text=c.get("text"),
        question_date=_c_question_date,
    ):
        logger.info(
            f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
            f"reason=processed_since_snapshot (baru tercatat di DB selama siklus ini jalan)"
        )
        return ("processed_late", cid, None)

    # Penjaga 4
    if bot_username:
        try:
            replied_live = bot_already_replied(cid, access_token, bot_username, bot_ig_id=bot_ig_id)
        except CommentGoneError as e:
            _remember_comment_gone(cid)
            logger.info(
                f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
                f"reason=comment_gone ({e}) -- dihapus/di-hide di IG, skip tanpa alert"
            )
            return ("skipped_gone", cid, None)
        except Exception as e:
            logger.warning(
                f"[check_comment_service][SKIP] media_id={media_id} | comment_id={cid} | "
                f"reason=bot_already_replied_error ({e}) -- skip siklus ini (fail-closed)"
            )
            return ("skipped_error", cid, str(e))

        if replied_live:
            logger.info(
                f"[check_comment_service] media_id={media_id} | comment_id={cid} | "
                f"sudah ada reply bot di IG (bot_already_replied) tapi belum ke-mark "
                f"di DB -- skip TANPA lempar ke pipeline."
            )
            return ("already_replied", cid, None)

    replies_dbg = [
        (r.get("id"), (r.get("from") or {}).get("id"), (r.get("from") or {}).get("username"), r.get("timestamp"))
        for r in (c.get("replies") or {}).get("data", [])[:10]
    ]
    logger.info(
        f"[check_comment_service][DISPATCH_TRACE] media_id={media_id} | comment_id={cid} | "
        f"parent_id={c.get('parent_id')} | bot_username={bot_username} | bot_ids={sorted(bot_ids)} | "
        f"replies_di_payload={replies_dbg}"
    )

    try:
        process_event(build_webhook_payload(c, media_id, ig_account_id))
        return ("dispatched", cid, None)
    except Exception as e:
        logger.error(f"[check_comment_service] gagal proses media_id={media_id} comment_id={cid}: {e}")
        return ("failed", cid, str(e))


def _finalize_media_result(prep, outcomes):
    """
    Rekap hasil _process_one() untuk SATU post (outcomes: list of
    (outcome_str, comment_id, error_or_None)) jadi angka + log yang sama
    persis formatnya seperti reconcile_media() versi sekuensial dulu,
    supaya monitoring/dashboard yang udah ada gak perlu berubah.
    """
    media_id = prep["media_id"]
    total_found = prep["total_found"]
    skipped_own_ids = prep["skipped_own_ids"]
    already_processed = len(prep["already_processed_ids"])

    dikirim_ke_pipeline = 0
    already_replied_on_ig = []
    processed_late_ids = []
    skipped_error_ids = []
    skipped_gone_ids = []
    failed = []  # list of (comment_id, error_message) -- process_event() melempar exception

    for outcome, cid, err in outcomes:
        if outcome == "already_replied":
            already_replied_on_ig.append(cid)
        elif outcome == "processed_late":
            processed_late_ids.append(cid)
        elif outcome == "skipped_error":
            skipped_error_ids.append(cid)
        elif outcome == "skipped_gone":
            skipped_gone_ids.append(cid)
        elif outcome == "dispatched":
            dikirim_ke_pipeline += 1
        elif outcome == "failed":
            failed.append((cid, err))

    new_count = dikirim_ke_pipeline
    already_replied_count = len(already_replied_on_ig)
    failed_count = len(failed)
    unresolved = (
        total_found - len(skipped_own_ids) - already_processed - len(processed_late_ids)
        - len(skipped_error_ids) - len(skipped_gone_ids) - new_count - already_replied_count
    )  # harusnya == failed_count

    logger.info(
        f"[check_comment_service] media_id={media_id} | "
        f"berhasil_diproses={new_count} | sudah_ada_reply_di_ig_tapi_db_belum_update={already_replied_count} | "
        f"sudah_diproses_selama_siklus={len(processed_late_ids)} | skip_cek_ig_error={len(skipped_error_ids)} | skip_comment_hilang={len(skipped_gone_ids)} | gagal_diproses={failed_count}"
    )

    eligible = total_found - len(skipped_own_ids)
    if eligible > 0 and new_count == eligible:
        logger.warning(
            f"[check_comment_service][ANOMALY_CHECK] media_id={media_id} | "
            f"SEMUA {eligible} comment (di luar komentar bot sendiri) berstatus 'baru' dan dilempar ke pipeline. "
            f"Wajar kalau memang semuanya comment baru. Kalau angkanya berulang sama persis di siklus-siklus "
            f"berikutnya, cek apakah insert ke DB benar-benar tersimpan dan is_comment_processed() membaca "
            f"tabel/format tracking_id yang sama dengan yang di-insert."
        )

    if already_replied_count > 0:
        logger.info(
            f"[check_comment_service][SKIPPED_ALREADY_REPLIED] media_id={media_id} | "
            f"{already_replied_count} comment di-skip sebelum masuk pipeline karena "
            f"sudah ada reply bot di IG: {already_replied_on_ig}"
        )

    if unresolved != failed_count:
        # Harusnya selalu sama; kalau beda berarti ada logika/exception yang tidak
        # tertangkap sebagaimana mestinya -- worth dicek juga.
        logger.warning(
            f"[check_comment_service][COUNT_MISMATCH] media_id={media_id} | "
            f"unresolved={unresolved}, tapi failed_count tercatat {failed_count}. Cek ulang logikanya."
        )

    return {
        "media_id": media_id,
        "total_found": total_found,
        "skipped_own": len(skipped_own_ids),
        "already_processed": already_processed + len(processed_late_ids),
        "already_replied_on_ig": already_replied_count,  # sudah ada reply di IG, DB-nya aja belum update
        "new_count": new_count,  # diproses tanpa exception, BUKAN konfirmasi reply sukses
        "failed_count": failed_count,
        "failed": failed,
    }

def run():
    lock_conn = try_acquire_run_lock()
    if not lock_conn:
        logger.info("[check_comment_service] Instance lain sedang jalan, skip siklus ini.")
        return

    _RUN_LOCK_LOST.clear()
    _hb_stop = threading.Event()
    _hb_thread = threading.Thread(target=_run_lock_heartbeat, args=(lock_conn, _hb_stop), daemon=True)
    _hb_thread.start()

    total_found_all = 0
    total_already_processed_all = 0
    total_already_replied_on_ig_all = 0
    total_new_all = 0
    total_failed_all = 0
    brands_checked = 0
    brands_failed = 0
    brands_zero_active_post = 0
    brands_check_comment_disabled = 0

    try:
        for brand_id in get_brand_ids():
            if _RUN_LOCK_LOST.is_set():
                logger.error("[check_comment_service] run lock hilang -- hentikan siklus ini, brand sisa dilewati.")
                break
            # Per-brand try/except: 1 brand config/API bermasalah TIDAK BOLEH
            # bikin brand lain di siklus yang sama ikut gak keproses.
            try:
                brand_config = load_brand_config(brand_id)
                if not brand_config:
                    continue

                if (brand_config.get("check_comment") or {}).get("enabled", True) is False:
                    logger.info(
                        f"[check_comment_service] brand={brand_id}: check_comment.enabled=false "
                        f"di config -- skip brand ini (fitur belum di-rollout ke brand ini)."
                    )
                    brands_check_comment_disabled += 1
                    continue

                instagram_cfg = brand_config.get("instagram")
                if not instagram_cfg:
                    _log_account_not_ready(f"[check_comment_service] brand={brand_id}: config 'instagram' kosong/null, skip brand ini")
                    brands_failed += 1
                    continue

                access_token = instagram_cfg["long_access_token"]
                ig_user_id = instagram_cfg["ig_user_id"]

                bot_username = get_my_ig_username(access_token, brand_id)
                if not bot_username:
                    _log_account_not_ready(
                        f"[check_comment_service] brand={brand_id}: gagal ambil bot_username "
                        f"(get_my_ig_username kosong) -- SKIP brand ini siklus ini (fail-closed), "
                        f"tidak dispatch apapun ke pipeline supaya tidak double-reply ke comment "
                        f"yang mungkin sudah ada balasan di IG tapi belum ke-mark di DB."
                    )
                    brands_failed += 1
                    continue

                raw_bot_ig_id = get_my_ig_id(brand_id)
                bot_ig_id = raw_bot_ig_id or str(ig_user_id)
                if not raw_bot_ig_id:
                    logger.warning(
                        f"[check_comment_service] brand={brand_id}: get_my_ig_id() kosong "
                        f"(cache belum keisi di proses ini) -- pakai ig_user_id dari config "
                        f"({ig_user_id}) sebagai bot_ig_id fallback (bukan hasil fetch API "
                        f"baru), supaya deteksi 'sudah dibalas bot' tetap pakai pencocokan ID "
                        f"yang reliable, bukan jatuh ke fallback username yang rapuh."
                    )

                active_posts = get_active_posts(access_token, ig_user_id)
                logger.info(f"[check_comment_service] brand={brand_id}: {len(active_posts)} post aktif")

                if len(active_posts) == 0:
                    brands_zero_active_post += 1

                brands_checked += 1

                bot_ids = {str(x) for x in (bot_ig_id, ig_user_id) if x}


                preps = []
                if active_posts:
                    fetch_workers = min(RECONCILE_FETCH_MAX_WORKERS_PER_BRAND, len(active_posts))
                    with ThreadPoolExecutor(max_workers=fetch_workers) as fetch_pool:
                        fetch_futures = {
                            fetch_pool.submit(
                                _prepare_media, media_id, access_token, ig_user_id,
                                bot_username, bot_ig_id, bot_ids,
                            ): media_id
                            for media_id in active_posts
                        }
                        for future in as_completed(fetch_futures):
                            media_id_f = fetch_futures[future]
                            try:
                                preps.append(future.result())
                            except Exception as e:
                                logger.warning(
                                    f"[check_comment_service] brand={brand_id}: gagal fetch comments "
                                    f"media_id={media_id_f}: {e}"
                                )

                tasks = [(prep, c) for prep in preps for c in prep["unprocessed"]]
                outcomes_by_media = {prep["media_id"]: [] for prep in preps}

                if tasks:
                    with ThreadPoolExecutor(max_workers=min(RECONCILE_MAX_WORKERS_PER_BRAND, len(tasks))) as pool:
                        futures = {
                            pool.submit(
                                _process_one, c, prep["media_id"], ig_user_id,
                                access_token, bot_username, bot_ig_id, bot_ids, brand_id,
                            ): (prep["media_id"], c["id"])
                            for prep, c in tasks
                        }
                        for future in as_completed(futures):
                            media_id_f, cid = futures[future]
                            try:
                                outcome, _cid, err = future.result()
                            except Exception as e:
                                logger.error(
                                    f"[check_comment_service] worker exception tak terduga "
                                    f"media_id={media_id_f} comment_id={cid}: {e}"
                                )
                                outcome, err = "failed", str(e)
                            outcomes_by_media[media_id_f].append((outcome, cid, err))

                for prep in preps:
                    try:
                        result = _finalize_media_result(prep, outcomes_by_media[prep["media_id"]])
                        total_found_all += result["total_found"]
                        total_already_processed_all += result["already_processed"]
                        total_already_replied_on_ig_all += result["already_replied_on_ig"]
                        total_new_all += result["new_count"]
                        total_failed_all += result["failed_count"]
                    except Exception as e:
                        logger.warning(
                            f"[check_comment_service] brand={brand_id}: gagal finalize "
                            f"media_id={prep['media_id']}: {e}"
                        )

            except Exception as e:
                logger.error(f"[check_comment_service] brand={brand_id}: gagal diproses, lanjut ke brand berikutnya: {e}")
                brands_failed += 1

        logger.info(
            f"[check_comment_service] SIKLUS SELESAI | "
            f"brand_dicek={brands_checked} | brand_gagal={brands_failed} | brand_0_post_aktif={brands_zero_active_post} | "
            f"brand_check_comment_disabled={brands_check_comment_disabled} | "
            f"total_comment_ditemukan={total_found_all} | total_sudah_diproses_sebelumnya={total_already_processed_all} | "
            f"total_sudah_ada_reply_di_ig_tapi_db_belum_update={total_already_replied_on_ig_all} | "
            f"total_baru_diproses_tanpa_exception={total_new_all} (cek COMMENT_FINAL_OUTCOME untuk konfirmasi reply beneran sukses) | "
            f"total_gagal_diproses={total_failed_all}"
        )
    finally:
        _hb_stop.set()
        _hb_thread.join(timeout=5)
        release_run_lock(lock_conn)


if __name__ == "__main__":
    run()