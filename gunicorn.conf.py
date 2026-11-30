import os

# ─────────────────────────────────────────────────────────────────
# PORT: ikuti apa yang di-set Cloud Run via --port di Jenkins
# Default 5000 sesuai command deploy Jenkins (--port 5000)
# ─────────────────────────────────────────────────────────────────
bind     = f"0.0.0.0:{os.getenv('PORT', '5000')}"
workers  = 1
threads  = 1

# ─────────────────────────────────────────────────────────────────
# TIMEOUT
# timeout=0 artinya TIDAK ADA timeout untuk worker.
# Ini penting karena:
#   - prewarm per brand bisa 4-5 menit
#   - Gunicorn default timeout=30s akan kill worker yang sedang prewarm
# graceful_timeout=30 tetap ada untuk shutdown bersih saat SIGTERM
# ─────────────────────────────────────────────────────────────────
timeout          = 0
boot_timeout     = 600
graceful_timeout = 30
keepalive        = 5

worker_class = "sync"

# Logging ke stdout untuk Cloud Run Logging
accesslog         = "-"
errorlog          = "-"
loglevel          = "info"
access_log_format = '%(t)s | %(s)s | %(D)sµs | %(m)s %(U)s%(q)s'

# ─────────────────────────────────────────────────────────────────
# preload_app=False: WAJIB
# Jika True → _initialize_app() jalan di master process sebelum fork
# → Chroma SQLite file descriptor rusak setelah fork ke worker
# ─────────────────────────────────────────────────────────────────
preload_app = False

def on_starting(server):
    server.log.info(
        f"[Gunicorn] Starting | workers={workers} | "
        f"threads={threads} | bind={bind} | timeout={timeout}"
    )

def post_fork(server, worker):
    """
    Dipanggil Gunicorn tepat setelah worker lahir.
    Kita paksa melakukan sinkronisasi database secara BLOCKING di sini.
    Port baru akan melayani traffic setelah file di disk dijamin 100% aman terisi.
    """
    server.log.info(f"[Gunicorn] Worker {worker.pid} booted. Starting mandatory initial sync...")
    try:
        from app import run_all_brand_sync
        run_all_brand_sync()
        server.log.info("[Gunicorn] Initial sync completed successfully. Worker is now ready to receive payloads.")
    except Exception as e:
        server.log.error(f"[Gunicorn Fatal] Initial startup sync failed: {e}")

def worker_exit(server, worker):
    try:
        from app import _executor
        _executor.shutdown(wait=False, cancel_futures=True)
    except Exception as e:
        server.log.warning(f"[Gunicorn] Executor shutdown error: {e}")