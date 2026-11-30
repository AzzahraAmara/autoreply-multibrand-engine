import os
import re
import difflib
import logging
import json

from core.config_loader import load_brand_config, load_account_mapping
from core.engine_wrapper import _get_gemini_client, GEMINI_MODEL_NAME

logger = logging.getLogger(__name__)

# ===============================
# PRODUCT DETECTION CONFIG
# ===============================
FUZZY_ALIAS_THRESHOLD = 0.80
FUZZY_MIN_WORD_LEN    = 5
ALIAS_MIN_LEN         = 6

# ===============================
# ALIAS STOPWORDS
# ===============================
_ALIAS_STOPWORDS = {
    "dia", "aku", "kamu", "kami", "kita", "saya", "anda", "mereka",
    "gue", "gw", "lo", "lu",
    "ada", "mau", "bisa", "beli", "cari", "tahu", "tau",
    "minum", "pakai", "pake", "coba", "suka", "makan",
    "dan", "atau", "yang", "ini", "itu", "juga", "sama",
    "tapi", "karena", "kalau", "kalo", "dari",
    "untuk", "buat", "dengan", "udah", "sudah",
    "apa", "siapa", "mana", "kapan", "kenapa", "gimana", "bagaimana",
}


# ===============================
# LLM CONTEXT CHECKER
# Sebelum fuzzy jalan, LLM diminta untuk menentukan apakah
# komentar mengandung sebutan produk atau bukan.
#
# LLM diberi daftar brand yang dikenal dari account_mapping
# supaya konteksnya relevan — tidak hardcode di sini.
#
# Return: True  → ada sebutan produk, lanjut ke fuzzy
#         False → tidak ada sebutan produk, skip fuzzy
# ===============================
def _llm_has_product_mention(comment_text: str, known_brands: list[str]) -> bool:
    """
    Tanya LLM apakah komentar mengandung sebutan produk/brand.
    Kalau LLM bilang tidak ada → fuzzy di-skip.
    Kalau LLM gagal / timeout → fallback ke fuzzy tetap jalan (safe default).
    """
    try:
        from google.genai import types as genai_types

        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            return True  # tidak ada LLM -> lanjut fuzzy sebagai safe default
        client = _get_gemini_client(api_key)

        brand_list = ", ".join(known_brands) if known_brands else "(tidak ada)"

        prompt = f"""Kamu adalah sistem deteksi produk untuk akun media sosial brand.

Daftar brand/produk yang dikenal: {brand_list}

Tugasmu: tentukan apakah komentar berikut menyebut atau merujuk ke salah satu brand/produk di atas (termasuk typo atau variasi penulisan).

PENTING:
- Nama tempat, venue, atau lokasi yang KEBETULAN mirip nama brand BUKAN sebutan produk
- Nama orang yang KEBETULAN mirip nama brand BUKAN sebutan produk
- Kata gaul / bahasa sehari-hari yang mirip nama brand BUKAN sebutan produk

Komentar: "{comment_text}"

Jawab HANYA dengan JSON berikut, tanpa penjelasan apapun:
{{"has_product_mention": true}} atau {{"has_product_mention": false}}"""

        response = client.models.generate_content(
            model=GEMINI_MODEL_NAME,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                temperature=0, max_output_tokens=50
            ),
        )

        raw = re.sub(
            r"^```json|```$", "", (response.text or "").strip(), flags=re.IGNORECASE
        ).strip()
        result = json.loads(raw)
        has_mention = bool(result.get("has_product_mention", True))

        logger.info(
            f"[LLM_CONTEXT] has_product_mention={has_mention} | "
            f"comment={comment_text[:150]}"
        )
        return has_mention

    except Exception:
        # Kalau LLM gagal, fallback: biarkan fuzzy tetap jalan
        logger.warning(
            f"[LLM_CONTEXT] LLM check failed — fallback to fuzzy | "
            f"comment={comment_text[:150]}"
        )
        return True


