import os
import time
import hashlib
import logging
import traceback
import threading
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify
from dotenv import load_dotenv

load_dotenv()

from datetime import datetime, timezone, timedelta
from services.utils.email_alert import EmailAlertHandler

WIB = timezone(timedelta(hours=7))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

root_logger = logging.getLogger()

email_handler = EmailAlertHandler()
email_handler.setLevel(logging.ERROR)

root_logger.addHandler(email_handler)

logger = logging.getLogger(__name__)

app = Flask(__name__)

# ========== THREAD POOL ==========
MAX_WORKERS = int(os.getenv("WEBHOOK_MAX_WORKERS", "20"))
_executor   = ThreadPoolExecutor(max_workers=MAX_WORKERS)
logger.info(f"[ThreadPool] Initialized: max_workers={MAX_WORKERS}")

# ========== DEDUPLICATION ==========
processed_messages = {}
message_lock       = Lock()
MESSAGE_EXPIRY     = 7200

def _start_dedup_cleanup_thread():
    def _loop():
        while True:
            time.sleep(1800)
            try:
                with message_lock:
                    now     = time.time()
                    expired = [
                        k for k, v in processed_messages.items()
                        if now - v > MESSAGE_EXPIRY
                    ]
                    for k in expired:
                        del processed_messages[k]
                    if expired:
                        logger.info(
                            f"[Dedup] Cleanup: removed={len(expired)} "
                            f"remaining={len(processed_messages)}"
                        )
            except Exception:
                logger.exception("[Dedup] Cleanup failed")
    threading.Thread(target=_loop, daemon=True, name="dedup-cleanup").start()
    logger.info("[Dedup] Cleanup thread started")

# Jalankan thread pembersih duplikasi pesan
_start_dedup_cleanup_thread()

def get_message_hash(data):
    try:
        entry = data.get("entry", [{}])[0]
        if "messaging" in entry:
            msg    = entry["messaging"][0]
            msg_id = msg.get("message", {}).get("mid")
            if msg_id:
                return hashlib.md5(f"dm_{msg_id}".encode()).hexdigest()
            return hashlib.md5(
                f"dm_{msg.get('sender',{}).get('id','')}_{msg.get('timestamp','')}".encode()
            ).hexdigest()
        elif "changes" in entry:
            comment_id = entry["changes"][0].get("value", {}).get("id", "")
            return hashlib.md5(f"comment_{comment_id}".encode()).hexdigest()
        return hashlib.md5(str(data).encode()).hexdigest()
    except Exception as e:
        logger.error(f"[app] Hash failed: {e}")
        return hashlib.md5(str(data).encode()).hexdigest()

def is_duplicate(message_hash):
    with message_lock:
        now     = time.time()
        expired = [k for k, v in processed_messages.items() if now - v > MESSAGE_EXPIRY]
        for k in expired:
            del processed_messages[k]
        if message_hash in processed_messages:
            return True
        processed_messages[message_hash] = now
        return False

# ========== HELPER ==========
def _get_all_brands() -> list:
    base = os.path.join(os.getcwd(), "brands")
    if not os.path.exists(base):
        return []
    return [
        d for d in os.listdir(base)
        if os.path.isdir(os.path.join(base, d)) and not d.startswith("__")
    ]

# ========== SYNC DB → JSON ==========
SYNC_GLOBAL_LOCK = threading.Lock()
_SYNC_COMPLETED_ONCE = False

def run_all_brand_sync():
    global _SYNC_COMPLETED_ONCE
    with SYNC_GLOBAL_LOCK:
        from core.faq_sync import sync_faq_universal
        from core.config_loader import clear_config_caches
        from core.handler_loader import clear_handler_cache

        logger.info(f"[Sync] Universal Sync Lock Acquired.")
        try:
            clear_config_caches()
            clear_handler_cache()
        except Exception as e:
            logger.error(f"[Sync] Cache clear failed: {e}")

        all_brands = _get_all_brands()

        for brand in all_brands:
            try:
                sync_faq_universal(brand)
                logger.info(f"[Sync] Done universal profiling for: {brand}")
            except Exception as e:
                logger.error(f"[Sync] Failed universal profile {brand}: {e}")

        # komentar PERTAMA
        # sebuah brand setelah cache kosong/basi bakal jalan dengan
        # kms_signals kosong dulu (fail-open, guard tetap pakai BQ +
        # hardcode notes) sambil background refresh nyelesain buat
        # komentar berikutnya 
        _SYNC_COMPLETED_ONCE = True
        logger.info("[Sync] All brands universally synced and memory safely released.")


