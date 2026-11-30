import json
import logging
import importlib
import os
import time
import re
import threading
from typing import cast
import google.genai as genai
from google.genai import types as genai_types
from core.extractor import extract_text
from core.config_loader import load_brand_config
from core.classifier_rules import (UNIVERSAL_CLASSIFIER_RULES, analyze_post_cta, build_cta_compliance_block,)
from core.prompt_cache_service import get_cached_content_name

logger = logging.getLogger(__name__)

# ===============================
# GEMINI CLIENT SINGLETON
# ---------------------------------------------------------------
# satu client per api_key, disimpan di dict, dibuat sekali.
# RLock melindungi inisialisasi dari race condition saat banyak
# thread pertama kali masuk bersamaan dengan api_key yang sama.
# ===============================
_gemini_clients      = {}
_gemini_clients_lock = threading.RLock()

def _get_gemini_client(api_key: str) -> genai.Client:
    if api_key not in _gemini_clients:
        with _gemini_clients_lock:
            if api_key not in _gemini_clients:
                _gemini_clients[api_key] = genai.Client(api_key=api_key)
                logger.info("[GEMINI] New client created and cached.")
    return _gemini_clients[api_key]


# ===============================
# CALL GEMINI WITH RETRY
# ---------------------------------------------------------------
# retry murni dengan batas tegas (max_retry).
# Jika semua retry habis → raise RuntimeError → caller dapat
# sinyal jelas bahwa Gemini tidak tersedia saat ini.
#
# Timeline backoff (tanpa jitter):
#   attempt 0 →  1s
#   attempt 1 →  2s
#   attempt 2 →  4s
#   attempt 3 →  8s
#   attempt 4 → 16s
#   attempt 5 → 32s  (total tunggu ~63s untuk 6 retry)
# ===============================
# Model dipakai konsisten di sini DAN saat bikin cache
# cache Gemini di-scope per model, jadi nama model WAJIB sama persis.
GEMINI_MODEL_NAME = "gemini-3.1-flash-lite"

# ===============================
# TIMEOUT PER ATTEMPT -----------------------------------
GEMINI_CALL_TIMEOUT_MS = int(os.getenv("GEMINI_CALL_TIMEOUT_MS", "60000"))

# ===============================
# [EFISIENSI FASE 1] BATAS RETRY, BLOCKED-CHECK, THINKING MINIMAL
# ---------------------------------------------------------------
# GEMINI_MAX_RETRY       : batas ATAS jumlah attempt per call (berlaku walau
#                          caller mengirim max_retry lebih besar, mis. guard=5).
# CLASSIFY_PARSE_RETRY   : batas loop parse-ulang JSON classify (dulu 3).
# GEMINI_THINKING_LEVEL_CLASSIFY : level thinking untuk stage klasifikasi.
#                          Kosongkan ("") untuk mematikan fitur ini.
# GEMINI_THINKING_MINIMAL_STAGES : daftar stage (pisah koma) yang dikenai.
# ===============================
GEMINI_MAX_RETRY_CAP = max(1, int(os.getenv("GEMINI_MAX_RETRY", "2")))
CLASSIFY_PARSE_RETRY = max(1, int(os.getenv("CLASSIFY_PARSE_RETRY", "2")))

_BLOCKED_FINISH_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}
MAX_BLOCKED_RETRIES = 1


def _is_blocked_response(response):
    """Sama dengan versi di comment_service/fallback_service: response yang
    diblok Gemini hampir pasti diblok lagi dengan prompt yang sama."""
    try:
        pf = getattr(response, "prompt_feedback", None)
        if pf is not None and getattr(pf, "block_reason", None):
            return True
        for cand in (getattr(response, "candidates", None) or []):
            fr = getattr(cand, "finish_reason", None)
            name = getattr(fr, "name", None) or str(fr or "")
            if name.split(".")[-1] in _BLOCKED_FINISH_REASONS:
                return True
    except Exception:
        return False
    return False


THINKING_LEVEL_CLASSIFY = os.getenv("GEMINI_THINKING_LEVEL_CLASSIFY", "minimal").strip().lower()
THINKING_MINIMAL_STAGES = {
    s.strip() for s in os.getenv(
        "GEMINI_THINKING_MINIMAL_STAGES",
        "guard,classify,classify+guard,cta,compliance_check,compliance_check_retry,"
        "kms_extract,kms_replacement,complaint_channel_detect",
    ).split(",") if s.strip()
}
# List 1 elemen supaya bisa dimutasi dari modul lain (comment_service).
# Jadi True otomatis kalau API menolak thinking_config (self-healing), supaya
# salah nama level TIDAK membuat semua call gagal.
_THINKING_DISABLED = [False]


def build_thinking_config(stage):
    """ThinkingConfig minimal untuk stage klasifikasi, atau None."""
    if _THINKING_DISABLED[0] or not THINKING_LEVEL_CLASSIFY or not stage:
        return None
    if stage not in THINKING_MINIMAL_STAGES:
        return None
    try:
        # SDK mendeklarasikan enum, sedangkan level berasal dari env var.
        # API tetap memvalidasi nilainya dan fallback di bawah tetap aktif.
        return genai_types.ThinkingConfig(
            thinking_level=cast(genai_types.ThinkingLevel, THINKING_LEVEL_CLASSIFY)
        )
    except Exception:
        try:
            return genai_types.ThinkingConfig(thinking_budget=0)
        except Exception:
            return None


def disable_thinking_config(reason: object = ""):
    if not _THINKING_DISABLED[0]:
        _THINKING_DISABLED[0] = True
        logger.warning(
            f"[GEMINI] thinking_config ditolak API -> dimatikan untuk sisa proses. "
            f"Cek GEMINI_THINKING_LEVEL_CLASSIFY / versi SDK. detail={str(reason)[:200]}"
        )