# ===============================
# ALIAS VALIDATION
# ===============================
def _validate_aliases(aliases_cfg: dict):
    for brand_id, alias_list in aliases_cfg.items():
        for alias in (alias_list or []):
            alias_norm = alias.lower().strip()
            if len(alias_norm) < ALIAS_MIN_LEN:
                logger.warning(
                    f"[ALIAS_VALIDATE] brand={brand_id} alias='{alias_norm}' "
                    f"terlalu pendek (< {ALIAS_MIN_LEN} chars) — rawan false positive"
                )
            if alias_norm in _ALIAS_STOPWORDS:
                logger.warning(
                    f"[ALIAS_VALIDATE] brand={brand_id} alias='{alias_norm}' "
                    f"adalah stopword umum bahasa Indonesia — sangat rawan false positive"
                )
            for part in alias_norm.split():
                if len(part) < 5:
                    logger.warning(
                        f"[ALIAS_VALIDATE] brand={brand_id} alias='{alias_norm}' "
                        f"mengandung token pendek '{part}' — rawan false positive setelah tokenisasi"
                    )


# ===============================
# BRAND HIERARCHY HELPERS
# ===============================
def _get_brand_hierarchy():
    mapping = load_account_mapping()
    return mapping.get("brand_hierarchy", {}) or {}


def _get_parent_of(brand_id: str):
    hierarchy = _get_brand_hierarchy()
    for parent, cfg in hierarchy.items():
        if brand_id in (cfg.get("children", []) or []):
            return parent
    return None


def _get_children_of(brand_id: str):
    hierarchy = _get_brand_hierarchy()
    return hierarchy.get(brand_id, {}).get("children", []) or []


def _should_redirect(current_brand_id: str, detected_brand_id: str) -> bool:
    if current_brand_id == detected_brand_id:
        return False

    if detected_brand_id in _get_children_of(current_brand_id):
        logger.info(
            f"[HIERARCHY] current={current_brand_id} is PARENT of "
            f"detected={detected_brand_id} -> no redirect"
        )
        return False

    current_parent  = _get_parent_of(current_brand_id)
    detected_parent = _get_parent_of(detected_brand_id)

    if current_parent == detected_brand_id:
        logger.info(
            f"[HIERARCHY] detected={detected_brand_id} is PARENT of "
            f"current={current_brand_id} -> no redirect"
        )
        return False

    if current_parent and detected_parent and current_parent == detected_parent:
        logger.info(f"[HIERARCHY] SIBLINGS under parent={current_parent} -> redirect")
        return True

    logger.info(
        f"[HIERARCHY] No relation between current={current_brand_id} "
        f"and detected={detected_brand_id} -> redirect"
    )
    return True


# ===============================
# TOKENIZE + WORD CANDIDATES
# ===============================
def _tokenize(text: str):
    return re.findall(r"[a-z0-9]+", text.lower())


def _get_word_candidates(text: str, min_len: int):
    tokens     = _tokenize(text)
    candidates = []

    for w in tokens:
        if len(w) >= min_len:
            candidates.append(w)

    for i in range(len(tokens) - 1):
        combined = tokens[i] + tokens[i + 1]
        if len(combined) >= min_len:
            candidates.append(combined)

    return candidates


def _exact_phrase_match(alias_norm: str, comment_lower: str) -> bool:
    pattern = rf"\b{re.escape(alias_norm)}\b"
    return bool(re.search(pattern, comment_lower))


# ===============================
# PRODUCT DETECTION
# ===============================
def _resolve_product_handle(detected_brand_id: str):
    mapping = load_account_mapping()
    handles = mapping.get("handles", {}) or {}
    return handles.get(detected_brand_id)


def _is_brand_in_mapping(brand_id: str) -> bool:
    try:
        mapping = load_account_mapping()
        handles = mapping.get("handles", {}) or {}
        return brand_id in handles
    except Exception:
        logger.exception(f"[ProductDetect] Failed to load account_mapping for brand check")
        return False


