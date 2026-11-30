import logging
from core.config_loader import load_brand_config
from services.database_service import count_socmed_questions

logger = logging.getLogger(__name__)

DEFAULT_LIMIT_RULE = {"type": "unlimited"}


def _get_limit_rule(brand_id):
    config = load_brand_config(brand_id) or {}
    rule = config.get("limits") or DEFAULT_LIMIT_RULE
    if not isinstance(rule, dict):
        logger.warning("[limiter] Invalid limit configuration for %s", brand_id)
        return DEFAULT_LIMIT_RULE
    return rule

def check_limit(brand_id, post_link):
    rule = _get_limit_rule(brand_id.lower())
    limit_type = rule.get("type")

    if limit_type == "unlimited":
        return True

    conn = None
    try:
        if limit_type == "per_post":
            count = count_socmed_questions(brand_id.upper(), post_link=post_link)

        elif limit_type == "per_day":
            count = count_socmed_questions(brand_id.upper(), current_day_only=True)
        else:
            logger.warning("[limiter] Unknown limit type for %s: %s", brand_id, limit_type)
            return True
        limit = rule.get("limit")
        if not isinstance(limit, int) or limit < 0:
            logger.warning("[limiter] Invalid limit value for %s: %s", brand_id, limit)
            return True
        logger.info(f"[limiter] {brand_id} current count: {count}/{limit}")

        return count < limit

    except Exception as e:
        logger.error(f"[limiter] ERROR: brand={brand_id} post_link={post_link}: {e}")
        return True # Fail-safe: Jika DB mati, bot tetap balas (prioritas ke user)
