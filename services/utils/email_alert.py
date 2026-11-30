import logging
import os
import smtplib
import traceback

from datetime import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart


logger = logging.getLogger(__name__)

# Logger internal KHUSUS untuk debug handler ini sendiri.
# SENGAJA dipisah dari `logger` di atas dan TIDAK PERNAH di-attach
# ke EmailAlertHandler, supaya kalau handler ini gagal, log errornya
# tetap kelihatan tanpa risiko infinite loop (handler manggil dirinya sendiri).
_handler_debug_logger = logging.getLogger("email_alert_handler.internal")

# memisahkan logger saja TIDAK cukup. Logger ini tetap propagate ke root,
# sedangkan EmailAlertHandler dipasang DI root -- jadi setiap log dari sini balik
# lagi masuk emit() -> send_email_alert() -> log lagi. Satu ERROR bisnis berubah
# jadi 2 ERROR + 2 blok stack + 1 INFO cooldown (lihat traceback berulang
# emit() -> send_email_alert() -> _handler_debug_logger.error di log produksi).
# propagate=False memutus jalur itu; handler sendiri dipasang supaya output
# internal tetap kelihatan di stderr dengan format yang sama seperti log aplikasi.
_handler_debug_logger.propagate = False

if not _handler_debug_logger.handlers:
    _internal_stream_handler = logging.StreamHandler()
    _internal_stream_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)-7s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    _handler_debug_logger.addHandler(_internal_stream_handler)

# Ambil email config dari .env
EMAIL_SENDER = os.getenv("EMAIL_SENDER")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD")
EMAIL_RECEIVER = os.getenv("EMAIL_RECEIVER", "")

# Anti spam email untuk error yang sama
LAST_EMAIL_SENT = {}
EMAIL_COOLDOWN = 300  # 5 menit


def clean_text(text):
    if not text:
        return ""

    return (
        str(text)
        .replace("\u2060", "")
        .replace("\ufeff", "")
    )


# Support banyak email penerima
EMAIL_RECEIVER_LIST = [
    clean_text(x.strip())
    for x in EMAIL_RECEIVER.split(",")
    if x.strip()
]

# kelengkapan config dievaluasi SEKALI saat import -- EMAIL_SENDER/
# EMAIL_PASSWORD/EMAIL_RECEIVER juga dibaca sekali di level modul, jadi nilainya
# memang tidak berubah saat runtime. Tujuannya supaya "config tidak lengkap"
# cukup diwartakan SATU baris per proses, bukan diulang setiap kali ada ERROR
# di mana pun aplikasi. Sengaja WARNING, bukan ERROR: ini kondisi konfigurasi,
# bukan kegagalan runtime -- dan ERROR palsu bikin error-rate dashboard naik.
EMAIL_CONFIG_OK = bool(EMAIL_SENDER and EMAIL_PASSWORD and EMAIL_RECEIVER_LIST)

if not EMAIL_CONFIG_OK:
    _handler_debug_logger.warning(
        "[EmailAlertHandler] Email config tidak lengkap -- alert email "
        "DINONAKTIFKAN untuk proses ini | "
        f"EMAIL_SENDER_set={bool(EMAIL_SENDER)} | "
        f"EMAIL_PASSWORD_set={bool(EMAIL_PASSWORD)} | "
        f"EMAIL_RECEIVER_count={len(EMAIL_RECEIVER_LIST)}"
    )


def send_email_alert(subject: str, body: str):

    if not EMAIL_CONFIG_OK:
        # sengaja TIDAK log apa pun di sini. Versi lama memanggil
        # _handler_debug_logger.error(..., stack_info=True) pada SETIAP
        # panggilan, dan stack-nya selalu sama (jalur logging itu sendiri,
        # bukan lokasi masalah) -- murni sampah ~30 baris per satu ERROR.
        # Statusnya sudah diwartakan satu kali saat import di atas.
        return

    try:
        msg = MIMEMultipart()

        assert EMAIL_SENDER is not None, "EMAIL_SENDER belum di-set di .env / environment"
        assert EMAIL_PASSWORD is not None, "EMAIL_PASSWORD belum di-set di .env / environment"

        msg["From"] = EMAIL_SENDER
        msg["To"] = ", ".join(EMAIL_RECEIVER_LIST)
        msg["Subject"] = clean_text(subject)

        msg.attach(
            MIMEText(
                clean_text(body),
                "plain"
            )
        )

        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            assert EMAIL_SENDER is not None and EMAIL_PASSWORD is not None
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.sendmail(
                EMAIL_SENDER,
                EMAIL_RECEIVER_LIST,
                msg.as_string()
            )

        _handler_debug_logger.info(
            f"[EmailAlertHandler] Email alert berhasil dikirim ke {EMAIL_RECEIVER_LIST}"
        )

    except smtplib.SMTPAuthenticationError as e:
        _handler_debug_logger.error(
            f"[EmailAlertHandler] Gagal login SMTP (cek EMAIL_PASSWORD — "
            f"harus App Password 16 digit, bukan password akun biasa): {e}",
            exc_info=True
        )
    except (smtplib.SMTPException, OSError) as e:
        _handler_debug_logger.error(
            f"[EmailAlertHandler] Gagal kirim email (SMTP/koneksi — cek egress/firewall "
            f"port 587 ke smtp.gmail.com): {e}",
            exc_info=True
        )
    except Exception as e:
        _handler_debug_logger.error(
            f"[EmailAlertHandler] Gagal kirim email (unexpected): {e}",
            exc_info=True
        )