# ===============================
# [EFISIENSI] PEMANGKAS TAKSONOMI "SUBCATEGORY DETAIL"
# ---------------------------------------------------------------
# Prompt classifier per brand memuat daftar SUBCATEGORY DETAIL (ratusan label, ±70% isi
# prompt classify). Untuk satu komentar hanya segelintir label yang relevan. Fungsi di bawah
# (murni kode, TANPA API call) memangkas daftar itu saat runtime:
#   - label yang juga ada di daftar CATEGORY/SUBCATEGORY selalu dipertahankan (label generik
#     seperti SAY HELLO, SHARING, KEUNGGULAN PRODUK),
#   - ditambah label yang kata-katanya cocok dengan komentar/caption (toleran typo), maks
#     CLASSIFIER_DETAIL_MAX_KEEP,
#   - duplikat huruf besar/kecil/spasi dibuang (hasil akhir memang di-upper-case).
# Detail yang dikembalikan model tapi tidak ada di daftar penuh dipetakan ke label terdekat.
# CLASSIFIER_DETAIL_SHORTLIST:
#   off    : perilaku lama (daftar penuh).
#   shadow : prompt TIDAK berubah; hanya log [TAXONOMY_SHADOW] apakah detail pilihan
#            model akan ikut dalam daftar pangkas -> ukur tingkat "kena" sebelum "on".
#   on     : (DEFAULT) kirim daftar pangkas.
# Brand yang format promptnya tidak memuat judul "SUBCATEGORY DETAIL" otomatis tidak diubah.
# ===============================
CLASSIFIER_DETAIL_SHORTLIST = os.getenv("CLASSIFIER_DETAIL_SHORTLIST", "on").strip().lower()
CLASSIFIER_DETAIL_MAX_KEEP = max(10, int(os.getenv("CLASSIFIER_DETAIL_MAX_KEEP", "80")))
CLASSIFIER_DETAIL_FUZZY_CUTOFF = float(os.getenv("CLASSIFIER_DETAIL_FUZZY_CUTOFF", "0.86"))
# Daftar SUBCATEGORY ikut dipangkas (label yang juga ada di CATEGORY, label generik yang ikut di
# daftar detail, label yang katanya cocok dengan komentar). 0 -> subcategory dikirim penuh.
CLASSIFIER_SUB_SHORTLIST = os.getenv("CLASSIFIER_SUB_SHORTLIST", "1") != "0"
CLASSIFIER_SUB_MAX_KEEP = max(5, int(os.getenv("CLASSIFIER_SUB_MAX_KEEP", "40")))
CLASSIFIER_DETAIL_ALWAYS_KEEP = [
    s.strip() for s in os.getenv("CLASSIFIER_DETAIL_ALWAYS_KEEP", "").split(",") if s.strip()
]

_TAX_DETAIL_RE = re.compile(r"(\U0001F5C2\s*SUBCATEGORY DETAIL[^\n]*\n)(.*?)(\n\s*\n\s*DATA INPUT)", re.S)
_TAX_SUB_RE = re.compile(r"\U0001F5C2\s*SUBCATEGORY \([^\n]*\n(.*?)\U0001F5C2\s*SUBCATEGORY DETAIL", re.S)
_TAX_CAT_RE = re.compile(r"\U0001F5C2\s*CATEGORY[^\n]*\n(.*?)\U0001F5C2\s*SUBCATEGORY \(", re.S)
_TAX_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TAX_STOP = {
    "yang", "dan", "untuk", "saya", "aku", "bisa", "apa", "ini", "itu", "dengan", "dari", "kak", "min",
    "mau", "boleh", "ada", "tidak", "gak", "nggak", "ga", "yg", "dg", "tdk", "krn", "atau", "pada",
    "saat", "sudah", "belum", "kapan", "bagaimana", "gimana", "dong", "deh", "sih", "kok", "nya",
}


def _tax_norm(s):
    return re.sub(r"\s+", " ", str(s).replace("\\u003c", "<").replace("\\u003e", ">")).strip().upper()


def _tax_split_labels(body):
    """Pisah label di koma/baris baru, kecuali koma di dalam tanda kurung."""
    out, buf, depth = [], [], 0
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if (ch == "," and depth == 0) or ch == "\n":
            lab = "".join(buf).strip()
            if lab:
                out.append(lab)
            buf = []
        else:
            buf.append(ch)
    lab = "".join(buf).strip()
    if lab:
        out.append(lab)
    return out


def _tax_tokens(text):
    return [t for t in _TAX_TOKEN_RE.findall(str(text or "").lower()) if len(t) >= 3 and t not in _TAX_STOP]


