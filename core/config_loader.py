import yaml
import os
import logging
from functools import lru_cache

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAPPING_PATH = os.path.join(BASE_DIR, "configs", "account_mapping.yaml")

def resolve_path(relative_path):
    """Mengonversi path relatif menjadi absolut dengan proteksi tambahan."""
    if not relative_path:
        return None
    
    # Bersihkan path dari spasi atau karakter baris baru yang mungkin terselip di YAML
    relative_path = relative_path.strip()
    
    if os.path.isabs(relative_path):
        return relative_path
    
    # Gunakan BASE_DIR yang sudah didefinisikan di atas
    full_path = os.path.join(BASE_DIR, relative_path)
    
    # Normalisasi path (mengubah / atau \ sesuai OS, dan menghilangkan ../)
    return os.path.normpath(full_path)

# ===============================
# 1. TAMBAHKAN FUNGSI CLEAR CACHE
# ===============================
def clear_config_caches():
    """Panggil fungsi ini saat scheduler berjalan agar data baru terbaca"""
    load_brand_config.cache_clear()
    load_account_mapping.cache_clear()
    logger.info("[config_loader] All caches cleared for sync.")

# ===============================
# LOAD BRAND CONFIG (CACHED)
# ===============================
@lru_cache(maxsize=50)
def load_brand_config(brand_id):
    """
    Memuat file config.yaml milik brand tertentu.
    Hasilnya di-cache agar performa cepat.
    """
    if not brand_id:
        return None # Lebih aman return None daripada raise error

    path = os.path.join(BASE_DIR, "brands", brand_id, "config.yaml")

    if not os.path.exists(path):
        logger.warning(f"[config_loader] Config missing for {brand_id}.")
        return None

    try:
        with open(path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
            return config
    except Exception as e:
        logger.error(f"[config_loader] Error reading config for {brand_id}: {e}")
        return None

# ===============================
# GREETING PREFIX (PER BRAND)
# ===============================
DEFAULT_GREETING_PREFIX = "Dear"

def get_greeting_prefix(brand_id):
    """
    Kata pembuka sapaan per brand, dibaca dari config.yaml:

        metadata:
          greeting_prefix: "Hai"

    Default "Dear" kalau key tidak ada / config brand tidak ketemu, jadi brand
    yang belum diatur tetap memakai sapaan lama.
    """
    config = load_brand_config(brand_id) or {}
    meta = config.get("metadata") or {}
    prefix = str(meta.get("greeting_prefix") or "").strip()
    return prefix or DEFAULT_GREETING_PREFIX

# ===============================
# LOAD PROMPT TEXT (HELPER)
# ===============================
def load_prompt_text(brand_id, filename):
    """
    Fungsi pembantu untuk memuat isi file .txt dari folder prompts brand.
    """
    if not brand_id:
        return ""
    
    path = os.path.join(BASE_DIR, "brands", brand_id, "prompts", filename)
    
    # Langsung cek keberadaan file brand spesifik
    if not os.path.exists(path):
        return "" 
    
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""

# ===============================
# LOAD ACCOUNT MAPPING (CACHED)
# ===============================
@lru_cache(maxsize=1)
def load_account_mapping():
    """Memuat pemetaan IG Account ID ke Brand ID"""
    if not os.path.exists(MAPPING_PATH):
        logger.error(f"[config_loader] account_mapping.yaml not found!")
        return {"accounts": {}}

    try:
        with open(MAPPING_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
            return data if data else {"accounts": {}}
    except Exception as e:
        logger.error(f"[config_loader] Error mapping file: {e}")
        return {"accounts": {}}

# ===============================
# GET BRAND FROM IG ACCOUNT
# ===============================
def get_brand_from_account(ig_account_id):
    """
    Mencari brand_id berdasarkan IG Account ID dari webhook payload.
    """
    data = load_account_mapping()
    mapping = data.get("accounts", {})
    brand_id = mapping.get(str(ig_account_id))
    if brand_id:
        return brand_id.lower()
    return None