# =====================================================
# Custom Logger Handler (Otomatis kirim email kalau ada log)
# =====================================================
class EmailAlertHandler(logging.Handler):

    def emit(self, record):

        # kalau email memang tidak dikonfigurasi, keluar sedini mungkin.
        # Tanpa ini, handler tetap merakit subject + body panjang (belasan
        # getattr + f-string multi-baris) dan mengisi LAST_EMAIL_SENT untuk
        # sesuatu yang sudah pasti tidak terkirim -- dijalankan pada SETIAP
        # ERROR di seluruh aplikasi.
        if not EMAIL_CONFIG_OK:
            return

        error_field = getattr(record, "error", None)

        should_send_email = (
            record.levelno >= logging.ERROR
            or error_field is not None
        )

        if not should_send_email:
            return

        try:
            flow_group = getattr(record, "flow_group", None)

            if flow_group:
                message_key = clean_text(f"FLOW:{flow_group}")
            else:
                message_key = clean_text(
                    str(
                        error_field
                        or f"{record.levelname}:{record.getMessage()}"
                    )
                )

            current_time = datetime.now().timestamp()
            last_sent = LAST_EMAIL_SENT.get(message_key, 0)

            # Kalau masih dalam cooldown skip kirim email
            if (current_time - last_sent) < EMAIL_COOLDOWN:
                _handler_debug_logger.info(
                    f"[EmailAlertHandler] Skip kirim (cooldown aktif) | "
                    f"message_key={message_key} | "
                    f"sisa_cooldown={EMAIL_COOLDOWN - (current_time - last_sent):.0f}s"
                )
                return

            # Simpan waktu email terakhir
            LAST_EMAIL_SENT[message_key] = current_time

            # Subject email -- HARDCODE per repo (dev/prod 2 checkout
            # terpisah, bukan 1 kode yang beda env var saat runtime).
            # K_SERVICE tidak reliable: kosong total kalau dijalankan di
            # luar Cloud Run (misal testing lokal), jadi jangan dipakai lagi.
            _env_tag = "DEV"
            subject = (
                f"!!! [{_env_tag}][{record.levelname}] Instagram AutoResponse Alert !!!"
            )

            # Isi email
            body = f"""
Time:
{datetime.now()}

Level:
{record.levelname}

Module:
{record.name}

File:
{record.pathname}

Line:
{record.lineno}

Message:
{record.getMessage()}

Tracking ID:
{getattr(record, "tracking_id", None)}

Unique ID:
{getattr(record, "unique_id", None)}

Username:
{getattr(record, "username", None)}

Brand:
{getattr(record, "brand_id", None)}

Channel:
{getattr(record, "channel", None)}

Stage:
{getattr(record, "stage", None)}

Status:
{getattr(record, "status", None)}

Error Field:
{getattr(record, "error", None)}

Flow Group:
{getattr(record, "flow_group", None)}
"""

            # Tambahkan traceback kalau ada exception
            if record.exc_info:
                body += "\n\nTRACEBACK:\n"
                body += "".join(
                    traceback.format_exception(*record.exc_info)
                )

            # Kirim email
            send_email_alert(subject, body)

        except Exception as e:
            # DULU: except Exception: pass  ← ini yang bikin error di handler
            # ketelan total tanpa jejak. Sekarang di-log ke debug logger
            # terpisah (bukan `logger` biasa) supaya TIDAK infinite loop
            # kalau logger utama di-attach ke handler ini juga.
            _handler_debug_logger.error(
                f"[EmailAlertHandler] emit() gagal total: {e}",
                exc_info=True
            )