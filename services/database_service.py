import os
import time
import hashlib
import json
import threading
import random
import logging
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import SSLError as RequestsSSLError
from requests.exceptions import Timeout as RequestsTimeout

try:
    from google.cloud import bigquery
    from google.oauth2 import service_account
except ImportError:
    bigquery = None
    service_account = None


WIB = timezone(timedelta(hours=7))
logger = logging.getLogger(__name__)

# ======================================================
# LOAD ENV
# ======================================================
load_dotenv()

# ======================================================
# CONNECTION CONFIG
# ======================================================
# SQL Server reporting (DB_HOST/DB_NAME/DB_USER/DB_PASSWORD) SUDAH DIHAPUS: penulisan dan
# pengecekan "sudah diproses" sekarang hanya lewat BigQuery. Env DB_* tidak dibaca lagi.

# PostgreSQL: dipakai untuk (1) sequence nomor `id` BigQuery dan (2) advisory lock
# (pengganti sp_getapplock). Tidak ada data yang disimpan di Postgres.
PG_HOST = os.environ.get("PG_HOST")
PG_PORT = os.environ.get("PG_PORT", "5432")
PG_DB = os.environ.get("PG_DB") or os.environ.get("PG_NAME") or os.environ.get("PG_DATABASE")
PG_USER = os.environ.get("PG_USER")
PG_PASSWORD = os.environ.get("PG_PASSWORD")
PG_SSLMODE = os.environ.get("PG_SSLMODE")
_PG_CONNECT_TIMEOUT_SEC = int(os.getenv("PG_CONNECT_TIMEOUT_SEC", "5"))

GOOGLE_CLOUD_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "your-gcp-project")
PRODUCT_CATALOG_BQ_CREDENTIALS_PATH = os.environ.get(
    "PRODUCT_CATALOG_BQ_CREDENTIALS_PATH", "path/to/service-account.json"
)
BQ_QUESTION_TABLE = os.environ.get(
    "BQ_QUESTION_TABLE",
    f"{GOOGLE_CLOUD_PROJECT}.your_dataset.question_log",
)
BQ_TOKEN_TABLE = os.environ.get(
    "BQ_TOKEN_TABLE",
    f"{GOOGLE_CLOUD_PROJECT}.your_dataset.token_log",
)
_BQ_CLIENT = None
_BQ_CLIENT_LOCK = threading.Lock()
_BQ_INSERT_MAX_RETRIES = int(os.getenv("BQ_INSERT_MAX_RETRIES", "4"))
_BQ_INSERT_RETRY_DELAY_SEC = float(os.getenv("BQ_INSERT_RETRY_DELAY_SEC", "1.5"))
_BQ_QUERY_MAX_RETRIES = int(os.getenv("BQ_QUERY_MAX_RETRIES", "2"))
_BQ_QUERY_TIMEOUT_SEC = float(os.getenv("BQ_QUERY_TIMEOUT_SEC", "30"))
_ADMIN_REPLAY_COMMENT_ID: ContextVar[str | None] = ContextVar("admin_replay_comment_id", default=None)


def set_admin_replay_comment_id(comment_id):
    return _ADMIN_REPLAY_COMMENT_ID.set(str(comment_id) if comment_id else None)  # type: ignore[arg-type]


def reset_admin_replay_comment_id(token):
    _ADMIN_REPLAY_COMMENT_ID.reset(token)


def _is_current_admin_replay(tracking_id):
    replay_id = _ADMIN_REPLAY_COMMENT_ID.get()
    if replay_id is None or tracking_id is None:
        return False
    normalized = str(tracking_id).removeprefix("FLOW-")
    return normalized == replay_id


# ======================================================
# BIGQUERY HELPERS
# ======================================================

def _resolve_bq_credentials_path():
    raw_path = PRODUCT_CATALOG_BQ_CREDENTIALS_PATH
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    if path.is_absolute():
        return str(path)
    candidate = Path.cwd() / path
    if candidate.exists():
        return str(candidate)
    return str(Path(__file__).resolve().parent / path)


