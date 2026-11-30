import requests
import logging

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# ===============================
# SHARED RETRY SESSION (GET only)
# ===============================
# Sama pola dengan services/comment_service.py's _ig_session -- retry
# otomatis untuk 429 (rate limit) + 500/502/503/504 (transient server
# error) pada GET, dengan backoff pendek. SENGAJA TIDAK dipasang di
# reply_comment() (POST /replies) -- retry transport-level di situ
# berisiko kirim reply DOBEL kalau response-nya hilang padahal IG
# sudah terima request-nya (alasan yang sama kenapa comment_service.py
# juga tidak retry POST-nya).
_IG_RETRY = Retry(
    total=3, connect=3, read=2, backoff_factor=0.5,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
)
_ig_session = requests.Session()
_ig_session.mount("https://", HTTPAdapter(max_retries=_IG_RETRY))
_ig_session.mount("http://", HTTPAdapter(max_retries=_IG_RETRY))


def get_comments(media_id, access_token, after=None):
    """
    Ambil comment satu media, urut dari yang terbaru.
    `after` = cursor pagination dari response sebelumnya (opsional).
    """
    url = f"https://graph.instagram.com/v24.0/{media_id}/comments"

    params = {
        "fields": "id,text,username,from,timestamp,parent_id,replies.limit(1000){id,text,from,timestamp,parent_id}",
        "access_token": access_token,
        "limit": 50,
    }
    if after:
        params["after"] = after

    try:
        res = _ig_session.get(url, params=params, timeout=30)
        if res.status_code != 200:
            # NOTE: sebelumnya cuma di-log status code-nya doang di INFO,
            # jadi kalau ada kegagalan berulang, "cek log di atas untuk
            # status code-nya" gak pernah cukup buat tahu APA masalahnya
            # (token expired vs ig_user_id salah vs rate limit vs
            # permission) -- sekarang body respons IG (biasanya ada
            # error.message/error.code/error.error_subcode) ikut di-log
            # di level ERROR.
            logger.error(
                f"[IG] get_comments FAILED status={res.status_code} "
                f"media_id={media_id} body={res.text[:500]}"
            )
        else:
            logger.info(f"[IG] get_comments status={res.status_code} media_id={media_id}")
        return res.json()
    except Exception as e:
        logger.error(f"[IG] get_comments FAILED: {e}")
        return None


def get_media_list(ig_user_id, access_token, after=None):
    """
    Ambil daftar media (post) satu akun, urut dari yang terbaru.
    """
    url = f"https://graph.instagram.com/v24.0/{ig_user_id}/media"

    params = {
        "fields": "id,timestamp,permalink",
        "access_token": access_token,
        "limit": 50,
    }
    if after:
        params["after"] = after

    try:
        res = _ig_session.get(url, params=params, timeout=30)
        if res.status_code != 200:
            logger.error(
                f"[IG] get_media_list FAILED status={res.status_code} "
                f"ig_user_id={ig_user_id} body={res.text[:500]}"
            )
        else:
            logger.info(f"[IG] get_media_list status={res.status_code} ig_user_id={ig_user_id}")
        return res.json()
    except Exception as e:
        logger.error(f"[IG] get_media_list FAILED: {e}")
        return None


def reply_comment(comment_id, message, access_token):
    # POST -- TIDAK pakai _ig_session (lihat catatan di atas soal risiko
    # double-reply kalau retry transport-level dipasang di sini).
    url = f"https://graph.instagram.com/v24.0/{comment_id}/replies"

    payload = {
        "message": message,
        "access_token": access_token
    }

    try:
        res = requests.post(url, data=payload, timeout=5)
        if res.status_code != 200:
            logger.error(f"[IG] reply FAILED comment_id={comment_id} status={res.status_code} body={res.text[:500]}")
        else:
            logger.info(f"[IG] reply status={res.status_code}")

        return res.json()
    except Exception as e:
        logger.error(f"[IG] reply FAILED comment_id={comment_id}: {e}")
        return None