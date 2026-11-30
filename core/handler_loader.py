import importlib
import logging

logger = logging.getLogger(__name__)

_handler_cache = {}

def clear_handler_cache():
    global _handler_cache
    _handler_cache = {}
    logger.info("[handler_loader] Handler cache cleared.")

def get_brand_handler(brand_id, handler_type):
    """
    Mencari fungsi handler khusus di dalam folder brand.
    Contoh: brands.brand_5.handlers.comment
    """
    global _handler_cache # Pastikan gunakan global di sini juga untuk read/write
    
    key = f"{brand_id}.{handler_type}"

    if key in _handler_cache:
        return _handler_cache[key]

    try:
        # Mencoba mencari handler spesifik brand
        module_path = f"brands.{brand_id}.handlers.{handler_type}"
        # Importlib akan memuat module secara dinamis
        module = importlib.import_module(module_path)

        handler = getattr(module, "handle")
        _handler_cache[key] = handler
        return handler

    except (ImportError, AttributeError):
        # Jika brand tidak punya handler khusus, return None 
        # Agar processor.py tahu dia harus pakai Service General
        return None
    except Exception as e:
        logger.warning(f"[handler_loader] Unexpected error loading {brand_id} {handler_type}: {e}")
        return None