def get_bigquery_client():
    """Lazy, thread-safe client using the configured service-account JSON."""
    global _BQ_CLIENT
    if _BQ_CLIENT is not None:
        return _BQ_CLIENT
    if bigquery is None or service_account is None:
        logger.error("[BIGQUERY] dependency google-cloud-bigquery/google-auth belum terpasang")
        return None
    with _BQ_CLIENT_LOCK:
        if _BQ_CLIENT is not None:
            return _BQ_CLIENT
        try:
            credentials = service_account.Credentials.from_service_account_file(
                _resolve_bq_credentials_path(),
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            _BQ_CLIENT = bigquery.Client(project=GOOGLE_CLOUD_PROJECT, credentials=credentials)
            return _BQ_CLIENT
        except Exception as exc:
            log_db_status("BIGQUERY", "FAILED", "get_bigquery_client",
                          error="BQ_CLIENT_INIT_FAILED", detail=str(exc))
            return None


def _reset_bigquery_client(client):
    """Buang client transport yang putus agar percobaan berikutnya memakai koneksi baru."""
    global _BQ_CLIENT
    with _BQ_CLIENT_LOCK:
        if _BQ_CLIENT is client:
            _BQ_CLIENT = None


def _is_retryable_bigquery_transport_error(exc):
    """True untuk gangguan jaringan/TLS sementara, bukan error skema baris."""
    if isinstance(exc, (RequestsConnectionError, RequestsSSLError, RequestsTimeout)):
        return True
    message = str(exc).upper()
    return any(marker in message for marker in (
        "UNEXPECTED_EOF_WHILE_READING",
        "EOF OCCURRED IN VIOLATION OF PROTOCOL",
        "CONNECTION RESET",
        "CONNECTION ABORTED",
        "SSL",
    ))


def _stable_bq_row_id(table_id, row, preferred_id=None):
    if preferred_id:
        return str(preferred_id)[:128]
    payload = json.dumps(row, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(f"{table_id}|{payload}".encode("utf-8")).hexdigest()[:128]


# ======================================================
# POSTGRES (sequence id + advisory lock)
# ======================================================
_PG_LIB = None


def _pg_module():
    """psycopg2 (utama) atau psycopg v3; di-import lazy supaya modul ini tetap bisa di-import tanpa driver."""
    global _PG_LIB
    if _PG_LIB is None:
        try:
            import psycopg2 as lib  # type: ignore
        except ImportError:
            try:
                import psycopg as lib  # type: ignore
            except ImportError:
                lib = False
        _PG_LIB = lib
    return _PG_LIB or None


def _pg_connect():
    lib = _pg_module()
    if lib is None:
        raise RuntimeError("driver Postgres (psycopg2/psycopg) belum terpasang")
    if not (PG_HOST and PG_DB and PG_USER):
        raise RuntimeError("PG_HOST / PG_DB / PG_USER belum di-set")
    if PG_SSLMODE:
        conn = lib.connect(
            host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER, password=PG_PASSWORD,
            connect_timeout=_PG_CONNECT_TIMEOUT_SEC,
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
            sslmode=PG_SSLMODE,
        )
    else:
        conn = lib.connect(
            host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER, password=PG_PASSWORD,
            connect_timeout=_PG_CONNECT_TIMEOUT_SEC,
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
        )
    conn.autocommit = True
    return conn


def _pg_close(conn):
    try:
        if conn is not None:
            conn.close()
    except Exception:
        pass


# ======================================================
# ID BIGQUERY (dari sequence Postgres)
# Kolom `id` di tabel BigQuery diisi dari nextval() sequence Postgres: kecil, naik, atomik
# untuk banyak worker/instance. Lubang di urutan wajar (insert gagal setelah ambil nomor).
# Tipe kolom (INTEGER/STRING) dan ada-tidaknya kolom dibaca dari skema BigQuery.
# BQ_ID_SOURCE=none -> `id` tidak diisi (hanya kalau kolom NULLABLE).
# ======================================================
BQ_ID_SOURCE = os.getenv("BQ_ID_SOURCE", "sequence").strip().lower()
PG_SEQ_QUESTION = os.getenv("PG_SEQ_QUESTION", "your_schema.question_sequence")
PG_SEQ_TOKEN = os.getenv("PG_SEQ_TOKEN", "your_schema.token_sequence")
_BQ_ID_FIELD_CACHE = {}
_BQ_ID_FIELD_LOCK = threading.Lock()


def _bq_id_field(table_id):
    """(ada, tipe, wajib) untuk kolom `id` di tabel BigQuery; di-cache per tabel."""
    with _BQ_ID_FIELD_LOCK:
        if table_id in _BQ_ID_FIELD_CACHE:
            return _BQ_ID_FIELD_CACHE[table_id]
    info = (True, "INTEGER", True)  # asumsi aman kalau skema gagal dibaca
    client = get_bigquery_client()
    if client is not None:
        try:
            for f in client.get_table(table_id).schema:
                if f.name.lower() == "id":
                    info = (True, str(f.field_type).upper(), str(f.mode).upper() == "REQUIRED")
                    break
            else:
                info = (False, None, False)
        except Exception as exc:
            logger.warning(f"[BIGQUERY] gagal baca skema {table_id}, kolom id dianggap INTEGER wajib | {exc}")
            return info  # jangan di-cache, coba lagi lain kali
    with _BQ_ID_FIELD_LOCK:
        _BQ_ID_FIELD_CACHE[table_id] = info
    return info


def _next_sequence_id(seq_name, tracking_id=None):
    """nextval() dari sequence Postgres. None kalau gagal (setelah 2 percobaan)."""
    last_exc = None
    for attempt in (1, 2):
        conn = None
        try:
            conn = _pg_connect()
            cur = conn.cursor()
            cur.execute("SELECT nextval(%s::regclass)", (seq_name,))
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("Postgres sequence tidak mengembalikan nilai")
            return int(row[0])
        except Exception as exc:
            last_exc = exc
            if attempt == 1:
                time.sleep(0.3)
        finally:
            _pg_close(conn)
    log_db_status("POSTGRES_SEQ", "FAILED", "_next_sequence_id", error="PG_NEXTVAL_FAILED",
                  detail=f"seq={seq_name} | {last_exc}", tracking_id=tracking_id)
    return None


def _hash_id63(seed):
    return int.from_bytes(hashlib.sha256(str(seed).encode("utf-8")).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF


def _bq_row_with_sequence_id(table_id, bq_row, seq_name, db_label, tracking_id):
    """Tambahkan `id` dari sequence ke baris BigQuery. Selalu mengembalikan baris (tidak pernah menahan insert).

    Kalau Postgres gagal: kolom NULLABLE -> id dikosongkan; kolom REQUIRED -> id dari hash 63-bit
    (supaya baris tetap tercatat; id besar dan tidak bertabrakan dengan nomor sequence).
    """
    if BQ_ID_SOURCE == "none":
        return bq_row
    exists, ftype, required = _bq_id_field(table_id)
    if not exists:
        return bq_row
    new_id = _next_sequence_id(seq_name, tracking_id)
    if new_id is None:
        if not required:
            logger.warning(f"[{db_label}] sequence tidak tersedia -> id dikosongkan | tracking_id={tracking_id}")
            return bq_row
        new_id = _hash_id63(tracking_id if tracking_id else json.dumps(bq_row, sort_keys=True, default=str))
        logger.warning(f"[{db_label}] sequence tidak tersedia, kolom id REQUIRED -> id dari hash | tracking_id={tracking_id}")
    row = dict(bq_row)
    row["id"] = str(new_id) if ftype == "STRING" else int(new_id)
    return row


def execute_bigquery_insert(table_id, row, db_label="BIGQUERY",
                            tracking_id=None, username=None, row_id=None):
    """Streaming insert tahan gangguan TLS sementara dan aman untuk diulang.

    ``insertId`` tetap sama di semua percobaan, sehingga retry setelah koneksi
    putus tidak menggandakan row bila request pertama sebenarnya sudah diterima
    BigQuery.
    """
    json_row = {
        key: (value.isoformat() if isinstance(value, datetime) else value)
        for key, value in row.items()
    }
    insert_id = _stable_bq_row_id(table_id, json_row, row_id)
    total_attempts = _BQ_INSERT_MAX_RETRIES + 1
    for attempt in range(1, total_attempts + 1):
        client = get_bigquery_client()
        if client is None:
            return False
        try:
            errors = client.insert_rows_json(
                table_id, [json_row], row_ids=[insert_id],
                skip_invalid_rows=False, ignore_unknown_values=False,
            )
            if not errors:
                logger.info(f"[{db_label}] INSERT SUCCESS | table={table_id} | tracking_id={tracking_id}")
                return True
            raise RuntimeError(f"BigQuery row errors: {errors}")
        except Exception as exc:
            if attempt < total_attempts:
                retry_delay = _BQ_INSERT_RETRY_DELAY_SEC * (2 ** (attempt - 1))
                retry_delay += random.uniform(0, _BQ_INSERT_RETRY_DELAY_SEC / 2)
                if _is_retryable_bigquery_transport_error(exc):
                    _reset_bigquery_client(client)
                    logger.warning(
                        f"[{db_label}] koneksi BQ direset setelah error transport; "
                        f"retry {attempt}/{total_attempts} dalam {retry_delay:.2f} dtk | detail={exc}"
                    )
                else:
                    logger.warning(
                        f"[{db_label}] RETRY {attempt}/{total_attempts} dalam {retry_delay:.2f} dtk | detail={exc}"
                    )
                time.sleep(retry_delay)
                continue
            log_db_status(db_label, "INSERT FAILED", "execute_bigquery_insert",
                          error="BQ_INSERT_FAILED", detail=f"table={table_id} | {exc}",
                          tracking_id=tracking_id, username=username)
            return False
    return False


# ======================================================
# HELPERS
# ======================================================

def get_connection(cnxn_string=None):
    """SQL Server sudah tidak dipakai di versi ini. Dipertahankan hanya agar modul lama yang
    meng-import nama ini tidak gagal saat startup; selalu mengembalikan None."""
    logger.error("[DB_CONNECTION] SQL Server dinonaktifkan; get_connection() tidak lagi tersedia (pindahkan pemanggil ke BigQuery)")
    return None


def format_sql_date(dt):
    if dt is None or str(dt).lower() == "none":
        return None

    try:
        if isinstance(dt, str):
            dt = dt.replace("T", " ").split("+")[0].split(".")[0]
            dt = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")

        if isinstance(dt, datetime):
            return dt.strftime("%Y-%m-%d %H:%M:%S")

        return str(dt)

    except Exception as e:
        log_db_status(
            db_label="DATE_FORMAT",
            status="FAILED",
            stage="format_sql_date",
            error="DATE_FORMAT_FAILED",
            detail=f"value={dt} | {e}",
            extra={
                "error": "DATE_FORMAT_FAILED",
                "stage": "format_sql_date",
                "value": str(dt)
            }
        )
        return None


def log_db_status(
    db_label,
    status,
    stage,
    detail=None,
    error=None,
    tracking_id=None,
    username=None,
    extra=None
):
    log_message = (
        f"[DATABASE_SERVICE] "
        f"db={db_label} | "
        f"status={status} | "
        f"stage={stage} | "
        f"tracking_id={tracking_id} | "
        f"user={username} | "
        f"detail={detail} | "
        f"error={error}"
    )

    if error:
        logger.error(
            log_message,
            exc_info=True,
            extra=extra or {
                "error": error,
                "db_label": db_label,
                "tracking_id": tracking_id,
                "username": username,
                "stage": stage,
                "status": status
            }
        )
    else:
        logger.info(log_message)

# ======================================================
# RECONCILIATION (check comment service) -- BigQuery
# ======================================================
_CONTENT_MATCH_TIME_TOLERANCE_SECONDS = 5 * 60
# tracking_id dicocokkan EXACT dengan prefix+comment_id: "" (fallback_service), CMT-, FLOW-, CPL-.
_BQ_TRACKING_ID_PREFIXES = tuple(dict.fromkeys(
    p.strip() for p in os.getenv("BQ_TRACKING_ID_PREFIXES", ",CMT-,FLOW-,CPL-").split(",")
))
# Fallback cocok-isi (nama, teks, tanggal) untuk baris lama tanpa tracking_id: FULL SCAN, default mati.
_BQ_CONTENT_MATCH_FALLBACK = os.getenv("BQ_CONTENT_MATCH_FALLBACK", "0") == "1"
_PROCESSED_CACHE_TTL_SEC = float(os.getenv("BQ_PROCESSED_CACHE_TTL_SEC", "3600"))
_PROCESSED_CACHE_MAX = 50000
_PROCESSED_CACHE = {}          # comment_id -> waktu kedaluwarsa (monotonic); HANYA hasil positif
_PROCESSED_CACHE_LOCK = threading.Lock()
_TRANSIENT_BQ_API_ERRORS = {
    "TooManyRequests", "ServiceUnavailable", "InternalServerError", "BadGateway", "DeadlineExceeded",
}


def _processed_cache_hit(cid):
    with _PROCESSED_CACHE_LOCK:
        exp = _PROCESSED_CACHE.get(cid)
        if exp is None:
            return False
        if exp < time.monotonic():
            _PROCESSED_CACHE.pop(cid, None)
            return False
        return True


def _processed_cache_put(cid):
    if _PROCESSED_CACHE_TTL_SEC <= 0:
        return
    with _PROCESSED_CACHE_LOCK:
        if len(_PROCESSED_CACHE) >= _PROCESSED_CACHE_MAX:
            now = time.monotonic()
            for k in [k for k, v in _PROCESSED_CACHE.items() if v < now]:
                _PROCESSED_CACHE.pop(k, None)
            if len(_PROCESSED_CACHE) >= _PROCESSED_CACHE_MAX:
                _PROCESSED_CACHE.clear()
        _PROCESSED_CACHE[cid] = time.monotonic() + _PROCESSED_CACHE_TTL_SEC


def _bq_query_rows(sql, query_parameters):
    """Query BigQuery dengan retry untuk error transport/transient. Raise kalau akhirnya gagal."""
    if bigquery is None:
        raise RuntimeError("dependency google-cloud-bigquery belum terpasang")
    total_attempts = _BQ_QUERY_MAX_RETRIES + 1
    for attempt in range(1, total_attempts + 1):
        client = get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery client tidak tersedia")
        try:
            job = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=query_parameters))
            return list(job.result(timeout=_BQ_QUERY_TIMEOUT_SEC))
        except Exception as exc:
            transport = _is_retryable_bigquery_transport_error(exc)
            transient = type(exc).__name__ in _TRANSIENT_BQ_API_ERRORS
            if attempt < total_attempts and (transport or transient):
                if transport:
                    _reset_bigquery_client(client)
                delay = _BQ_INSERT_RETRY_DELAY_SEC * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
                logger.warning(f"[BQ_QUERY] retry {attempt}/{total_attempts} dalam {delay:.2f} dtk | {exc}")
                time.sleep(delay)
                continue
            raise
    raise RuntimeError("BigQuery query gagal")


def count_socmed_questions(brand_name: str, post_link: str | None = None,
                           current_day_only: bool = False) -> int:
    """Hitung log komentar untuk limiter memakai tabel reporting BigQuery."""
    if bigquery is None:
        raise RuntimeError("dependency google-cloud-bigquery belum terpasang")
    filters = ["NamaSocmed = @brand_name"]
    parameters = [
        bigquery.ScalarQueryParameter("brand_name", "STRING", brand_name),
    ]
    if post_link is not None:
        filters.append("QuestionLink = @post_link")
        parameters.append(bigquery.ScalarQueryParameter("post_link", "STRING", post_link))
    if current_day_only:
        filters.append(
            "DATE(SAFE_CAST(CSAnswerDate AS TIMESTAMP), 'Asia/Jakarta') "
            "= CURRENT_DATE('Asia/Jakarta')"
        )

    sql = (
        f"SELECT COUNT(*) AS total FROM `{BQ_QUESTION_TABLE}` "
        f"WHERE {' AND '.join(filters)}"
    )
    rows = _bq_query_rows(sql, parameters)
    return int(rows[0]["total"]) if rows else 0


def _bq_find_processed(comment_ids):
    """Set str(comment_id) yang sudah punya baris di tabel pertanyaan BigQuery. Raise kalau query gagal."""
    if bigquery is None:
        raise RuntimeError("dependency google-cloud-bigquery belum terpasang")
    found = set()
    pending = []
    for cid in (str(c) for c in comment_ids):
        if _processed_cache_hit(cid):
            found.add(cid)
        else:
            pending.append(cid)

    CHUNK_SIZE = 300
    for i in range(0, len(pending), CHUNK_SIZE):
        cand_to_cid = {}
        for cid in pending[i:i + CHUNK_SIZE]:
            for prefix in _BQ_TRACKING_ID_PREFIXES:
                cand_to_cid[f"{prefix}{cid}"] = cid
        sql = (
            f"SELECT DISTINCT tracking_id FROM `{BQ_QUESTION_TABLE}` "
            "WHERE tracking_id IN UNNEST(@cands)"
        )
        rows = _bq_query_rows(sql, [bigquery.ArrayQueryParameter("cands", "STRING", list(cand_to_cid))])
        for row in rows:
            cid = cand_to_cid.get(row[0])
            if cid:
                found.add(cid)
                _processed_cache_put(cid)
    return found


def _bq_content_match(username, question_text, question_date):
    if bigquery is None:
        raise RuntimeError("dependency google-cloud-bigquery belum terpasang")
    qd = question_date
    if qd.tzinfo is not None:
        qd = qd.astimezone(timezone.utc).replace(tzinfo=None)
    qd = qd.replace(tzinfo=timezone.utc)
    sql = (
        f"SELECT 1 FROM `{BQ_QUESTION_TABLE}` "
        "WHERE CustomerName = @u AND CustomerQuestion = @q "
        "AND ABS(TIMESTAMP_DIFF(SAFE_CAST(QuestionDate AS TIMESTAMP), @qd, SECOND)) <= @tol LIMIT 1"
    )
    rows = _bq_query_rows(sql, [
        bigquery.ScalarQueryParameter("u", "STRING", username),
        bigquery.ScalarQueryParameter("q", "STRING", question_text),
        bigquery.ScalarQueryParameter("qd", "TIMESTAMP", qd),
        bigquery.ScalarQueryParameter("tol", "INT64", _CONTENT_MATCH_TIME_TOLERANCE_SECONDS),
    ])
    return len(rows) > 0


def is_comment_processed(comment_id, on_error=False, username=None, question_text=None, question_date=None):
    """
    Cek apakah comment sudah punya baris di tabel pertanyaan BigQuery.

    1. tracking_id exact: "{id}", "CMT-{id}", "FLOW-{id}", "CPL-{id}" (BQ_TRACKING_ID_PREFIXES).
    2. Opsional (BQ_CONTENT_MATCH_FALLBACK=1): cocok isi (nama, teks, tanggal +-5 menit) untuk baris
       lama tanpa tracking_id. FULL SCAN -- nyalakan hanya kalau memang ada baris lama seperti itu.

    Hasil positif di-cache (BQ_PROCESSED_CACHE_TTL_SEC); hasil negatif TIDAK pernah di-cache.
    on_error = nilai yang dikembalikan kalau query gagal (reconciliation: True = fail-closed).
    """
    cid = str(comment_id)
    try:
        if cid in _bq_find_processed([cid]):
            return True
        if _BQ_CONTENT_MATCH_FALLBACK and username and question_text and question_date:
            return _bq_content_match(username, question_text, question_date)
        return False
    except Exception as e:
        log_db_status(
            db_label="RECONCILIATION", status="FAILED", stage="is_comment_processed",
            error="CHECK_PROCESSED_FAILED", detail=str(e),
        )
        return on_error


def get_processed_comment_ids(comment_ids, on_error=True):
    """
    Versi BATCH dari is_comment_processed(): 1 query BigQuery per chunk (300 id), bukan 1 per comment.
    Return set str(comment_id) yang SUDAH punya baris. Query gagal -> fail-closed: on_error=True
    menganggap SEMUA sudah diproses (cegah double-reply), on_error=False menganggap semua belum.
    """
    comment_ids = [str(c) for c in comment_ids]
    if not comment_ids:
        return set()
    try:
        return _bq_find_processed(comment_ids)
    except Exception as e:
        log_db_status(
            db_label="RECONCILIATION", status="FAILED", stage="get_processed_comment_ids",
            error="CHECK_PROCESSED_BATCH_FAILED", detail=str(e),
        )
        return set(comment_ids) if on_error else set()


# ======================================================
# LOCK (Postgres advisory lock, pengganti sp_getapplock)
# ======================================================

def _pg_lock_key(lock_name):
    return int.from_bytes(hashlib.sha256(str(lock_name).encode("utf-8")).digest()[:8], "big", signed=True)


def try_acquire_run_lock(lock_name="check_comment_service_hourly"):
    """
    Kunci level session Postgres (pg_try_advisory_lock), tanpa tabel. Dipakai supaya kalau ada lebih
    dari 1 instance bot, hanya 1 yang memproses comment/siklus yang sama (cegah double-reply).

    Return koneksi (kunci aktif selama koneksi terbuka) kalau dapat kunci, None kalau gagal atau
    sedang dipegang pihak lain. Caller WAJIB menutup lewat release_run_lock() /
    comment_processing_lock().
    """
    conn = None
    try:
        conn = _pg_connect()
        cur = conn.cursor()
        cur.execute("SELECT pg_try_advisory_lock(%s)", (_pg_lock_key(lock_name),))
        row = cur.fetchone()
        if row and row[0]:
            return conn
        _pg_close(conn)
        return None
    except Exception as e:
        log_db_status(
            db_label="RECONCILIATION", status="FAILED", stage="try_acquire_run_lock",
            error="LOCK_ACQUIRE_FAILED", detail=str(e),
        )
        _pg_close(conn)
        return None


def run_lock_still_held(conn, lock_name="check_comment_service_hourly"):
    """
    Heartbeat + verifikasi: True kalau koneksi hidup DAN advisory lock masih dipegang koneksi ini.
    Koneksi putus -> Postgres melepas lock -> fungsi ini False. Query berkala ini juga menjaga
    koneksi tidak dianggap idle oleh firewall/NAT.
    """
    try:
        u = _pg_lock_key(lock_name) & 0xFFFFFFFFFFFFFFFF
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
            "AND granted AND objsubid = 1 AND classid::bigint = %s AND objid::bigint = %s",
            (u >> 32, u & 0xFFFFFFFF),
        )
        return cur.fetchone() is not None
    except Exception:
        return False