def _shortlist_taxonomy_detail(prompt_text, comment_text, caption):
    """
    Return (prompt_baru, info) atau (prompt_text, None) kalau bagian SUBCATEGORY DETAIL tidak
    ditemukan. info = {"full": [label norm unik], "kept": set(label norm), "n_full", "n_kept"}.
    """
    import difflib, math
    m = _TAX_DETAIL_RE.search(prompt_text or "")
    if not m:
        return prompt_text, None
    header, body, tail = m.group(1), m.group(2), m.group(3)

    # dedup tanpa kehilangan info: kunci = huruf besar + spasi dirapikan
    seen, full_pairs = set(), []
    for lab in _tax_split_labels(body):
        key = _tax_norm(lab)
        if key and key not in seen:
            seen.add(key)
            full_pairs.append((key, lab.strip()))
    full_keys = [k for k, _ in full_pairs]
    if len(full_keys) < 30:  # daftar kecil: tidak ada gunanya dipangkas
        return prompt_text, None

    generic = set()
    for rx in (_TAX_SUB_RE, _TAX_CAT_RE):
        mm = rx.search(prompt_text)
        if mm:
            generic.update(_tax_norm(x) for x in _tax_split_labels(mm.group(1)))
    generic.update(_tax_norm(x) for x in CLASSIFIER_DETAIL_ALWAYS_KEEP)

    q_tokens = set(_tax_tokens(f"{comment_text} {caption}"))
    df = {}
    label_tokens = {}
    for k in full_keys:
        toks = set(_tax_tokens(k))
        label_tokens[k] = toks
        for t in toks:
            df[t] = df.get(t, 0) + 1
    n = len(full_keys)
    idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}
    vocab = sorted(df)
    matched = {}
    for qt in q_tokens:
        if qt in df:
            matched[qt] = qt
        elif len(qt) >= 5:
            close = difflib.get_close_matches(qt, vocab, n=1, cutoff=CLASSIFIER_DETAIL_FUZZY_CUTOFF)
            if close:
                matched[qt] = close[0]
            else:
                # imbuhan (mis. "berhadiah" -> "hadiah", "pemenangnya" -> "pemenang")
                inner = [v for v in vocab if len(v) >= 5 and v in qt]
                if inner:
                    matched[qt] = max(inner, key=len)
    hit_tokens = set(matched.values())

    scored = []
    for i, k in enumerate(full_keys):
        s = sum(idf[t] for t in label_tokens[k] if t in hit_tokens)
        if s > 0 and k not in generic:
            scored.append((-s, i, k))
    scored.sort()
    kept = {k for k in full_keys if k in generic}
    kept.update(k for _, _, k in scored[:CLASSIFIER_DETAIL_MAX_KEEP])

    kept_labels = [lab for k, lab in full_pairs if k in kept]
    new_body = ", ".join(kept_labels)
    new_prompt = (
        prompt_text[:m.start()] + header
        + "(daftar diringkas sesuai konteks komentar; pilih yang paling sesuai dari daftar ini)\n"
        + new_body + tail + prompt_text[m.end():]
    )
    sub_full, sub_kept = [], set()
    ms = _TAX_SUB_RE.search(new_prompt) if CLASSIFIER_SUB_SHORTLIST else None
    if ms:
        cat_keys = set()
        mc = _TAX_CAT_RE.search(new_prompt)
        if mc:
            cat_keys = {_tax_norm(x) for x in _tax_split_labels(mc.group(1))}
        seen_s, sub_pairs = set(), []
        for lab in _tax_split_labels(ms.group(1)):
            key = _tax_norm(lab)
            if key and key not in seen_s:
                seen_s.add(key)
                sub_pairs.append((key, lab.strip()))
        sub_full = [k for k, _ in sub_pairs]
        always = {_tax_norm(x) for x in CLASSIFIER_DETAIL_ALWAYS_KEEP}
        sub_kept = {k for k in sub_full if k in cat_keys or k in kept or k in always}
        sub_scored = []
        for i, k in enumerate(sub_full):
            if k in sub_kept:
                continue
            toks = set(_tax_tokens(k))
            s = sum(idf.get(t, 1.0) for t in toks if t in hit_tokens or t in q_tokens)
            if s > 0:
                sub_scored.append((-s, i, k))
        sub_scored.sort()
        sub_kept.update(k for _, _, k in sub_scored[:CLASSIFIER_SUB_MAX_KEEP])
        if len(sub_kept) < len(sub_full):
            body_s = ", ".join(lab for k, lab in sub_pairs if k in sub_kept) + "\n\n"
            new_prompt = new_prompt[:ms.start(1)] + body_s + new_prompt[ms.end(1):]
    return new_prompt, {"full": full_keys, "kept": kept, "n_full": len(full_keys), "n_kept": len(kept),
                        "sub_full": sub_full, "sub_kept": sub_kept,
                        "chars_before": len(prompt_text), "chars_after": len(new_prompt)}


def _tax_postmap_sub(sub_raw, info, mode):
    """Subcategory dari model -> label terdekat di daftar penuh bila tidak persis ada (mode on)."""
    sub = str(sub_raw or "GENERAL").strip().upper()
    if not info or mode != "on" or not info.get("sub_full"):
        return sub
    key = _tax_norm(sub)
    if key in set(info["sub_full"]) or key in ("GENERAL", ""):
        return sub
    import difflib
    close = difflib.get_close_matches(key, info["sub_full"], n=1, cutoff=0.7)
    if close:
        logger.info(f"[TAXONOMY_SHORTLIST] subcategory '{sub}' dipetakan ke '{close[0]}'")
        return close[0]
    return sub


def _tax_postmap(detail_raw, info, mode):
    """Detail dari model -> label terdekat di daftar penuh bila tidak persis ada (hanya mode on)."""
    detail = str(detail_raw or "GENERAL").strip().upper()
    if not info or mode != "on":
        return detail
    key = _tax_norm(detail)
    if key in set(info["full"]) or key in ("GENERAL", ""):
        return detail
    import difflib
    close = difflib.get_close_matches(key, info["full"], n=1, cutoff=0.7)
    if close:
        logger.info(f"[TAXONOMY_SHORTLIST] detail '{detail}' dipetakan ke '{close[0]}'")
        return close[0]
    return detail


def _usage_dict(response, comment_id, stage, context_label, use_cache):
    usage = getattr(response, "usage_metadata", None)
    prompt_tokens = getattr(usage, "prompt_token_count", None)
    cached_tokens = getattr(usage, "cached_content_token_count", None)
    return {
        "comment_id": comment_id,
        "stage": stage,
        "context_label": context_label,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "non_cached_tokens": (
            prompt_tokens - cached_tokens
            if isinstance(prompt_tokens, int) and isinstance(cached_tokens, int) else None
        ),
        "output_tokens": getattr(usage, "candidates_token_count", None),
        "total_tokens": getattr(usage, "total_token_count", None),
        "thoughts_tokens": getattr(usage, "thoughts_token_count", None),
        "thinking_tokens": getattr(usage, "thoughts_token_count", None),
        "cache_hit_pct": None,
        "used_cache_param": use_cache,
    }

