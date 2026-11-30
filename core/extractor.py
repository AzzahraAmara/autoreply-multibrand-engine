import requests
import logging
import os
import yaml

logger = logging.getLogger(__name__)

def extract_text(entry, label, access_token):
    """
    Mengambil teks bersih khusus untuk Komentar Instagram.
    Jalur DM dinonaktifkan terlebih dahulu
    """
    text = ""
    caption = ""
    username = ""

    try:
        # ======================================================
        # JALUR KOMENTAR (Instagram Comment) - PRIORITAS UTAMA
        # ======================================================
        if label == "comment":
            changes = entry.get("changes", [{}])[0]
            value = changes.get("value", {})
            
            text = value.get("text", "").strip()
            username = value.get("from", {}).get("username", "Customer")
            media_id = value.get("media", {}).get("id")

            if media_id:
                url = f"https://graph.instagram.com/{media_id}"
                params = {"fields": "caption", "access_token": access_token}
                try:
                    resp = requests.get(url, params=params, timeout=5)
                    if resp.status_code == 200:
                        caption = resp.json().get("caption", "")
                except Exception as e:
                    logger.warning(f"[extractor] Failed to get caption for media {media_id}: {e}")

        else:
            text = "[NON_COMMENT_EVENT]"
            username = "Customer"

    except Exception as e:
        logger.error(f"[extractor] General Failure: {e}")

    return text, caption, username


# ======================================================
# 🔥 FUNGSI BARU: EKSTRAKSI BRAND ID SECARA DINAMIS
# ======================================================

def extract_brand_id(data):
    """
    Mengekstrak Instagram Business Account ID dari payload webhook Meta,
    kemudian mencocokkannya dengan configs/account_mapping.yaml berdasarkan key 'accounts'.
    """
    try:
        if not data or "entry" not in data:
            return None

        entry = data.get("entry", [{}])[0]
        # Ambil IG Business Account ID dari root entry webhook
        ig_account_id = entry.get("id")

        if not ig_account_id:
            logger.warning("[extractor] Meta ID not found in webhook root entry.")
            return None

        # Load file account_mapping.yaml
        mapping_path = os.path.join(os.getcwd(), "configs", "account_mapping.yaml")
        if not os.path.exists(mapping_path):
            logger.error(f"[extractor] Configuration file missing: {mapping_path}")
            return None

        with open(mapping_path, "r", encoding="utf-8") as f:
            config_data = yaml.safe_load(f)

        # Ambil dictionary di bawah key 'accounts'
        accounts = config_data.get("accounts", {})
        
        # Account ID menjadi key dan profile ID menjadi value.
        brand_name = accounts.get(str(ig_account_id).strip())

        if brand_name:
            return brand_name

        logger.warning(f"[extractor] IG Account ID '{ig_account_id}' is not registered under 'accounts' in account_mapping.yaml.")
        return None

    except Exception as e:
        logger.error(f"[extractor] Failed to extract brand_id: {e}", exc_info=True)
        return None