def release_run_lock(conn, lock_name="check_comment_service_hourly"):
    """Lepas kunci dari try_acquire_run_lock(), lalu tutup koneksinya."""
    try:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_unlock(%s)", (_pg_lock_key(lock_name),))
    except Exception:
        pass
    finally:
        _pg_close(conn)


@contextmanager
def comment_processing_lock(comment_id):
    """
    Context manager: pegang lock eksklusif untuk 1 comment_id selama blok `with`; PASTI dilepas
    saat keluar blok (normal maupun exception/return).

    Usage:
        with comment_processing_lock(comment_id) as acquired:
            if not acquired:
                return   # sedang dipegang proses/instance lain
            ... proses & kirim reply ...

    Kalau perlu reroute ke handle_fallback() untuk comment_id yang sama, keluar dulu dari blok
    ini sebelum memanggil handle_fallback() supaya lock lama dilepas lebih dulu.
    """
    lock_name = f"comment_{comment_id}"
    conn = try_acquire_run_lock(lock_name=lock_name)
    try:
        yield conn is not None
    finally:
        if conn is not None:
            release_run_lock(conn, lock_name=lock_name)


# ======================================================
# MAIN INSERT
# ======================================================
#
# Kolom:
#   - ConfidenceScore  -> QualifiedConfidenceScore  (isinya sudah qualified_confidence
#                          sejak revisi rag_service.py, bukan raw confidence lagi)
#   - RagStatus        -> OverallStatus             (isinya status retrieval mentah:
#                          "ok" / "below_threshold" / "no_data" / "no_rag" / "guarded")
#   - ReplyStatus      -> kolom BARU. Keputusan final "rag" / "no_rag" / "fallback"
#                          dari comment_service.py / fallback_service.py.
#   - ConfidenceSource -> kolom BARU. Menjelaskan ASAL angka QualifiedConfidenceScore,
#                          supaya tidak tertukar makna saat dianalisis di reporting:
#                            "rag"                : hasil similarity search RAG asli
#                            "fallback_similarity" : cosine similarity komentar vs jawaban
#                                                    AI di jalur fallback
#                            "guard"               : jawaban template rule-based
#                            "no_rag"              : jalur quiz/event/sharing di comment_service
# ======================================================