def ensure_brand_data_ready(brand_id: str):
    """
    Memastikan data brand tujuan sudah siap di disk sebelum RAG membaca.
    Menggunakan Non-Blocking Try-Lock untuk mencegah deadlock thread.
    """
    from services.rag_service import get_paths
    from core.faq_sync import sync_faq_universal

    try:
        _, faq_path, _ = get_paths(brand_id, "faq")
        _, pk_path, _ = get_paths(brand_id, "pk")
        
        # get_paths selalu mengembalikan string untuk konfigurasi yang valid.
        # Guard ini tetap diperlukan agar konfigurasi rusak tidak diteruskan ke
        # os.path.* sebagai None dan menutupi penyebab aslinya.
        if not isinstance(faq_path, str) or not isinstance(pk_path, str):
            raise ValueError(f"[Guardrail] RAG path missing for brand={brand_id}")

        faq_missing = not os.path.exists(faq_path) or os.path.getsize(faq_path) == 0
        pk_missing = not os.path.exists(pk_path) or os.path.getsize(pk_path) == 0

        if not faq_missing and not pk_missing:
            return

        logger.warning(f"[Guardrail] Data for {brand_id} is missing or empty on disk.")
        
        # Non-blocking lock try
        lock_acquired = SYNC_GLOBAL_LOCK.acquire(blocking=False)
        
        if lock_acquired:
            try:
                logger.info(f"[Guardrail Lock] Lock secured. Executing emergency on-demand sync for: {brand_id}")
                sync_faq_universal(brand_id)
            finally:
                SYNC_GLOBAL_LOCK.release()
                logger.info(f"[Guardrail Lock] Lock safely released for: {brand_id}")
        else:
            logger.info(f"[Guardrail Bypass] Universal sync is currently running by another thread. Waiting 3s courtesy sleep...")
            time.sleep(3)
            
    except Exception as e:
        logger.error(f"[Guardrail Failure] Pre-flight verification crashed for {brand_id}: {e}")


# ========== SAFE CRON SCHEDULER ==========
from apscheduler.schedulers.background import BackgroundScheduler

# Misfire grace time dikunci 60 detik agar scheduler TIDAK mengeksekusi tugas masa lalu 
# yang terlewat saat container Cloud Run baru melakukan cold-start.
job_defaults = {
    'misfire_grace_time': 60,
    'coalesce': True
}
scheduler = BackgroundScheduler(timezone=WIB, job_defaults=job_defaults)
scheduler.add_job(run_all_brand_sync, "cron", hour=3, minute=0)

# Reconciliation job -- menangkap comment yang lolos dari webhook real-time
# (webhook gagal terkirim, comment ke-post pas server sempat down, dll).
# Jadwal (RECONCILIATION_SCHEDULE) didefinisikan di check_comment_service.py
# sendiri supaya satu sumber kebenaran, bukan di-hardcode ulang di sini.
from services.check_comment_service import run as run_check_comment, RECONCILIATION_SCHEDULE  # noqa: E402
scheduler.add_job(run_check_comment, **RECONCILIATION_SCHEDULE)

scheduler.start()
logger.info(f"[Scheduler] STARTED SAFELY | Jobs: {scheduler.get_jobs()}")

# ========== ROUTES ==========
@app.route("/")
def index():
    return "Bot Multi-Brand Engine is Running.", 200

@app.route("/admin/trigger-check-comment", methods=["POST"])
def trigger_check_comment():
    """
    Trigger manual siklus reconciliation check_comment_service tanpa nunggu
    jadwal cron (RECONCILIATION_SCHEDULE). Dilindungi token statis lewat
    header X-Admin-Token -- SET env var ADMIN_TRIGGER_TOKEN dulu di Cloud Run,
    kalau env var ini kosong endpoint ini otomatis nolak semua request
    (fail-closed, bukan malah kebuka bebas).
    """
    expected_token = os.getenv("ADMIN_TRIGGER_TOKEN")
    if not expected_token or request.headers.get("X-Admin-Token") != expected_token:
        return "Forbidden", 403

    from services.check_comment_service import run as run_check_comment
    _executor.submit(run_check_comment)
    logger.info("[Admin] check_comment_service manually triggered")
    return "Triggered", 202

@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        mode      = request.args.get("hub.mode")
        token     = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        if mode == "subscribe" and token == os.getenv("WEBHOOK_VERIFY_TOKEN", "your_token") and challenge:
            return challenge, 200
        return "Forbidden", 403

    try:
        data = request.get_json(silent=True)
        if not data or "entry" not in data:
            return "Invalid payload", 400

        m_hash = get_message_hash(data)
        if is_duplicate(m_hash):
            logger.info(f"[Webhook] Duplicate skipped: {m_hash[:8]}")
            return jsonify({"status": "duplicate"}), 200

        try:
            from core.extractor import extract_brand_id
            brand_id = extract_brand_id(data)
            logger.info(f"[Webhook Queue] Incoming request verified for brand: {brand_id}")
        except Exception as ext_err:
            brand_id = None
            logger.warning(f"[Webhook Queue Warning] Could not resolve brand_id from payload: {ext_err}")

        # Worker Orchestrator Thread
        def async_webhook_worker(payload, target_brand):
            try:
                if target_brand:
                    ensure_brand_data_ready(target_brand)
                
                from core.processor import process_event
                process_event(payload)
                
            except Exception as worker_err:
                logger.error(f"[ThreadPool Worker Error] Crash inside execution chain: {worker_err}", exc_info=True)

        # Submit ke Executor Pool (Non-blocking)
        future = _executor.submit(async_webhook_worker, data, brand_id)
        future.add_done_callback(lambda f: (
            logger.error(f"[ThreadPool Future] Thread exception: {f.exception()}", exc_info=f.exception()) 
            if f.exception() else None
        ))
        
        return "EVENT_RECEIVED", 200
    
    except Exception as e:
        logger.error(f"[Webhook Routing Fatal] Error: {e}")
        traceback.print_exc()
        return "Internal Error", 200

if __name__ == "__main__":
    # Hanya berjalan saat lokal testing (Gunicorn melewatkan blok ini)
    try:
        run_all_brand_sync()
    except Exception as e:
        logger.error(f"[Local Startup] Sync failed: {e}")
        
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False)