def call_gemini_until_success(
    client,
    prompt: str,
    max_retry: int = 5,
    temperature: float = 0.2,
    context_label: str = "",
    cached_content: str | None = None,
    static_fallback_text: str | None = None,
    comment_id: str | None = None,
    stage: str | None = None,
    on_token_usage=None,
) -> str:
    """
    Panggil Gemini dengan exponential backoff.
    Raise RuntimeError jika semua retry habis — TIDAK infinite loop.
    Caller wajib handle exception ini dan return fallback yang aman.

    param BARU context_label (opsional, default "" --
    tidak mengubah perilaku caller lama). Diisi flow_group/comment-id
    kalau caller punya, supaya baris log "[GEMINI] Calling..." di bawah
    bisa di-grep di Log Explorer PERSIS sebelum baris "HTTP Request:
    POST ... generateContent" versi SDK google-genai muncul -- baris SDK
    itu sendiri TIDAK punya identifier apa pun, jadi tanpa ini gak bisa
    dilacak 1 komentar manggil Gemini berapa kali. Semua Gemini call di
    codebase (guard, classify, CTA, ekstraksi KMS) lewat SATU fungsi ini,
    jadi taruh traceability di sini cukup, gak perlu di tiap caller.

    param BARU cached_content (opsional) -- nama Gemini CachedContent
    (dari core.prompt_cache_service.get_cached_content_name). Kalau
    diisi, `prompt` di sini TIDAK PERLU lagi berisi blok statis yang
    sudah di-cache -- Gemini otomatis gabungkan isi cache + prompt ini.

    param BARU static_fallback_text -- isi blok statis LENGKAP yang sama
    seperti dipakai bikin cached_content. WAJIB diisi setiap kali
    cached_content diisi. JARING PENGAMAN: kalau di tengah retry
    ternyata cache-nya bermasalah/expired, fungsi ini otomatis
    menyisipkan static_fallback_text ke prompt dan lanjut retry TANPA
    cache -- supaya hasil tetap LENGKAP (bukan hasil yang kehilangan
    seluruh instruksi/katalog gara-gara cache gagal).

    param BARU comment_id, stage (opsional) -- identifier TERSTRUKTUR
    (BUKAN cuma disisipkan ke string context_label yang tujuannya cuma
    buat log grep). Diteruskan apa adanya ke callback on_token_usage
    supaya caller bisa nyimpen ke DB tanpa parse string log lagi.
    stage diisi label jalur pemanggil, mis. "classify" / "reply" /
    "fallback" / "cta" -- supaya nanti gampang dibedain di reporting.

    param BARU on_token_usage (opsional) -- callback dipanggil SETIAP
    KALI response berhasil & usage_metadata kebaca, dengan 1 argumen dict:
        {
            "comment_id", "stage", "context_label",
            "prompt_tokens", "cached_tokens", "non_cached_tokens",
            "output_tokens", "total_tokens", "cache_hit_pct",
            "used_cache_param",
        }
    Fungsi ini SENGAJA tidak nyimpen ke DB sendiri (single responsibility --
    engine_wrapper cuma urusan manggil Gemini, bukan urusan DB). Caller
    (mis. comment_service.py / fallback_service.py, yang sudah pegang
    context brand/username/social_media) yang nentuin mau disimpan ke
    mana. Kalau on_token_usage sendiri gagal/exception, DITELAN (jangan
    sampai gagal simpan log token bikin reply gagal terkirim ke user).
    """
    tag = f" | ctx={context_label}" if context_label else ""
    last_exc = None
    active_prompt = prompt
    use_cache = bool(cached_content)
    blocked_count = 0
    max_retry = max(1, min(max_retry, GEMINI_MAX_RETRY_CAP))
    for attempt in range(max_retry):
        try:
            logger.info(f"[GEMINI] Calling model attempt={attempt+1}/{max_retry}{tag}")
            http_options = genai_types.HttpOptions(timeout=GEMINI_CALL_TIMEOUT_MS)
            _cfg_kwargs = {"temperature": temperature, "http_options": http_options}
            if use_cache:
                _cfg_kwargs["cached_content"] = cached_content
            _thinking_cfg = build_thinking_config(stage)
            if _thinking_cfg is not None:
                _cfg_kwargs["thinking_config"] = _thinking_cfg
            config = genai_types.GenerateContentConfig(**_cfg_kwargs)
            response = client.models.generate_content(
                model=GEMINI_MODEL_NAME,
                contents=active_prompt,
                config=config,
            )
            if response and response.text:
                # ===============================
                # LOG TOKEN USAGE (cache-hit verification)
                # ---------------------------------------------------------------

                try:
                    usage = response.usage_metadata
                    prompt_tokens = getattr(usage, "prompt_token_count", None)
                    cached_tokens = getattr(usage, "cached_content_token_count", None)
                    output_tokens = getattr(usage, "candidates_token_count", None)
                    total_tokens = getattr(usage, "total_token_count", None)
                    # Thinking token (kalau model memakainya) ditagih sebagai
                    # OUTPUT tapi TIDAK termasuk candidates_token_count -- dulu
                    # tidak terlihat di log/DB sama sekali. Log-only.
                    thoughts_tokens = getattr(usage, "thoughts_token_count", None)
                    non_cached = (
                        (prompt_tokens - cached_tokens)
                        if isinstance(prompt_tokens, int) and isinstance(cached_tokens, int)
                        else None
                    )
                    cache_hit_pct = (
                        round(100 * cached_tokens / prompt_tokens, 1)
                        if isinstance(prompt_tokens, int) and isinstance(cached_tokens, int) and prompt_tokens > 0
                        else None
                    )
                    logger.info(
                        f"[GEMINI][TOKEN_USAGE] comment_id={comment_id} | stage={stage} | "
                        f"prompt_tokens={prompt_tokens} | "
                        f"cached_tokens={cached_tokens} | non_cached_tokens={non_cached} | "
                        f"cache_hit_pct={cache_hit_pct} | output_tokens={output_tokens} | "
                        f"thoughts_tokens={thoughts_tokens} | "
                        f"total_tokens={total_tokens} | used_cache_param={use_cache}{tag}"
                    )

                    if on_token_usage:
                        try:
                            on_token_usage({
                                "comment_id": comment_id,
                                "stage": stage,
                                "context_label": context_label,
                                "prompt_tokens": prompt_tokens,
                                "cached_tokens": cached_tokens,
                                "non_cached_tokens": non_cached,
                                "output_tokens": output_tokens,
                                "total_tokens": total_tokens,
                                "thoughts_tokens": thoughts_tokens,
                                "thinking_tokens": thoughts_tokens,
                                "cache_hit_pct": cache_hit_pct,
                                "used_cache_param": use_cache,
                            })
                        except Exception:
                            # Gagal simpan/track token TIDAK BOLEH menggagalkan
                            # reply ke user -- ini murni observability tambahan.
                            logger.debug(
                                f"[GEMINI][TOKEN_USAGE] on_token_usage callback gagal{tag}",
                                exc_info=True,
                            )
                except Exception:
                    logger.debug(f"[GEMINI][TOKEN_USAGE] Gagal baca usage_metadata{tag}", exc_info=True)

                return response.text
            # Response kosong tapi tidak exception — anggap transient
            logger.warning(
                f"[GEMINI] Attempt {attempt+1}/{max_retry}: "
                f"response kosong, retry...{tag}"
            )
            if response is not None and on_token_usage:             # BARU
                try:
                    on_token_usage(_usage_dict(
                        response, comment_id, f"{stage or 'gemini'}_empty_retry",
                        context_label, use_cache,
                    ))
                except Exception:
                    logger.debug(f"[GEMINI][TOKEN_USAGE] empty-retry callback gagal{tag}", exc_info=True)

            # Response diblok (safety/prompt block): retry penuh hanya menagih
            # input berulang. Beri MAX_BLOCKED_RETRIES kesempatan lalu berhenti.
            if response is not None and _is_blocked_response(response):
                blocked_count += 1
                if blocked_count > MAX_BLOCKED_RETRIES:
                    last_exc = RuntimeError("response diblok Gemini berulang")
                    logger.warning(f"[GEMINI] response diblok berulang -- stop retry{tag}")
                    break

        except Exception as exc:
            last_exc = exc
            logger.warning(
                f"[GEMINI] Attempt {attempt+1}/{max_retry} failed: {exc}{tag}"
            )
            # thinking_config ditolak API -> matikan fitur & coba lagi segera
            if "thinking" in str(exc).lower() and not _THINKING_DISABLED[0]:
                disable_thinking_config(exc)
                continue
            # Kemungkinan cache bermasalah/expired -- fail-open: suntik
            # balik static_fallback_text ke prompt, matikan cache, lanjut
            # retry TANPA cache supaya hasil tetap lengkap.
            if use_cache and ("cach" in str(exc).lower() or "not found" in str(exc).lower()):
                logger.warning(
                    f"[GEMINI] kemungkinan cache '{cached_content}' bermasalah/"
                    f"expired -- retry berikutnya pakai prompt penuh tanpa cache{tag}"
                )
                active_prompt = f"{static_fallback_text or ''}{prompt}"
                use_cache = False

        wait = 2 ** attempt  # 1s, 2s, 4s, 8s, 16s
        logger.info(f"[GEMINI] Backoff {wait}s sebelum retry berikutnya...{tag}")
        time.sleep(wait)

    # Semua retry habis — raise agar caller bisa handle dengan fallback
    msg = (
        f"[GEMINI] Retry berhenti (max_retry={max_retry}). "
        f"Last error: {last_exc}{tag}"
    )
    logger.error(msg)
    raise RuntimeError(msg)