def insert_socmed_question(
    CustomerName=None,
    AccountName=None,
    QuestionLink=None,
    QuestionDate=None,
    CSReceiveDate=None,
    CSAnswerDate=None,
    Shifting=None,
    Category=None,
    SubCategory=None,
    SubCategoryDetail=None,
    Note=None,
    CustomerQuestion=None,
    CSAnswered=None,
    TrafficGroup=None,
    Leads=None,
    SocmedCategory=None,
    SocmedSubCategory=None,
    NamaSocmed=None,
    Product=None,
    Brand=None,
    PegawaiID=None,
    Logbook=None,
    LOB=None,
    txtCreatedby=None,
    dtCreated=None,
    SLA=None,
    SLARTH=None,
    SLARTM=None,
    txtKontakID=None,
    txtUpdatedBy=None,
    dtUpdated=None,
    txtCaseID=None,
    txtJenisInteraksi=None,
    txtKategoriInteraksi=None,
    txtStatusComplaint=None,
    txtNodataImage=None,
    txtSentiment=None,
    txtRoomId=None,
    QualifiedConfidenceScore=None,
    OverallStatus=None,
    ReplyStatus=None,
    ConfidenceSource=None,
    tracking_id=None,
    comment_id=None,
):

    # ======================================================
    # FORMAT DATE
    # ======================================================

    f_QuestionDate = format_sql_date(QuestionDate)
    f_CSReceiveDate = format_sql_date(CSReceiveDate)
    f_CSAnswerDate = format_sql_date(CSAnswerDate)
    f_dtCreated = format_sql_date(dtCreated)
    f_dtUpdated = format_sql_date(dtUpdated)

    if not tracking_id and comment_id is not None:
        tracking_id = f"CMT-{comment_id}"

    # HANDOVER AGENCY = tidak masuk national
    is_handover_agency = (
        str(PegawaiID).strip().upper() == "HANDOVER_AGENCY"
    )

    # ======================================================
    # ADMIN REPLAY (update baris yang sudah ada)
    # ======================================================

    if _is_current_admin_replay(tracking_id):
        if not tracking_id:
            logger.error("[ADMIN_REPLAY] cannot update existing row without tracking_id")
            return False

        bq_replay_ok = _bq_replay_update(
            CSAnswered, QualifiedConfidenceScore, OverallStatus, ReplyStatus,
            ConfidenceSource, tracking_id,
        )
        return bool(bq_replay_ok)

    # ======================================================
    # BIGQUERY (satu-satunya penyimpanan reporting; dasar pengecekan "sudah diproses")
    # ======================================================

    bq_row = {
        "CustomerName": CustomerName, "AccountName": AccountName,
        "QuestionLink": QuestionLink, "QuestionDate": f_QuestionDate,
        "CSReceiveDate": f_CSReceiveDate, "CSAnswerDate": f_CSAnswerDate,
        "Shifting": Shifting, "Category": Category, "SubCategory": SubCategory,
        "SubCategoryDetail": SubCategoryDetail, "Note": Note,
        "CustomerQuestion": CustomerQuestion, "CSAnswered": CSAnswered,
        "TrafficGroup": TrafficGroup, "Leads": Leads,
        "SocmedCategory": SocmedCategory, "SocmedSubCategory": SocmedSubCategory,
        "NamaSocmed": NamaSocmed, "Product": Product, "Brand": Brand,
        "PegawaiID": PegawaiID, "Logbook": Logbook, "LOB": LOB,
        "txtCreatedby": txtCreatedby, "dtCreated": f_dtCreated,
        "SLA": SLA, "SLARTH": SLARTH, "SLARTM": SLARTM,
        "txtKontakID": txtKontakID, "txtUpdatedBy": txtUpdatedBy,
        "dtUpdated": f_dtUpdated, "txtCaseID": txtCaseID,
        "txtJenisInteraksi": txtJenisInteraksi,
        "txtKategoriInteraksi": txtKategoriInteraksi,
        "txtStatusComplaint": txtStatusComplaint,
        "txtNodataImage": txtNodataImage, "txtSentiment": txtSentiment,
        "txtRoomId": txtRoomId,
        "QualifiedConfidenceScore": QualifiedConfidenceScore,
        "OverallStatus": OverallStatus, "ReplyStatus": ReplyStatus,
        "ConfidenceSource": ConfidenceSource, "tracking_id": tracking_id,
    }
    bq_row = _bq_row_with_sequence_id(
        BQ_QUESTION_TABLE, bq_row, PG_SEQ_QUESTION, "BQ_SOCMED_QUESTION", tracking_id,
    )
    bq_success = execute_bigquery_insert(
        BQ_QUESTION_TABLE, bq_row, db_label="BQ_SOCMED_QUESTION",
        tracking_id=tracking_id, username=CustomerName, row_id=tracking_id,
    )

    # ======================================================
    # FINAL RESULT
    # ======================================================

    if not bq_success:
        # Baris ini sekarang dasar pengecekan "sudah diproses"; kalau tidak tercatat,
        # reconciliation bisa memproses ulang comment yang sama (risiko double-reply).
        log_db_status(
            db_label="BQ_SOCMED_QUESTION",
            status="CRITICAL",
            stage="insert_socmed_question",
            tracking_id=tracking_id,
            username=CustomerName,
            error="BQ_QUESTION_INSERT_FAILED",
            detail="baris tidak tercatat di BigQuery -> risiko double-reply oleh reconciliation"
        )

    return bq_success