def _detect_brand_by_alias_fuzzy(comment_text: str, current_brand_id: str):
    mapping     = load_account_mapping()
    handles     = mapping.get("handles", {}) or {}
    aliases_cfg = mapping.get("aliases", {}) or {}

    _validate_aliases(aliases_cfg)

    candidate_brands = set(handles.keys())
    candidate_brands.add(current_brand_id)

    word_candidates = _get_word_candidates(comment_text, FUZZY_MIN_WORD_LEN)
    if not word_candidates:
        return None, 0.0

    comment_lower = comment_text.lower()

    # ── LLM Context Check: tanya LLM dulu sebelum fuzzy jalan ────────────
    # LLM diberi daftar brand yang dikenal dari mapping (tidak hardcode).
    # Kalau LLM bilang tidak ada sebutan produk → skip fuzzy langsung.
    # Kalau LLM gagal → fallback, fuzzy tetap jalan.
    known_brands = list(handles.keys())
    if not _llm_has_product_mention(comment_text, known_brands):
        logger.info(
            f"[ALIAS_DETECT] LLM: no product mention — skip fuzzy | "
            f"comment={comment_text[:150]}"
        )
        return None, 0.0

    # ── Layer 0: exact match ───────────────────────────────────────────────
    for cand_brand_id in candidate_brands:
        alias_list = aliases_cfg.get(cand_brand_id) or [cand_brand_id.replace("_", " ")]
        for alias in alias_list:
            alias_norm = alias.lower().strip()

            if len(alias_norm) < ALIAS_MIN_LEN:
                continue
            if alias_norm in _ALIAS_STOPWORDS:
                continue
            if _exact_phrase_match(alias_norm, comment_lower):
                logger.info(
                    f"[ALIAS_DETECT] exact_match='{alias_norm}' -> brand={cand_brand_id}"
                )
                return cand_brand_id, 1.0

    # ── Layer 1: fuzzy ────────────────────────────────────────────────────
    best_brand = None
    best_ratio = 0.0

    for cand_brand_id in candidate_brands:
        alias_list = aliases_cfg.get(cand_brand_id) or [cand_brand_id.replace("_", " ")]
        for alias in alias_list:
            alias_norm = alias.lower().strip()

            if len(alias_norm) < ALIAS_MIN_LEN:
                continue
            if alias_norm in _ALIAS_STOPWORDS:
                continue

            alias_candidates = _get_word_candidates(alias_norm, FUZZY_MIN_WORD_LEN)
            if not alias_candidates:
                alias_candidates = [alias_norm.replace(" ", "")]

            for alias_word in alias_candidates:
                if len(alias_word) < FUZZY_MIN_WORD_LEN:
                    continue
                for word in word_candidates:
                    ratio = difflib.SequenceMatcher(None, word, alias_word).ratio()

                    # Confidence penalty untuk token pendek
                    if len(alias_word) < 5:
                        ratio = ratio * 0.85

                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_brand = cand_brand_id

    if best_brand is None or best_ratio < FUZZY_ALIAS_THRESHOLD:
        logger.info(
            f"[ALIAS_DETECT] No confident alias match "
            f"(best={best_brand} ratio={best_ratio:.3f}) -> own product"
        )
        return None, best_ratio

    logger.info(
        f"[ALIAS_DETECT] fuzzy_match={best_brand} | ratio={best_ratio:.3f} | "
        f"comment={comment_text[:150]}"
    )
    return best_brand, best_ratio


def _detect_complaint_product(comment_text: str, current_brand_id: str):
    """
    Deteksi produk yang dikeluhkan — HANYA via alias + fuzzy (Layer 1).
    Tidak ada RAG fallback.

    Return: (detected_brand_id, confidence, is_other_product, via_explicit)

    via_explicit=True  → merek disebut eksplisit (alias/fuzzy hit)
    via_explicit=False → tidak ada merek disebut, own product
    """
    alias_brand, alias_ratio = _detect_brand_by_alias_fuzzy(comment_text, current_brand_id)

    if alias_brand is not None:
        should_redir = _should_redirect(current_brand_id, alias_brand)
        logger.info(
            f"[PRODUCT_DETECT] via=alias_fuzzy | best_match={alias_brand} | "
            f"ratio={alias_ratio:.3f} | current={current_brand_id} | "
            f"should_redirect={should_redir}"
        )
        return alias_brand, alias_ratio, should_redir, True

    logger.info(
        f"[PRODUCT_DETECT] No explicit brand mention -> own product ({current_brand_id})"
    )
    return current_brand_id, 0.0, False, False


def _get_health_phrase(brand_id: str, greet: str) -> str:
    try:
        brand_config = load_brand_config(brand_id) or {}
        db_meta      = brand_config.get("metadata", {}) or {}
    except Exception:
        logger.warning(f"[ProductDetect] Failed to load brand_config for brand={brand_id}", exc_info=True)
        db_meta = {}

    display_name = db_meta.get("display_name") or brand_id.replace("_", " ").title()
    is_baby      = bool(db_meta.get("is_baby_product", False))
    target       = "Si Kecil" if is_baby else greet
    return f"produk {display_name} dan kesehatan {target}"