# ===============================
# MERGED CLASSIFY + GUARD (1 call)
# ===============================
# Guard (validasi produk) digabung ke call classify. Blok guard statis (katalog dsb) ikut
# di cache bersama UNIVERSAL_CLASSIFIER_RULES (key cache "merged::<brand>"), jadi per
# komentar hanya bagian dinamis yang dibayar penuh. Hasil guard dikembalikan sebagai
# nilai ke-12 detect_complaint dan dipakai processor sebagai parsed_override.
_GUARD_FORMAT_MARK = "Jawab HANYA JSON valid, tanpa teks lain/markdown fence, persis format berikut:"
_GUARD_FORMAT_MERGED = (
    "Format objek guard. Objek ini WAJIB diletakkan di key \"guard\" pada JSON akhir "
    "(BUKAN JSON terpisah). Isi sesuai aturan di atas, persis format berikut:"
)
_MERGE_OUTPUT_INSTRUCTION = (
    "=== FORMAT OUTPUT AKHIR (menggantikan instruksi format terpisah di atas) ===\n"
    "Jawab dengan SATU objek JSON valid, tanpa teks lain/markdown fence: semua key dari "
    "format klasifikasi (BAGIAN A) PLUS satu key tambahan \"guard\" yang berisi objek "
    "validasi produk (BAGIAN B, termasuk product_related dan intent_note). Kerjakan "
    "BAGIAN A dan BAGIAN B secara independen; hasil salah satunya tidak boleh "
    "mengubah penilaian yang lain."
)


def _build_merged_static(guard_static: str):
    """Static gabungan (rules classify + guard) atau None kalau format guard tak dikenali."""
    if not guard_static or _GUARD_FORMAT_MARK not in guard_static:
        return None
    g = guard_static.replace(_GUARD_FORMAT_MARK, _GUARD_FORMAT_MERGED)
    return (
        f"{UNIVERSAL_CLASSIFIER_RULES}\n\n"
        f"=== BAGIAN B: VALIDASI PRODUK (GUARD) ===\n{g}"
    )


# ===============================
# CLASSIFY
# ===============================
def classify(entry: dict, access_token: str) -> str:
    """
    Step 1: Klasifikasi Platform Level.
    Hanya event komentar Instagram yang diproses.
    Mendukung: comment text, GIF, sticker, media/non-text.
    Semua event messaging (DM, Story React, Invite Collab) di-skip.
    """
    if "changes" in entry:
        try:
            change = entry["changes"][0]
            if change.get("field") == "comments":
                return "comment"
            return "skip"
        except Exception as exc:
            logger.warning(f"[classifier] Invalid changes payload: {exc}")
            return "skip"

    if "messaging" in entry:
        logger.info(
            "[classifier] Messaging event detected "
            "(DM/Invite/Story). Skipping."
        )
        return "skip"

    return "skip"