def _bq_replay_update(CSAnswered, QualifiedConfidenceScore, OverallStatus, ReplyStatus,
                      ConfidenceSource, tracking_id):
    """
    UPDATE baris yang sudah ada di BigQuery (admin replay). True hanya kalau >=1 baris berubah.
    Baris yang masih di streaming buffer (sekitar 90 menit sejak insert) tidak bisa di-UPDATE:
    fungsi ini mengembalikan False dengan log yang jelas. CSAnswerDate/dtUpdated tidak ikut diubah
    (tipe kolom belum diketahui).
    """
    if bigquery is None:
        raise RuntimeError("dependency google-cloud-bigquery belum terpasang")
    client = get_bigquery_client()
    if client is None:
        return False
    sql = f"""
    UPDATE `{BQ_QUESTION_TABLE}`
    SET CSAnswered=@answer, QualifiedConfidenceScore=@score,
        OverallStatus=@overall, ReplyStatus=@reply_status,
        ConfidenceSource=@confidence_source
    WHERE tracking_id=@tracking_id
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("answer", "STRING", CSAnswered),
        bigquery.ScalarQueryParameter("score", "FLOAT64", QualifiedConfidenceScore),
        bigquery.ScalarQueryParameter("overall", "STRING", OverallStatus),
        bigquery.ScalarQueryParameter("reply_status", "STRING", ReplyStatus),
        bigquery.ScalarQueryParameter("confidence_source", "STRING", ConfidenceSource),
        bigquery.ScalarQueryParameter("tracking_id", "STRING", str(tracking_id)),
    ])
    try:
        job = client.query(sql, job_config=job_config)
        job.result(timeout=_BQ_QUERY_TIMEOUT_SEC)
        affected = job.num_dml_affected_rows or 0
    except Exception as exc:
        if "streaming buffer" in str(exc).lower():
            logger.error(
                f"[BQ_SOCMED_QUESTION_REPLAY] baris masih di streaming buffer, UPDATE ditolak; "
                f"ulangi replay nanti | tracking_id={tracking_id}"
            )
        else:
            logger.error(f"[BQ_SOCMED_QUESTION_REPLAY] update failed | tracking_id={tracking_id} | {exc}")
        return False
    if affected <= 0:
        logger.warning(f"[BQ_SOCMED_QUESTION_REPLAY] no row updated | tracking_id={tracking_id}")
        return False
    logger.info(f"[BQ_SOCMED_QUESTION_REPLAY] UPDATE SUCCESS | rows={affected} | tracking_id={tracking_id}")
    return True


# ======================================================
# TOKEN USAGE
# ======================================================
#
#   - cached_token     : cached_content_token_count dari Gemini usage_metadata
#   - non_cached_token : prompt_token_count - cached_token
#   - token_input      : tetap dipertahankan untuk compatibility dashboard lama
#   - Stage            : rincian token INPUT per stage untuk satu komentar, mis.
#                        "guard = 1200 | cta = 3400 | generate = 9000"
#                        (kolom Stage NVARCHAR(500)).
#
# ======================================================

def insert_to_used_token(
    social_media,
    brand,
    username,
    prompt_input,
    prompt_output,
    token_input,
    token_output,
    jenis,
    tracking_id=None,
    cached_token=None,
    non_cached_token=None,
    stage=None,
):
    """
    Insert token usage to the configured BigQuery table. Return True/False.

    stage ditulis ke kolom Stage. Dari TokenAccumulator.flush() isinya sudah berformat
    "guard = 1200 | cta = 3400 | generate = 9000". Kalau caller lama mengirim nama stage polos
    (mis. "guard"), otomatis diformat jadi "guard = <token_input>".

    insertId stabil: tok-{tracking_id}-{jenis}-{hash(stage, token_input, token_output)}.
    """

    stage_value = None
    if stage:
        stage_value = str(stage)
        if "=" not in stage_value:
            stage_value = f"{stage_value} = {token_input or 0}"
        stage_value = stage_value[:500]

    bq_row = {
        "social_media": social_media, "brand": brand, "username": username,
        "log_date": format_sql_date(datetime.now(WIB).replace(tzinfo=None)),
        "prompt_input": prompt_input, "prompt_output": prompt_output,
        "token_input": token_input, "Stage": stage_value,
        "token_output": token_output, "jenis": jenis,
        "cached_token": cached_token, "non_cached_token": non_cached_token,
        "tracking_id": tracking_id,
    }
    bq_row = _bq_row_with_sequence_id(
        BQ_TOKEN_TABLE, bq_row, PG_SEQ_TOKEN, "BQ_TOKEN_USAGE", tracking_id,
    )
    row_id = None
    if tracking_id:
        digest = hashlib.sha1(
            f"{stage_value}|{token_input}|{token_output}".encode("utf-8")
        ).hexdigest()[:12]
        row_id = f"tok-{tracking_id}-{jenis}-{digest}"
    return execute_bigquery_insert(
        BQ_TOKEN_TABLE, bq_row, db_label="BQ_TOKEN_USAGE",
        tracking_id=tracking_id, username=username, row_id=row_id,
    )


# ======================================================
# TOKEN USAGE HELPER
# ======================================================

def extract_and_log_token_usage(
    response,
    social_media,
    brand,
    username,
    prompt_input,
    prompt_output,
    jenis,
    stage,
    tracking_id=None,
):
    """
    Helper TERPUSAT: ambil usage_metadata dari response Gemini (SDK
    google-genai), pecah jadi cached_token/non_cached_token, lalu insert
    dalam SATU pemanggilan.

    CATATAN: fungsi ini bikin 1 BARIS PER STAGE (fallback fail-safe untuk
    caller yang belum pindah ke TokenAccumulator).

    Fail-open: error pada token logging tidak boleh membuat reply user gagal.
    """
    try:
        usage = getattr(response, "usage_metadata", None) if response else None
        prompt_tokens = getattr(usage, "prompt_token_count", 0) if usage else 0
        output_tokens = getattr(usage, "candidates_token_count", 0) if usage else 0
        cached_tokens = getattr(usage, "cached_content_token_count", None) if usage else None
        non_cached_tokens = (prompt_tokens - cached_tokens) if cached_tokens else None

        return insert_to_used_token(
            social_media, brand, username, prompt_input, prompt_output,
            prompt_tokens, output_tokens, jenis,
            tracking_id=tracking_id,
            cached_token=cached_tokens,
            non_cached_token=non_cached_tokens,
            stage=stage,
        )
    except Exception:
        log_db_status(
            db_label="TOKEN_USAGE",
            status="EXTRACT_FAILED",
            stage="extract_and_log_token_usage",
            tracking_id=tracking_id,
            username=username,
            error="TOKEN_USAGE_EXTRACT_FAILED",
        )
        return False


# ======================================================
# TOKEN ACCUMULATOR
# ======================================================

# Thinking token ditagih Google sebagai OUTPUT tapi tidak ada di
# candidates_token_count. Set TOKEN_OUTPUT_INCLUDE_THINKING=0 untuk kembali ke
# perilaku lama (token_output tanpa thinking).
_TOKEN_OUTPUT_INCLUDE_THINKING = os.getenv("TOKEN_OUTPUT_INCLUDE_THINKING", "1") == "1"


class TokenAccumulator:
    """
    Menggabungkan seluruh token usage dari satu event komentar/DM menjadi
    SATU row di database (1 instance = 1 event/request).

    Cara pakai:
        acc = TokenAccumulator(tracking_id=flow_group, brand_id=brand_id)
        # ...diteruskan ke run_product_guard / detect_complaint /
        #    handle_comment / handle_fallback lewat parameter token_acc
        acc.username = username
        acc.flush(jenis="comment", prompt_input=prompt, prompt_output=reply_message)

    add() sekarang thread-safe (lock), karena beberapa stage bisa saja
    menambahkan token dari thread berbeda.
    """

    def __init__(self, tracking_id=None, brand_id=None, username=None, social_media="instagram"):
        self.tracking_id = tracking_id
        self.brand_id = brand_id
        self.username = username
        self.social_media = social_media
        self.prompt_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.non_cached_tokens = 0
        self._has_cache_info = False  # True kalau MINIMAL 1 call kena cache-hit
        self.stages_hit = []          # urutan stage yang terpanggil (untuk log)
        self.stage_tokens = {}        # stage -> total token INPUT (masuk kolom Stage)
        self.stage_cached = {}        # stage -> total cached token (hanya untuk log)
        self.stage_thinking = {}      # stage -> thinking token (hanya untuk log)
        self.thinking_tokens = 0      # total thinking token semua stage
        self._flushed = False
        self._lock = threading.Lock()

    def add(self, info_or_response, stage=None):
        with self._lock:
            self._add_unlocked(info_or_response, stage)

    def _add_unlocked(self, info_or_response, stage=None):
        """
        Terima salah satu dari 2 bentuk:
        - dict payload dari on_token_usage callback (engine_wrapper.py):
          {"prompt_tokens","cached_tokens","non_cached_tokens","output_tokens","stage",...}
        - objek response Gemini mentah (`response.usage_metadata`).
        """
        if info_or_response is None:
            return
        if isinstance(info_or_response, dict):
            prompt_tokens = info_or_response.get("prompt_tokens") or 0
            output_tokens = info_or_response.get("output_tokens") or 0
            cached_tokens = info_or_response.get("cached_tokens")
            # engine_wrapper mengirim kunci "thoughts_tokens"; "thinking_tokens"
            # tetap didukung untuk caller lain.
            thinking_tokens = (
                info_or_response.get("thinking_tokens")
                or info_or_response.get("thoughts_tokens")
                or 0
            )
            stage = info_or_response.get("stage") or stage
        else:
            usage = getattr(info_or_response, "usage_metadata", None)
            prompt_tokens = getattr(usage, "prompt_token_count", 0) if usage else 0
            output_tokens = getattr(usage, "candidates_token_count", 0) if usage else 0
            cached_tokens = getattr(usage, "cached_content_token_count", None) if usage else None
            thinking_tokens = getattr(usage, "thoughts_token_count", 0) if usage else 0

        self.prompt_tokens += prompt_tokens or 0
        self.output_tokens += output_tokens or 0
        if cached_tokens:
            self._has_cache_info = True
            self.cached_tokens += cached_tokens
            self.non_cached_tokens += max((prompt_tokens or 0) - cached_tokens, 0)
        else:
            self.non_cached_tokens += prompt_tokens or 0
        if stage:
            self.stages_hit.append(stage)
        stage_key = stage or "unknown"
        self.stage_tokens[stage_key] = self.stage_tokens.get(stage_key, 0) + (prompt_tokens or 0)
        self.thinking_tokens += thinking_tokens or 0
        if thinking_tokens:
            self.stage_thinking[stage_key] = self.stage_thinking.get(stage_key, 0) + thinking_tokens
        if cached_tokens:
            self.stage_cached[stage_key] = self.stage_cached.get(stage_key, 0) + cached_tokens

    @property
    def has_usage(self):
        return bool(self.prompt_tokens or self.output_tokens or self.stage_tokens)

    @property
    def is_flushed(self):
        return self._flushed

    def stage_summary(self):
        """
        Rincian token INPUT per stage untuk kolom `Stage`, mis.
        "guard = 1200 | cta = 3400 | generate = 9000". None kalau belum ada call.
        """
        if not self.stage_tokens:
            return None
        return " | ".join(f"{name} = {tokens}" for name, tokens in self.stage_tokens.items())

    def flush(self, jenis, prompt_input="", prompt_output=""):
        """
        Insert SATU baris final -- total dari SEMUA .add() sepanjang pipeline.
        Aman dipanggil max 1x per instance (panggilan ke-2 dilewati).
        """
        if self._flushed:
            logger.warning(
                f"[TokenAccumulator] flush() dipanggil >1x utk "
                f"tracking_id={self.tracking_id} -- dilewati, cegah double-count."
            )
            return False
        self._flushed = True
        logger.info(
            f"[TokenAccumulator] tracking_id={self.tracking_id} | brand={self.brand_id} | "
            f"stages={self.stage_summary()} | prompt_tokens={self.prompt_tokens} | "
            f"output_tokens={self.output_tokens} | cached={self.cached_tokens} | "
            f"non_cached={self.non_cached_tokens} | thinking={self.thinking_tokens} | "
            f"cached_per_stage={self.stage_cached or '-'} | thinking_per_stage={self.stage_thinking or '-'}"
        )
        return insert_to_used_token(
            self.social_media, self.brand_id, self.username or "",
            prompt_input, prompt_output,
            self.prompt_tokens,
            self.output_tokens + (self.thinking_tokens if _TOKEN_OUTPUT_INCLUDE_THINKING else 0),
            jenis,
            tracking_id=self.tracking_id,
            cached_token=(self.cached_tokens if self._has_cache_info else None),
            non_cached_token=(self.non_cached_tokens if self.prompt_tokens else None),
            stage=self.stage_summary(),
        )