# ===============================
# DETECT COMPLAINT
# ===============================
def detect_complaint(
    entry: dict,
    label: str,
    api_key: str,
    access_token: str,
    brand_id: str,
    on_token_usage=None,
    token_acc=None,
    guard_prep=None,
):
    """
    param BARU guard_prep (opsional): hasil run_product_guard(prepare_only=True). Kalau
    diisi, call classify ini sekaligus mengerjakan guard produk (1 call) dan JSON guard
    dikembalikan sebagai nilai ke-12 (None kalau tidak valid -> caller fallback ke guard
    terpisah).

    Step 2: Intent Classification (Complaint vs Not Complaint).
    Memanggil Gemini menggunakan prompt classifier spesifik tiap brand.
    Mendukung comment text maupun non-text (GIF, sticker, attachment).

    Return tuple:
        (text, label, category, subcategory, subcategory_detail,
         notes, interaksi_type, gender, is_offtopic_spam_suspected,
         needs_product_guard)

    Semua jalur error return tuple lengkap dengan nilai fallback aman —
    tidak pernah raise exception ke caller.

    param BARU on_token_usage (opsional) -- diteruskan apa adanya ke
    SEMUA call_gemini_until_success di dalam fungsi ini (CTA & classify),
    supaya caller (comment_service.py) bisa nyimpen token usage stage
    classify ke DB per comment_id, konsisten dengan stage reply/fallback.
    Lihat docstring call_gemini_until_success di atas untuk kontrak dict-nya.
    param BARU token_acc (opsional) -- instance
    core.database_service.TokenAccumulator. Kalau diisi, token usage
    classify & CTA di sini DIAKUMULASI ke situ (bukan langsung insert 1
    baris per stage) -- caller (processor.py) yang nanti manggil
    acc.flush() SEKALI di akhir pipeline komentar, gabung sama guard +
    generate + compliance + fallback, jadi 1 baris per komentar di DB.
    Kalau token_acc None DAN on_token_usage juga None, fallback ke
    perilaku lama (1 baris insert langsung per stage classify/cta).
    """
    # [FIX-CONN-LEAK] Ambil client dari singleton cache, bukan buat baru
    client = _get_gemini_client(api_key)

    brand_config = load_brand_config(brand_id) or {}
    handoff_rules = (
        brand_config.get("agency_handoff", {})
        .get("handoff_rules", {})
    )
    handoff_policy = str(
        handoff_rules.get("policy", "none") or "none"
    ).strip().lower()
    allowed_handoff_labels = {
        str(item).strip().upper()
        for item in handoff_rules.get("allowed_labels", [])
        if str(item).strip()
    }
    supports_program_handover = (
        handoff_policy == "filtered"
        and "PROGRAM" in allowed_handoff_labels
    )

    # comment_id diekstrak SEKALI di sini (bukan di-inline berulang tiap
    # call_gemini_until_success seperti sebelumnya) -- satu sumber
    # kebenaran, dipakai konsisten utk context_label DAN param
    # comment_id terstruktur yg diteruskan ke on_token_usage.
    comment_id = (
        entry.get("changes", [{}])[0].get("value", {}).get("id", "")
        or None
    )

    # 1. Extract text & metadata
    text, caption, username = extract_text(entry, label, access_token)

    # Sekarang ada 2 lapis fallback:
    #   1) token_acc diisi -> akumulasi ke situ (jalur yang BENAR,
    #      hasilnya 1 baris gabungan per komentar di flush() nanti).
    #   2) token_acc None -> fallback insert langsung 1 baris per stage
    #      (comment_id dipakai sbg tracking_id, karena flow_group dari
    #      processor.py gak available di sini) -- masih lebih baik
    #      daripada gak ke-log sama sekali.
    if on_token_usage is None:
        if token_acc is not None:
            def _default_token_usage(info):
                token_acc.add(info)
            on_token_usage = _default_token_usage
        else:
            from services.database_service import insert_to_used_token as _insert_token

            def _default_token_usage(info):
                _insert_token(
                    "instagram", brand_id, username or "",
                    "", "",  # prompt/output text gak disimpan di sini (bukan reply user)
                    info.get("prompt_tokens") or 0,
                    info.get("output_tokens") or 0,
                    label if label in ("comment", "dm") else "comment",
                    tracking_id=comment_id,
                    cached_token=info.get("cached_tokens"),
                    non_cached_token=info.get("non_cached_tokens"),
                    stage=info.get("stage") or "classify",
                )
            on_token_usage = _default_token_usage

    # 2. Handle non-text comment
    if not text:
        if label == "comment":
            text = "[NON_TEXT_COMMENT]"
        else:
            return text, "skip", "", "", "", "", "Informasi", "default", False, False

    # 3. Load classifier prompt secara dinamis dari folder brand
    # ── CTA CONTEXT: diambil SEBELUM prompt dibangun ──
    # pertanyaan compliance-nya
    # digabung LANGSUNG ke prompt classify lewat build_cta_compliance_block(), jadi cuma 1x call total.
    # analyze_post_cta() sendiri TETAP cached per media_id (1x per post,
    # bukan per komentar) -- on_token_usage sekarang diteruskan, classifier_rules.py juga sudah diupdate buat nerima param ini.
    media_id = entry.get("changes", [{}])[0].get("value", {}).get("media", {}).get("id")
    cta = {"has_cta": False}
    if media_id:

        cta = analyze_post_cta(
            media_id, caption, client, call_gemini_until_success,
            on_token_usage=on_token_usage,
        )

    merged_static = None
    _tax_info = None
    try:
            prompt_mod = importlib.import_module(
                f"brands.{brand_id}.prompts.classifier_prompts"
            )
            brand_dynamic_prompt = prompt_mod.complaint_or_not_prompt(text, caption)
            if CLASSIFIER_DETAIL_SHORTLIST in ("shadow", "on"):
                try:
                    _tax_prompt, _tax_info = _shortlist_taxonomy_detail(brand_dynamic_prompt, text, caption)
                    if _tax_info and CLASSIFIER_DETAIL_SHORTLIST == "on":
                        brand_dynamic_prompt = _tax_prompt
                except Exception:
                    logger.warning("[TAXONOMY_SHORTLIST] gagal, prompt penuh dipakai", exc_info=True)
                    _tax_info = None
            # ── CTA compliance block: string kosong kalau post ini gak ada
            # CTA (has_cta=False), jadi prompt gak membengkak buat post biasa.
            cta_block = build_cta_compliance_block(cta)

            # ── OPTIMASI TOKEN: UNIVERSAL_CLASSIFIER_RULES itu sendiri
            # SUDAH 100% teks statis (nol placeholder dinamis) dan SAMA
            # PERSIS untuk SEMUA brand -- jadi cukup di-cache SEKALI
            # secara global (bukan per-brand) dan dipakai ulang lintas
            # brand, bukan dikirim ulang penuh di SETIAP komentar dari
            # SETIAP brand. Kalau caching gagal eligible/error,
            # get_cached_content_name return None dan kita fallback ke
            # cara lama (embed manual, urutan sama seperti sebelumnya).
            classifier_cache_name = get_cached_content_name(
                brand_id="GLOBAL_CLASSIFIER_RULES",
                api_key=api_key, model_name=GEMINI_MODEL_NAME,
                static_text=UNIVERSAL_CLASSIFIER_RULES,
            )

            if classifier_cache_name:
                # UNIVERSAL_CLASSIFIER_RULES SUDAH ada di cache Gemini -- jangan diulang
                prompt = f"{brand_dynamic_prompt}\n\n{cta_block}"
            else:
                # ── UNIVERSAL_CLASSIFIER_RULES: ditaruh SETELAH prompt brand-specific
                # supaya jadi instruksi paling akhir yang dibaca model (bobot lebih
                # kuat, gak ketimpa definisi kategori brand). Berlaku ke SEMUA brand
                # tanpa perlu edit tiap file classifier_prompts.py satu-satu.
                prompt = f"{brand_dynamic_prompt}\n\n{UNIVERSAL_CLASSIFIER_RULES}\n\n{cta_block}"
            # ── MERGED classify+guard: timpa prompt/cache kalau guard_prep tersedia ──
            if isinstance(guard_prep, dict) and guard_prep.get("_guard_prepared"):
                try:
                    merged_static = _build_merged_static(guard_prep.get("static_prompt", ""))
                    if merged_static:
                        tail = f"{guard_prep.get('dynamic_prompt', '')}\n\n{_MERGE_OUTPUT_INSTRUCTION}"
                        merged_cache = get_cached_content_name(
                            brand_id=f"merged::{brand_id}", api_key=api_key,
                            model_name=GEMINI_MODEL_NAME, static_text=merged_static,
                        )
                        if merged_cache:
                            classifier_cache_name = merged_cache
                            prompt = f"{brand_dynamic_prompt}\n\n{cta_block}\n\n{tail}"
                        else:
                            classifier_cache_name = None
                            prompt = f"{brand_dynamic_prompt}\n\n{merged_static}\n\n{cta_block}\n\n{tail}"
                    else:
                        logger.warning("[MERGED_GUARD] format guard tak dikenali -> guard terpisah")
                except Exception:
                    logger.warning("[MERGED_GUARD] gagal bangun prompt gabungan -> guard terpisah", exc_info=True)
                    merged_static = None
    except Exception as exc:
        logger.error(
            f"[engine_wrapper] Gagal load classifier prompt "
            f"untuk {brand_id}: {exc}",
            exc_info=True,
        )
        return (
            text, "cant answer", "GENERAL", "GENERAL",
            "GENERAL", "LOAD_FAILED", "Informasi", "default", False, True
        )

    # 4. Call Gemini + parse JSON
    # call_gemini_until_success sekarang raise
    # RuntimeError jika semua retry habis — tidak infinite loop.
    # Tangkap di sini dan return fallback cant_answer yang aman.
    parsed = None
    # Nama stage mengikuti isi call: gabungan classify+guard (1 call) atau classify saja.
    _classify_stage = "classify+guard" if merged_static else "classify"
    for attempt in range(CLASSIFY_PARSE_RETRY):
        try:
            raw_text = call_gemini_until_success(
                client, prompt,
                context_label=f"{_classify_stage}|brand={brand_id}|comment_id={comment_id}",
                cached_content=classifier_cache_name or "",
                static_fallback_text=(f"{merged_static}\n\n" if merged_static else f"{UNIVERSAL_CLASSIFIER_RULES}\n\n"),
                comment_id=comment_id or "",
                stage=_classify_stage,
                on_token_usage=on_token_usage,
            )

            # Cari pola JSON { ... } pertama dalam response
            match = re.search(r'\{.*\}', raw_text, re.DOTALL)
            if match:
                clean_json = match.group(0)
                parsed = json.loads(clean_json)
                break
            else:
                logger.warning(
                    f"[JSON PARSE] Attempt {attempt+1}: "
                    f"tidak ada JSON ditemukan dalam response. "
                    f"raw_text preview: {raw_text[:200]}"
                )

        except RuntimeError as exc:
            # Gemini benar-benar tidak tersedia — tidak perlu retry parsing
            logger.error(
                f"[engine_wrapper] Gemini tidak tersedia untuk "
                f"{brand_id}: {exc}"
            )
            return (
                text, "cant answer", "GENERAL", "GENERAL",
                "GENERAL", "GEMINI_UNAVAILABLE", "Informasi", "default", False, True
            )

        except json.JSONDecodeError as exc:
            logger.warning(
                f"[JSON PARSE] Attempt {attempt+1} JSONDecodeError: {exc}"
            )
            time.sleep(1)

        except Exception as exc:
            logger.warning(
                f"[JSON PARSE] Attempt {attempt+1} unexpected error: {exc}",
                exc_info=True,
            )
            time.sleep(1)

    if parsed is None:
        logger.error(
            f"[engine_wrapper] Parsing gagal setelah {CLASSIFY_PARSE_RETRY} attempt: "
            f"brand={brand_id}"
        )
        return (
            text, "cant answer", "GENERAL", "GENERAL",
            "GENERAL", "PARSE_FAILED", "Informasi", "default", False, True
        )

    # 4b. JSON guard dari call gabungan (None -> processor jalankan guard terpisah)
    guard_parsed = None
    if merged_static:
        _g = parsed.get("guard")
        if isinstance(_g, dict) and any(
            k in _g for k in ("unknown_product", "discontinued_product", "product_related")
        ):
            guard_parsed = _g
        else:
            logger.warning(
                f"[MERGED_GUARD] key 'guard' tidak valid di output gabungan -> fallback guard terpisah | "
                f"brand={brand_id} | comment_id={comment_id}"
            )

    # 5. Mapping hasil dengan fallback value per key
    final_label       = parsed.get("label",              "not_complaint").strip().lower()
    final_category    = parsed.get("category",           "GENERAL").strip().upper()
    final_subcategory = _tax_postmap_sub(parsed.get("subcategory", "GENERAL"), _tax_info, CLASSIFIER_DETAIL_SHORTLIST)
    final_notes       = parsed.get("notes",               "").strip().upper()
    final_is_offtopic_spam_suspected = bool(
        parsed.get("is_offtopic_spam_suspected", False)
    )
    final_needs_product_guard = bool(
        parsed.get("needs_product_guard", True)
    )
    if final_is_offtopic_spam_suspected:
        final_needs_product_guard = False

    # ── CTA CACHE OVERRIDE ──

    if cta.get("has_cta"):
            complies         = bool(parsed.get("cta_complies", False))
            has_other_intent = bool(parsed.get("cta_has_other_intent", True))

            if complies and not has_other_intent:
                final_notes = (final_notes + " CTA_PARTICIPATION_COMPLIED").strip()
                # final_label DIPAKSA "not_complaint" di SEMUA
                # kasus complies=True and not has_other_intent -- bukan cuma
                # di cabang koreksi PROGRAM->SHARING seperti sebelumnya.
                # Alasan: secara definisi, komentar yang sudah dikonfirmasi
                # sebagai partisipasi CTA murni (tag teman/kuis/vote, TANPA
                # intent lain) TIDAK PERNAH "cant answer" 
                if final_label != "not_complaint":
                    logger.info(
                        f"[CTA_OVERRIDE] label awal='{final_label}' di-paksa ke "
                        f"'not_complaint' karena CTA partisipasi murni terkonfirmasi | "
                        f"text={text[:150]}"
                    )
                final_label = "not_complaint"
                final_needs_product_guard = False

                if final_category == "PROGRAM" or final_subcategory == "PROGRAM":
                    logger.info(
                        f"[CTA_OVERRIDE] category PROGRAM keliru untuk partisipasi "
                        f"CTA murni, di-downgrade ke SHARING | text={text[:150]}"
                    )
                    final_category    = "SHARING"
                    final_subcategory = "SHARING"
                else:
                    logger.info(
                        f"[CTA_OVERRIDE] partisipasi CTA murni terdeteksi (category "
                        f"awal sudah benar bukan PROGRAM: {final_category}) | "
                        f"notes ditandai CTA_PARTICIPATION_COMPLIED | text={text[:150]}"
                    )

            elif not complies and (final_category == "PROGRAM" or final_subcategory == "PROGRAM"):
                logger.warning(
                    f"[CTA_OVERRIDE] category PROGRAM mencurigakan: comment SAMA SEKALI "
                    f"tidak comply CTA post ini (complies=False), kemungkinan besar bukan "
                    f"soal program/event post ini melainkan topik lain yang kebetulan "
                    f"share kosakata (mis. 'poin'). Downgrade ke LAIN-LAIN supaya lolos ke "
                    f"classifier ulang / tidak silent-handover keliru | text={text[:150]}"
                )
                final_category    = "LAIN-LAIN"
                final_subcategory = "LAIN-LAIN"
                
            elif complies and has_other_intent:
                logger.info(f"[CTA_OVERRIDE_SKIPPED] complies=True tapi has_other_intent=True, category dipertahankan | text={text[:150]}")

    # ── PROGRAM GUARD (config-aware) ──
    program_gate = str(parsed.get("program_gate", "") or "").strip().lower()
    valid_program_gates = {"reaction", "answerable", "needs_human"}

    if program_gate not in valid_program_gates:
        if final_label == "complaint":
            program_gate = "reaction"
        elif supports_program_handover and (
            final_category == "PROGRAM" or final_subcategory == "PROGRAM"
        ):
            program_gate = "needs_human"
        elif final_label == "cant answer":
            program_gate = "needs_human"
        else:
            program_gate = "answerable"

    is_reaction_only = bool(text) and not any(ch.isalnum() for ch in text)
    is_program_hit = supports_program_handover and (
        final_label == "program"
        or final_category == "PROGRAM"
        or final_subcategory == "PROGRAM"
    )

    if is_program_hit and final_label != "complaint":
        if is_reaction_only or program_gate == "reaction":
            final_label = "not_complaint"
            final_category = "SHARING"
            final_subcategory = "SHARING"
            final_notes = (final_notes + " REACTION_NOT_PROGRAM").strip()
            final_needs_product_guard = False
        elif program_gate == "answerable":
            final_label = "not_complaint"
            if final_category == "PROGRAM":
                final_category = "LAIN-LAIN"
            if final_subcategory == "PROGRAM":
                final_subcategory = "LAIN-LAIN"
            final_notes = (final_notes + " ANSWERABLE_NOT_PROGRAM").strip()

    if program_gate == "needs_human" and final_label != "complaint":
        if supports_program_handover:
            if final_category != "PROGRAM" and final_subcategory != "PROGRAM":
                final_category = "PROGRAM"
                final_subcategory = "PROGRAM"
            final_label = "not_complaint"
        else:
            final_label = "cant answer"
            final_notes = (final_notes + " NEEDS_HUMAN_FALLBACK").strip()

    # ── LABEL SAFETY NET ──
    if final_label not in ("complaint", "not_complaint", "cant answer", "skip"):
        logger.warning(
            f"[LABEL_SAFETY_NET] label '{final_label}' tidak punya cabang routing "
            f"di processor -> dipetakan ke 'cant answer' | text={text[:150]}"
        )
        final_label = "cant answer"

    final_detail = _tax_postmap(parsed.get("subcategory_detail", "GENERAL"), _tax_info, CLASSIFIER_DETAIL_SHORTLIST)
    if _tax_info:
        _in_short = _tax_norm(final_detail) in _tax_info["kept"] or _tax_norm(final_detail) in ("GENERAL", "")
        logger.info(
            f"[TAXONOMY_{'SHADOW' if CLASSIFIER_DETAIL_SHORTLIST == 'shadow' else 'SHORTLIST'}] "
            f"brand={brand_id} | comment_id={comment_id} | detail={final_detail!r} | in_shortlist={_in_short} | "
            f"kept={_tax_info['n_kept']}/{_tax_info['n_full']} | chars={_tax_info['chars_before']}->{_tax_info['chars_after']}"
        )
    return (
        text,
        final_label,
        final_category,
        final_subcategory,
        final_detail,
        final_notes,
        parsed.get("interaksi_type",     "Informasi").strip(),
        parsed.get("gender",             "default").strip().lower(),
        final_is_offtopic_spam_suspected,
        final_needs_product_guard,
        (bool(cta.get("has_cta")) if (media_id and caption) else None),
        guard_parsed,
    )
