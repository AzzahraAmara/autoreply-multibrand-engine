import os
import json
import requests
import google.genai as genai
import logging
import re
import importlib
import threading
import time as time_module
import random
import gc
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta, date
from services.utils.text_processing import user_claims_already_contacted, ALREADY_CONTACTED_OVERRIDE_INSTRUCTION
from services.utils.parse_timestamp import format_post_timestamp

from core.config_loader import load_brand_config
from services.database_service import insert_to_used_token, insert_socmed_question, extract_and_log_token_usage, TokenAccumulator, comment_processing_lock
from services.rag_service import compute_fallback_similarity  
from services.utils.parse_timestamp import timestamp_to_wib
from services.utils.product_detection import (
    _detect_complaint_product,
    _resolve_product_handle,
    _get_health_phrase,
    _is_brand_in_mapping,
)
from services.utils.text_processing import detect_event_caption
from services.product_catalog_service import run_product_guard
from core.bot_rules import UNIVERSAL_BOT_RULES_STATIC, UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER, get_static_rules, get_rules_cache_key, get_reaction_rules
from core.prompt_cache_service import get_cached_content_name
from google.genai import types as genai_types
from core.engine_wrapper import build_thinking_config, disable_thinking_config

logger = logging.getLogger(__name__)
WIB = timezone(timedelta(hours=7))


def _resolve_pinned_facts(brand_config, brand_id, category, subcategory):
    """Return config pinned facts matching normalized category/subcategory."""
    rules = ((brand_config or {}).get("prompts", {}) or {}).get("pinned_facts", []) or []
    current_category = str(category or "").strip().upper()
    current_subcategory = str(subcategory or "").strip().upper()
    resolved = []

    for item in rules:
        if not isinstance(item, dict):
            continue
        expected_category = str(item.get("match_category") or "").strip().upper()
        expected_subcategory = str(item.get("match_subcategory") or "").strip().upper()
        if expected_category and expected_category != current_category:
            continue
        if expected_subcategory and expected_subcategory != current_subcategory:
            continue

        fact = str(item.get("fact") or "").strip()
        if not fact:
            continue
        try:
            fact = fact.format(brand=str(brand_id or "").upper())
        except (KeyError, IndexError, ValueError):
            logger.warning(
                "[PINNED_FACTS] placeholder invalid | brand=%s | category=%s | subcategory=%s",
                brand_id, current_category, current_subcategory,
            )
        resolved.append(fact)

    if not resolved:
        return ""
    return "\n\n[PINNED FACTS -- OVERRIDE TERTINGGI]\n" + "\n\n".join(resolved)

# ===============================
# GLOBAL CACHE & LOCKS
# ===============================
replied_fallback_cache = {}
CACHE_TTL     = 7200
fallback_lock = threading.Lock()

# ===============================
# FEATURE FLAGS
# ===============================
ENABLE_PRODUCT_REDIRECT = False
# [TOKEN] compute_fallback_similarity = 2 embedding per balasan. Di jalur template
# (qualified_confidence sudah dipatok 1.0) hasilnya hanya masuk log, jadi selalu dilewati.
# Di jalur generate nilainya masuk kolom QualifiedConfidenceScore; set 0 untuk melewati
# juga (kolom diisi NULL).
FALLBACK_SIMILARITY_ENABLED = os.getenv("FALLBACK_SIMILARITY_ENABLED", "1") == "1"
ENABLE_PRODUCT_CATALOG_GUARD = True

# ===============================
# FALLBACK CONFIDENCE (OBSERVABILITY ONLY)
# ===============================
# threshold + auto-replace jawaban DIHAPUS. fallback_confidence
# (dari compute_fallback_similarity) sekarang cuma dihitung & disimpan untuk 
# logging/reporting ke DB (QualifiedConfidenceScore),
# TIDAK dipakai lagi untuk gating/ganti jawaban. Ini murni untuk observability,
# tidak menambah pemanggilan Gemini (cosine similarity, bukan LLM call).

# ===============================
# GENERIC FILLER REPLY DETECTOR
# ===============================
# ===============================
# NEAR-MATCH FAQ INJECTION (TANPA API CALL TAMBAHAN)
# ===============================
# Kalau RAG search sudah nemu topic FAQ yang PALING dekat tapi gagal
# lolos threshold resmi (mis. confidence 0.76 vs threshold 0.85), alih-
# alih dibuang begitu saja dan jatuh ke jawaban generik dari fallback
# LLM, kita suntikkan topic+jawaban FAQ itu sebagai KONTEKS TAMBAHAN ke
# prompt generate jawaban yang SUDAH ADA (guard_instructions) -- bukan
# call Gemini baru, cuma nambah beberapa baris ke SATU prompt yang toh
# sudah mau dikirim.
#
# SENGAJA TIDAK hardcode jawaban apapun di sini -- isi "Jawaban resmi"
# yang disuntikkan murni datang dari data FAQ (topic/explanation) yang
# dikirim caller (mis. dari faq.json/additional_faq.xlsx via
# rag_service), apapun brand & topiknya. Modelnya sendiri yang
# memutuskan relevan/tidak & memparafrase secara natural -- kita cuma
# kasih bahan faktual biar tidak mengarang.
# [TOKEN] Gating blok aturan statis. Berlaku HANYA kalau BOT_RULES_MODULAR=1.
# Poin 6 (reaksi/pujian) cuma dikirim untuk komentar tanpa sinyal produk;
# blok event cuma untuk caption event/kuis/CTA. Logika sama dgn comment_service.py.
_RULES_NO_SIGNAL_CATS = ("SHARING", "LAIN-LAIN", "UCAPAN TERIMA KASIH")


def _norm_cat(category):
    # Taksonomi memuat "LAIN - LAIN" dan "LAIN-LAIN" sekaligus; samakan sebelum dibandingkan.
    return re.sub(r"\s*-\s*", "-", str(category or "")).strip().upper()


def _rules_gate_flags(category, is_event_caption, cta_participation_confirmed,
                      is_offtopic_spam_suspected):
    needs_event = bool(is_event_caption or cta_participation_confirmed)
    needs_reaction = bool(
        needs_event or is_offtopic_spam_suspected or not category
        or _norm_cat(category) in _RULES_NO_SIGNAL_CATS
    )
    return needs_event, needs_reaction


# ----------------------------------------------------------------------
# [TOKEN] JALUR REAKSI RINGAN (REACTION_LEAN_ENABLED, default 1)
# Komentar reaksi/pujian/sapaan (kategori tanpa sinyal produk, bukan pertanyaan, bukan
# caption event/CTA, guard menilai tidak menyinggung produk) dijawab dengan aturan reaksi
# saja (core.bot_rules.get_reaction_rules) + suffix kategori ringkas, bukan seluruh aturan
# universal + suffix kategori penuh. Tetap 1 call, kategori off-topic/sindiran/penyamaran
# tetap diputuskan. Ragu (ada tanda tanya/kata tanya) -> jalur biasa.
# ----------------------------------------------------------------------
REACTION_LEAN_ENABLED = os.getenv("REACTION_LEAN_ENABLED", "1") != "0"
_LEAN_QUESTION_RE = re.compile(
    r"\?|\b(apa|apakah|gimana|bagaimana|kapan|berapa|dimana|di\s+mana|kenapa|mengapa|bisa|bisakah|"
    r"boleh|bolehkah|ada|adakah|mana|cara|caranya|harga|beli|stok|promo|kok)\b",
    re.IGNORECASE,
)

_REACTION_LEAN_JSON_SUFFIX = """

SEBELUM menulis "jawaban", tentukan "comment_category":
- "on_topic": reaksi/pujian/sapaan/cerita/partisipasi wajar yang nyambung dengan postingan, brand, produk, atau sosok di konten. Isi "jawaban" mengikuti aturan reaksi di atas (Poin 6, 7, 16, 17).
- "unclear_needs_dm": nada ambigu/berpotensi sindiran -- memuji hal yang umumnya merugikan/curang/melanggar dengan kata positif ("keren","top","mantap"), menyebut sesuatu "viral/ramai" tanpa jelas positif/negatif -- atau istilah benar-benar tak dikenal. Kosongkan "jawaban"; jangan menebak nada.
- "suspicious_warning": pihak yang bukan akun ini mengarahkan ke link/bio/kontak, mengaku menang lalu minta klik/hubungi, atau minta data pribadi/OTP -- walau nadanya ramah/membantu. Isi "jawaban": sopan, info resmi hanya dari akun ini, ajak waspada; jangan ulang/benarkan link/nominal/kontak dan jangan berterima kasih atas "informasinya".
- "off_topic_spam": judol/promosi/spam atau sama sekali tak berhubungan dengan brand/produk/postingan (ikuti pengecualian Poin 16, termasuk jastip produk brand ini sendiri). Kosongkan "jawaban".
Ragu antara "on_topic" dan kategori lain -> "on_topic". Untuk "on_topic" cek ulang draft: keluhan/sindiran tidak dibalas pujian (6c, D-NEGATIF); nama tebakan sosok tidak disebut/dibenarkan (17); tidak menambah info produk/promo yang tidak ditanya; sapaan & penutup sesuai DATA DINAMIS; maks 4 kalimat. "relevant": false bila ragu jawabanmu pas, dan selalu false untuk kategori yang jawabannya dikosongkan.

FORMAT OUTPUT WAJIB -- HANYA JSON valid (tanpa markdown/backtick/teks lain):
{"comment_category": "on_topic" | "unclear_needs_dm" | "suspicious_warning" | "off_topic_spam", "jawaban": "<balasan lengkap ke customer, atau string kosong sesuai kategori>", "relevant": true/false}
"""


def _is_lean_reaction_case(category, comment_text, is_event_caption, cta_participation_confirmed,
                           guard_result, overrides_present):
    if not REACTION_LEAN_ENABLED:
        return False
    if _norm_cat(category) not in _RULES_NO_SIGNAL_CATS:
        return False
    if is_event_caption or cta_participation_confirmed or overrides_present:
        return False
    gr = guard_result or {}
    if bool(gr.get("product_related", True)) or gr.get("has_relevant_guard"):
        return False
    return not _LEAN_QUESTION_RE.search(str(comment_text or ""))


def _build_near_match_faq_instruction(near_match_faq: dict | None) -> str:
    if not near_match_faq:
        return ""
    topic = (near_match_faq.get("topic") or "").strip()
    explanation = (near_match_faq.get("explanation") or "").strip()
    if not explanation:
        return ""
    confidence = near_match_faq.get("confidence")
    conf_note = f" (confidence≈{confidence})" if confidence is not None else ""

    return (
        "\n\n[INFO PENDUKUNG DARI FAQ TERDEKAT{conf_note} -- BELUM resmi lolos "
        "threshold pencarian, JADI JANGAN dianggap otomatis 100% relevan]\n"
        "Topik FAQ: {topic}\n"
        "Jawaban resmi terkait topik ini: {explanation}\n"
        "INSTRUKSI: nilai dulu apakah topik di atas BENAR-BENAR menjawab isi "
        "pertanyaan/keluhan customer saat ini. Kalau YA relevan -> WAJIB "
        "gunakan fakta/substansi dari 'Jawaban resmi' di atas sebagai dasar "
        "balasanmu (boleh diparafrase natural & disesuaikan gaya bicara, "
        "TAPI JANGAN mengubah substansi/kebijakan yang disampaikan, JANGAN "
        "mengarang detail tambahan di luar ini). Kalau topik ini TIDAK "
        "relevan/tidak menjawab pertanyaan customer -> abaikan sepenuhnya info "
        "ini, jawab seperti biasa mengikuti instruksi lain di atas."
    ).format(conf_note=conf_note, topic=topic or "(tanpa judul)", explanation=explanation)


# ===============================
# CAPTION PERIOD-CHECK 
# ===============================
_INDO_MONTHS = {
    "januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5, "juni": 6,
    "juli": 7, "agustus": 8, "september": 9, "oktober": 10, "november": 11,
    "desember": 12, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "agu": 8, "ags": 8, "sep": 9, "okt": 10, "nov": 11, "des": 12,
}
_CAPTION_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+(" + "|".join(_INDO_MONTHS.keys()) + r")\s+(\d{4})\b",
    re.IGNORECASE,
)


def _extract_caption_dates(caption: str) -> list:
    """Ekstrak semua tanggal eksplisit format 'D Bulan YYYY' dari caption.
    Regex murni, tanpa API call. Format tanggal lain (numerik dd/mm/yyyy,
    rentang tanpa tahun, dsb) SENGAJA tidak dicoba di-cover -- lebih baik
    tidak ketemu (status="unknown") daripada salah parse."""
    if not caption:
        return []
    out = []
    for m in _CAPTION_DATE_RE.finditer(caption):
        day, month_name, year = m.groups()
        month = _INDO_MONTHS.get(month_name.lower())
        if not month:
            continue
        try:
            out.append(date(int(year), month, int(day)))
        except ValueError:
            continue
    return out


def _check_caption_period_status(caption: str) -> dict:
    """Return {"status": "ended"|"unknown", "end_date": date|None}.
    Lihat catatan asimetris di atas -- tidak pernah return "active" secara
    positif, cuma "ended" (kalau yakin) atau "unknown" (kalau ragu)."""
    dates = _extract_caption_dates(caption)
    if not dates:
        return {"status": "unknown", "end_date": None}

    latest = max(dates)
    today_wib = datetime.now(WIB).date()
    if latest < today_wib:
        return {"status": "ended", "end_date": latest}
    return {"status": "unknown", "end_date": None}


_GENERIC_FILLER_PATTERNS = [
    r"terima\s*kasih\s*sudah\s*mampir",
    r"senang\s*sekali.{0,30}(hadir|mampir|meramaikan|berpartisipasi|turut\s*serta|ikut\s*meramaikan)",
    r"semoga\s*hari.{0,20}menyenangkan",
    r"terima\s*kasih\s*sudah\s*berkunjung",
    r"terima\s*kasih\s*sudah\s*berinteraksi",
    r"(senang|terima\s*kasih).{0,30}meramaikan\s*postingan",
]
_GENERIC_FILLER_RE = re.compile("|".join(_GENERIC_FILLER_PATTERNS), re.IGNORECASE)

def _looks_like_generic_filler_reply(jawaban: str) -> bool:
    """
    True kalau jawaban AI cocok pola basa-basi kosong yang sudah berkali-kali
    terbukti lolos padahal tidak menjawab pertanyaan/instruksi user.

    CATATAN: sekarang dipakai berdampingan dengan flag `relevant` dari
    _generate_answer_with_relevance() (self-check dalam satu call yang sama).
    Regex ini murni cadangan (murah, tanpa API call) untuk kasus basa-basi
    kosong yang sudah diketahui polanya -- keduanya sekarang HANYA dipakai
    untuk logging/observability, TIDAK ada lagi auto-replace jawaban.
    """
    if not jawaban:
        return False
    return bool(_GENERIC_FILLER_RE.search(jawaban))


def _extract_json_object(text: str):
    """
    PATCH -- jaring pengaman parsing tahap 1: kadang Gemini nyelipin teks
    pembuka/penutup DI LUAR blok JSON (mis. "Baik, ini balasannya:\n{...}"
    atau ada catatan tambahan setelah '}'), jadi json.loads() langsung
    gagal padahal blok JSON-nya sendiri valid. Ambil substring dari '{'
    pertama sampai '}' terakhir supaya bisa dicoba parse ulang.

    Return None kalau tidak ketemu pasangan kurung kurawal yang masuk akal.
    """
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start:end + 1]


def _extract_jawaban_field_regex(text: str):
    """
    PATCH -- jaring pengaman parsing tahap 2 (last resort): dipakai HANYA
    kalau json.loads() gagal total (baik langsung maupun via
    _extract_json_object) tapi teksnya kelihatan seperti percobaan JSON
    (mengandung penanda '"jawaban"'). Contoh kasus: model salah taruh
    tanda kutip curly/typographic, atau ada backslash yang tidak
    ter-escape dengan benar, sehingga json.loads() reject walau isinya
    "kelihatan" seperti JSON valid buat mata manusia.

    Tujuannya SATU: supaya kalaupun parsing JSON gagal, yang diambil
    tetap ISI field "jawaban"-nya SAJA -- bukan seluruh struktur JSON
    mentah yang bisa ikut ke-post ke customer (ini akar penyebab bug
    lama: {"jawaban": "...", "relevant": true} ikut ke-post apa adanya
    sebagai komentar Instagram).

    Return None kalau field "jawaban" memang tidak ketemu sama sekali.
    """
    m = re.search(r'"jawaban"\s*:\s*"((?:[^"\\]|\\.)*)"', text, flags=re.DOTALL)
    if not m:
        return None
    raw_value = m.group(1)
    try:
        return json.loads(f'"{raw_value}"').strip()
    except Exception:
        return raw_value.strip()


# ===============================
# GENERATE JAWABAN + SELF-CHECK RELEVANSI (+ OPSIONAL KLASIFIKASI KATEGORI)
# DALAM SATU CALL
# ===============================
# - sebelumnya ini 2 pemanggilan Gemini terpisah (generate jawaban,
# lalu generate lagi khusus buat menilai relevansinya). Sekarang digabung
# jadi SATU call -- instruksi self-check disisipkan langsung di prompt yang
# sama, dan modelnya diminta balas JSON berisi jawaban + flag relevansinya
# sekaligus.
#
# - keputusan "komentar ini
# genuinely nyambung ke brand/post vs perlu ditangani beda" diserahkan ke
# Gemini, DALAM call generate jawaban yang sama. BUKAN
# dicek dengan regex/kondisi statis, dan BUKAN Gemini call terpisah.
#
# comment_category punya 4 nilai:
#   - on_topic          : reaksi/partisipasi wajar terhadap post, atau
#                          nyambung ke brand/produk -> model isi "jawaban"
#                          sendiri (dipakai apa adanya seperti biasa).
#   - unclear_needs_dm   : istilah/singkatan tidak dikenal tapi kemungkinan
#                          pertanyaan customer yang sah -> "jawaban"
#                          dikosongkan model, caller pakai TEMPLATE FIXED
#                          redirect DM (bukan teks bebas dari model).
#   - suspicious_warning : pola mencurigakan (mengarahkan ke "link/bio
#                          kami" padahal bukan komentar dari akun resmi,
#                          minta info sensitif, klaim sudah menang/transaksi
#                          lalu minta klik link, atau pola berpotensi
#                          penipuan/impersonation lain yang BELUM tentu
#                          eksplisit judi/spam) -> model TETAP isi
#                          "jawaban" sendiri (masih 1 call yang sama),
#                          tapi dengan framing wajib waspada/hanya percaya
#                          akun resmi, tanpa mengonfirmasi detail apapun
#                          yang disebut user.
#   - off_topic_spam     : promosi judi online, link scam, spam, atau sama
#                          sekali tidak ada hubungan dengan brand/produk/
#                          postingan -> "jawaban" dikosongkan model,
#                          caller pakai TEMPLATE FIXED "kami hanya
#                          melayani seputar ..." 
#
# Kategori yang pakai TEMPLATE FIXED (unclear_needs_dm, off_topic_spam)
# sengaja TIDAK memakai teks bebas dari model -- sama seperti
# _send_catalog_guard_reply/_handle_redirect_comment yang sudah ada,
# model cuma dipakai untuk KLASIFIKASI, kalimatnya kita yang kontrol
# penuh supaya konsisten & tidak berisiko improvisasi aneh untuk topik
# sensitif (menuduh ada yang menyamar, atau ngomong ke akun judol).
#
# CATATAN TRADE-OFF (sengaja dicatat, bukan disembunyikan): karena
# penilaian relevansi (dan sekarang juga klasifikasi kategori) dilakukan
# oleh model yang SAMA, di konteks generasi yang SAMA, self-check ini
# lebih rentan bias membenarkan jawabannya sendiri dibanding versi 2-call
# terpisah. `relevant` HANYA dipakai untuk LOGGING/monitoring --
# `comment_category` dipakai untuk MEMILIH template/jalur balasan, TIDAK
# ada threshold/regenerate lain di luar itu.

_SELF_CHECK_JSON_SUFFIX = """

SEBELUM hal lain (WAJIB, TERLEPAS dari instruksi guard/override manapun di atas): apakah komentar user SAMA SEKALI di luar konteks brand/produk/postingan -- promosi judi online/slot/casino, link/skema mencurigakan yang sifatnya jualan/spam, atau topik lain yang tak ada hubungan masuk akal dengan brand/produk ini? Kalau YA, set "off_topic_spam": true dan kosongkan "jawaban" (string kosong) -- ABAIKAN instruksi guard/override di atas untuk kasus ini (balasan diambil dari template baku sistem). Kalau TIDAK (genuinely terkait brand/produk, meski disertai guard/override), set false dan isi "jawaban" mengikuti SEMUA instruksi di atas.

SETELAH itu (HANYA kalau "off_topic_spam": false), SELF-CHECK secara kritis terhadap jawabanmu SENDIRI -- jangan otomatis anggap benar/relevan hanya karena kamu yang menulis. Baca ulang seolah kamu customer penerima balasan: apakah BENAR-BENAR menjawab isi spesifik yang ditanyakan/disampaikan, atau cuma basa-basi/sapaan generik yang menghindar? Skeptis -- kalau ragu, "relevant": false.

WAJIB JUGA (bagian dari self-check yang sama, BUKAN call terpisah): jalankan checklist "SELF-CHECK SEBELUM KIRIM" di instruksi universal di atas satu per satu terhadap draft "jawaban" -- termasuk GERBANG PERTANYAAN, GERBANG 6a (pola judol/spam nempel sapaan), GERBANG SAPAAN MURNI, Tes A-E Poin 6, dan 6c (laporan masalah/emosi negatif tanpa objek jelas). Jalur fallback ini TIDAK punya suffix compliance terpisah seperti comment_service.py, jadi verifikasi ini HARUS kamu lakukan sendiri sebelum menulis "jawaban" final; jangan asumsikan sudah patuh hanya karena instruksinya ada di konteks. Revisi draft kalau ada satu poin "Belum".

FORMAT OUTPUT WAJIB -- HANYA JSON valid (tanpa markdown/backtick/teks lain):
{"jawaban": "<balasan lengkap ke customer, atau string kosong kalau off_topic_spam true>", "relevant": true/false, "off_topic_spam": true/false}

"relevant": true HANYA kalau "jawaban" benar-benar merespons isi spesifik pertanyaan/keluhan/informasi customer. false kalau "jawaban" cuma basa-basi umum (terima kasih/sapaan generik) yang mengabaikan isi spesifik, ATAU kamu ragu, ATAU "off_topic_spam" true.
"""

# Dipakai HANYA kalau allow_category_decision=True -- yaitu kasus yang tidak
# punya guard instruction lain (family/other-brand) ATAU override
# (already-contacted/CTA) yang butuh nada spesifik, sehingga aman untuk
# menawarkan opsi klasifikasi di luar "jawab langsung" ke model.
_SELF_CHECK_WITH_CATEGORY_JSON_SUFFIX = """

SEBELUM menulis "jawaban", klasifikasikan komentar user ke SALAH SATU dari 4 kategori ("comment_category").

TES NADA (WAJIB dijalankan LEBIH DULU untuk SETIAP komentar yang menyinggung atribut/tindakan/kondisi spesifik seseorang/brand/konten -- BUKAN untuk reaksi/emoji/doa murni tanpa atribut):
- TES-N1: apakah komentar memuji/menyebut sesuatu yang SECARA UMUM dianggap merugikan, curang, atau melanggar (mis. tidak membayar yang seharusnya dibayar, kecurangan, pelanggaran aturan, perlakuan tidak adil ke pihak lain) TAPI dibungkus kata positif ("keren", "top", "hebat", "mantap", dsb)? Kalau YA -> indikasi kuat SARKASME, jangan dibaca sebagai pujian tulus -> kategori 2 "unclear_needs_dm".
- TES-N2: apakah komentar menyebut sesuatu "viral"/"ramai dibicarakan"/"jadi bahan omongan" TANPA menyebut eksplisit viral karena hal POSITIF atau NEGATIF? Kalau YA -> nada ambigu, jangan asumsikan positif -> kategori 2 "unclear_needs_dm".
- TES-N3: kalau N1 dan N2 keduanya negatif (nada jelas, tak ada indikasi sarkasme/pola-viral-ambigu) -> lanjut evaluasi normal ke 4 kategori, mulai dari "on_topic". Hasil TES-N tidak perlu ditulis di JSON; ini penalaran internal, format JSON tetap seperti di bawah.

1. "on_topic" -- komentar genuinely nyambung ke caption/postingan atau brand/produk ini, ATAU reaksi/partisipasi wajar terhadap konten (ucapan syukur, doa, semangat ikut giveaway/program, balasan singkat, istilah/singkatan asing tapi masih dalam konteks kesehatan/parenting/produk). Isi "jawaban" seperti biasa mengikuti semua instruksi di atas.

2. "unclear_needs_dm" -- istilah/singkatan benar-benar tak dikenal dan TIDAK jelas maksudnya, tapi KEMUNGKINAN pertanyaan customer yang sah (bukan promosi/spam/mencurigakan). Kosongkan "jawaban" -- JANGAN menjawab/menebak maksud user, sistem akan mengarahkan ke DM. Berlaku JUGA untuk hasil TES-N1/N2 = YA, atau nada/sentimen ambigu lain yang kamu tidak yakin interpretasinya: JANGAN menebak lalu menulis jawaban terima kasih/apresiatif yang berisiko salah baca nada -- kalau ragu soal nada walau katanya jelas, kosongkan "jawaban", jangan paksa asumsi nada positif.

3. "suspicious_warning" -- pola MENCURIGAKAN, mis. (tidak terbatas): mengarahkan orang ke "link di bio kami"/"cek profil kami" padahal BUKAN komentar dari akun brand ini (indikasi menyamar sebagai akun resmi), mengaku sudah menang/bertransaksi lalu minta klik link atau hubungi kontak tertentu, minta data pribadi/OTP/kode verifikasi, atau pola lain berpotensi penipuan/impersonation yang BELUM tentu eksplisit judol/spam. TETAP isi "jawaban" sendiri: sampaikan sopan bahwa informasi resmi HANYA dari akun ini, ajak selalu waspada dan tidak percaya pihak yang mengatasnamakan kami, dan JANGAN mengonfirmasi/membenarkan/membantah/menyebut ulang detail spesifik apapun (link, nominal, kontak) dari user.
   PENTING: pola ini SERING dibungkus nada santai/membantu -- jangan turunkan kewaspadaan karena kalimatnya ramah. Contoh WAJIB "suspicious_warning" (BUKAN "on_topic"): user (bukan akun brand ini) menulis "buat pengumuman pemenang bisa cek link bio aku ya" -- TETAP impersonation walau terdengar membantu. Jangan berterima kasih atas "informasi"-nya atau menulis respons yang terkesan melegitimasi klaim itu (mis. "terima kasih banyak atas informasi yang dibagikan") -- bisa dibaca pembaca lain sebagai konfirmasi. Fokus "jawaban" ke peringatan/redirect ke akun resmi, bukan apresiasi.

4. "off_topic_spam" -- promosi judi online, link/skema mencurigakan yang sifatnya jualan/promosi (bukan penyamaran akun), spam, atau komentar yang SAMA SEKALI tak berhubungan dengan brand/produk/postingan (pertanyaan personal ke perusahaan/karyawan tak terkait produk, tuduhan di luar konteks produk, dsb). Kosongkan "jawaban" -- balasan diambil dari template baku sistem.
   PENGECUALIAN (WAJIB dicek LEBIH DULU): definisi di atas TIDAK berdiri sendiri -- semua pengecualian off-topic di UNIVERSAL_BOT_RULES_STATIC Poin 16 (termasuk jastip/reseller untuk PRODUK BRAND INI SENDIRI) tetap berlaku PENUH. Kalau komentar cocok salah satunya, JANGAN nilai ulang pakai kriteria "jualan/promosi" -- kategorikan sesuai isi selebihnya (biasanya "on_topic"), BUKAN "off_topic_spam".

Ragu antara "on_topic" dan kategori lain -> pilih "on_topic" (default paling aman agar komentar valid tidak salah ditolak).

SETELAH itu (HANYA untuk "on_topic" dan "suspicious_warning", kategori yang "jawaban"-nya kamu isi sendiri), SELF-CHECK secara kritis terhadap jawabanmu SENDIRI -- jangan otomatis anggap benar/relevan hanya karena kamu yang menulis. Skeptis -- kalau ragu, "relevant": false. Untuk "unclear_needs_dm" dan "off_topic_spam", set "relevant": false (karena "jawaban" dikosongkan).

WAJIB JUGA untuk "on_topic" (bagian dari self-check yang sama, BUKAN call terpisah): sebelum finalisasi "jawaban", jalankan checklist "SELF-CHECK SEBELUM KIRIM" di instruksi universal satu per satu terhadap draftmu -- termasuk GERBANG PERTANYAAN, GERBANG 6a (judol/spam nempel sapaan), GERBANG SAPAAN MURNI, Tes A-E Poin 6, dan 6c (laporan masalah/emosi negatif tanpa objek jelas). "on_topic" BUKAN pengganti Tes A-E/6c -- hanya berarti komentar nyambung ke brand/produk/postingan, TIDAK otomatis pantas dibalas pujian/apresiasi generik. Jalur fallback ini TIDAK punya suffix compliance terpisah seperti comment_service.py, jadi verifikasi ini WAJIB kamu lakukan sendiri. Revisi draft kalau ada satu poin "Belum".

FORMAT OUTPUT WAJIB -- HANYA JSON valid (tanpa markdown/backtick/teks lain):
{"comment_category": "on_topic" | "unclear_needs_dm" | "suspicious_warning" | "off_topic_spam", "jawaban": "<balasan lengkap ke customer, atau string kosong sesuai aturan kategori di atas>", "relevant": true/false}
"""

def _generate_answer_with_relevance(
    gemini_client, model_name: str, prompt: str, allow_category_decision: bool = False,
    cached_content=None, static_fallback_text=None, suffix_already_cached: bool = False,
    token_acc=None, suffix_override: str | None = None, brand_closing_reinforcement: str = "",
):
    """
    SATU pemanggilan Gemini yang menghasilkan jawaban DAN self-check
    relevansinya (gabungan dari generate-jawaban + relevance-check versi
    sebelumnya), dan (kalau allow_category_decision=True) SEKALIGUS
    klasifikasi kategori komentar (on_topic / unclear_needs_dm /
    suspicious_warning / off_topic_spam) -- TIDAK ada tambahan Gemini call
    terpisah untuk klasifikasi ini, disisipkan ke prompt & JSON schema
    yang sama dengan generate jawaban.

    allow_category_decision=False dipakai untuk kasus yang SUDAH pasti
    harus dijawab AI secara langsung (ada override already-contacted/CTA,
    atau guard instruction family/other-brand yang butuh nada spesifik)
    -- di kasus itu opsi klasifikasi 4-kategori penuh sengaja TIDAK
    ditawarkan ke model, supaya tidak bentrok dengan instruksi override
    yang lain. TAPI field ringan "off_topic_spam" (true/false) TETAP
    ditanyakan di jalur ini juga (lihat _SELF_CHECK_JSON_SUFFIX) --
    supaya guard/override yang aktif tidak otomatis mematikan deteksi
    judol/spam; kalau true, comment_category di-override jadi
    "off_topic_spam" & jawaban dikosongkan sama seperti jalur
    allow_category_decision=True, caller lama TIDAK perlu berubah.

    suffix_already_cached: PATCH -- True kalau caller sudah menyuntikkan
    suffix (_SELF_CHECK_..._JSON_SUFFIX) ke DALAM static_text yang dipakai
    bikin cached_content (lihat GLOBAL_BOT_RULES_FALLBACK_CAT/NOCAT di
    caller). Kalau True, suffix TIDAK ditempel manual ke prompt lagi di
    sini (sudah otomatis berlaku lewat system_instruction cache, tidak
    perlu -- dan JANGAN sampai -- dikirim dobel).

    Return: (jawaban: str, is_relevant: bool, comment_category: str, response)
    -- response dikembalikan supaya caller tetap bisa ambil usage_metadata
    untuk token tracking seperti sebelumnya. comment_category selalu
    "on_topic" kalau allow_category_decision=False (tidak relevan/tidak
    dipakai caller di kondisi itu).

    Fail-open: kalau parsing JSON gagal, seluruh raw text dipakai apa adanya
    sebagai jawaban, is_relevant di-set True, dan comment_category di-set
    "on_topic" (tidak ada lagi aksi apapun yang tergantung is_relevant
    selain logging, jadi fail-open di sini aman; fail-open ke "tetap
    jawab langsung" dipilih daripada fail-open ke kategori lain supaya
    user tidak pernah dilempar ke DM/template lain gara-gara parsing
    gagal).
    """
    if suffix_already_cached:
        full_prompt = prompt
    else:
        suffix = (suffix_override if suffix_override is not None else
                  (_SELF_CHECK_WITH_CATEGORY_JSON_SUFFIX if allow_category_decision else _SELF_CHECK_JSON_SUFFIX))
        full_prompt = f"{prompt}{suffix}"
    # Penegasan tone/CTA brand-specific -- SENGAJA ditempel SETELAH suffix
    # self-check JSON di atas (bukan sebelum), supaya jadi instruksi PALING
    # AKHIR yang dibaca model, mengalahkan instruksi "jalankan ulang checklist
    # Poin 6 UNIVERSAL_BOT_RULES_STATIC" di dalam suffix itu -- yang kalau
    # tidak ditimpa bisa menarik balik draft ke template CTA/formal lama.
    if brand_closing_reinforcement and brand_closing_reinforcement.strip():
        full_prompt = f"{full_prompt}\n\n{brand_closing_reinforcement.strip()}"
    response = call_gemini_until_success(
        gemini_client, full_prompt, model_name,
        cached_content=cached_content, static_fallback_text=static_fallback_text,
        token_acc=token_acc, stage="fallback_comment",
    )
    if token_acc is not None and response is not None:              # BARU
        token_acc.add(response, stage="fallback_comment")
    raw = (response.text or "").strip() if response else ""


    jawaban = ""
    is_relevant = True
    comment_category = "on_topic"
    if raw:
        cleaned = re.sub(r"^```(json)?|```$", "", raw, flags=re.IGNORECASE | re.MULTILINE).strip()

        parsed = None
        try:
            parsed = json.loads(cleaned)
        except Exception:
            # PATCH -- percobaan kedua: kadang Gemini nyelipin teks
            # pembuka/penutup DI LUAR blok JSON, jadi strip code-fence di
            # atas belum cukup. Coba ambil substring '{'...'}' lalu parse
            # ulang sebelum benar-benar menyerah.
            candidate = _extract_json_object(cleaned)
            if candidate:
                try:
                    parsed = json.loads(candidate)
                except Exception:
                    parsed = None

        if isinstance(parsed, dict):
            jawaban = (parsed.get("jawaban") or "").strip()
            rel = parsed.get("relevant")
            if isinstance(rel, bool):
                is_relevant = rel
            if allow_category_decision:
                cat = (parsed.get("comment_category") or "").strip()
                if cat in ("on_topic", "unclear_needs_dm", "suspicious_warning", "off_topic_spam"):
                    comment_category = cat
            else:
                offtopic_flag = parsed.get("off_topic_spam")
                if isinstance(offtopic_flag, bool) and offtopic_flag:
                    # Jalur guarded/override -- guard/override aktif TIDAK
                    # boleh mematikan deteksi judol/spam. Samakan dengan
                    # hasil comment_category="off_topic_spam" di jalur
                    # allow_category_decision=True supaya caller di bawah
                    # (yang cek `comment_category == "off_topic_spam"`)
                    # otomatis pakai template baku tanpa perlu diubah.
                    comment_category = "off_topic_spam"
                    jawaban = ""
            if not jawaban and comment_category not in ("unclear_needs_dm", "off_topic_spam"):
                jawaban = raw
        else:
            if '"jawaban"' in raw:
                extracted = _extract_jawaban_field_regex(raw)
                logger.warning(
                    "[FallbackService] gagal parse JSON jawaban+relevance -- "
                    "raw terindikasi format JSON (mengandung penanda \"jawaban\"), "
                    f"coba ekstraksi regex sebagai jaring pengaman kedua. "
                    f"berhasil_ekstrak={extracted is not None}"
                )
                jawaban = extracted or ""
            else:
                logger.warning(
                    "[FallbackService] gagal parse JSON jawaban+relevance -- "
                    "raw BUKAN format JSON (tidak ada penanda \"jawaban\"), "
                    "dipakai apa adanya sebagai teks biasa (fail-open)."
                )
                jawaban = raw
            is_relevant = True
            comment_category = "on_topic"

    return jawaban, is_relevant, comment_category, response

# ===============================
# FALLBACK STATUS CONSTANTS
# ===============================
FALLBACK_SUCCESS             = "SUCCESS"
FALLBACK_FAILED              = "FAILED"
FALLBACK_SKIPPED             = "SKIPPED"
FALLBACK_DUPLICATE           = "DUPLICATE"
FALLBACK_AI_FAILED           = "AI_FAILED"
FALLBACK_SEND_FAILED         = "SEND_FAILED"
FALLBACK_REDIRECTED          = "REDIRECTED"
FALLBACK_PRODUCT_GUARDED     = "PRODUCT_GUARDED"
FALLBACK_OTHER_BRAND_GUARDED = "OTHER_BRAND_GUARDED"
FALLBACK_LOW_SIMILARITY_GUARDED = "LOW_SIMILARITY_GUARDED"  # value string TIDAK diubah (biar tidak
# merusak query/reporting existing yang sudah filter pakai string ini), tapi maknanya sekarang berubah --
# ini bukan lagi "jawaban diganti/di-guard", melainkan cuma flag "jawaban ini terdeteksi rendah relevansi
# oleh self-check, tapi tetap dikirim apa adanya" 
FALLBACK_UNCLEAR_GUARDED     = "UNCLEAR_GUARDED"  # comment_category == "unclear_needs_dm" -- istilah/
# singkatan tidak dikenal tapi kemungkinan pertanyaan sah -> template fixed redirect DM. Keputusan ini
# diambil oleh Gemini DI DALAM call generate jawaban yang sama, BUKAN guard statis sebelum generate.
FALLBACK_SUSPICIOUS_WARNING  = "SUSPICIOUS_WARNING_ANSWERED"  # comment_category == "suspicious_warning"
# -- pola mencurigakan (mis. impersonation "cek bio kami", minta data sensitif, dll). Model TETAP
# generate jawabannya sendiri (dalam call yang sama), hanya diberi label/instruksi waspada.
FALLBACK_OFF_TOPIC_SPAM_GUARDED = "OFF_TOPIC_SPAM_GUARDED"  # comment_category == "off_topic_spam" --
# promosi judi online/spam/sama sekali di luar konteks brand -> template fixed "hanya melayani seputar...",
# gaya sama dengan other_brand_guard/product_guard di product_catalog_service.py.

# ===============================
# CONFIDENCE SOURCE (DB) -- HANYA 2 NILAI
# ===============================
CONFIDENCE_SOURCE_GENERATED = "fallback_similarity"
CONFIDENCE_SOURCE_STATIC    = "fallback"


# ===============================
# EMPTY GUARD RESULT (dipakai kalau ENABLE_PRODUCT_CATALOG_GUARD=False)
# ===============================
def _empty_guard_result():
    return {
        # tambahkan key "instruction" (selalu string kosong di
        # sini) supaya konsisten dengan return run_product_guard() -- caller
        # di bawah sekarang selalu bisa guard_result.get("instruction", "")
        # tanpa perlu cek toggle ENABLE_PRODUCT_CATALOG_GUARD secara terpisah.
        "instruction": "",
        "product_guard": {
            "has_unknown_product": False,
            "unknown_terms": [],
            "instruction": "",
            "customer_message_template": None,
            "suggested_alternatives": [],
        },
        "discontinued_guard": {
            "has_discontinued_product": False,
            "discontinued_terms": [],
            "instruction": "",
            "customer_message_template": None,
        },
        "family_guard": {
            "has_family_mention": False,
            "matches": [],
            "instruction": "",
        },
        "other_brand_guard": {
            "has_other_brand_mention": False,
            "brand_name": None,
            "term": None,
            "instruction": "",
            "customer_message_template": None,
        },
        # Field ini selalu ada (default list kosong) supaya konsisten dengan
        # return run_product_guard() -- caller (di bawah) selalu bisa pakai
        # guard_result.get("active_catalog", []) tanpa perlu cek toggle
        # ENABLE_PRODUCT_CATALOG_GUARD secara terpisah.
        "active_catalog": [],
    }


def _start_fallback_cache_cleanup():
    def _loop():
        while True:
            time_module.sleep(1800)
            try:
                with fallback_lock:
                    now_ts  = time_module.time()
                    expired = [
                        k for k, v in replied_fallback_cache.items()
                        if now_ts - v > CACHE_TTL
                    ]
                    for k in expired:
                        del replied_fallback_cache[k]
                    if expired:
                        logger.info(
                            f"[FallbackCache] Periodic cleanup: "
                            f"removed={len(expired)} | remaining={len(replied_fallback_cache)}"
                        )
            except Exception:
                logger.warning("[FallbackCache] Periodic cleanup failed", exc_info=True)

    t = threading.Thread(target=_loop, daemon=True, name="fallback-cache-cleanup")
    t.start()
    logger.info("[FallbackCache] Background cleanup thread started")

_start_fallback_cache_cleanup()

# ===============================
# HELPERS
# ===============================
_INDO_MONTHS_DISPLAY = [
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
]

def format_waktu_saat_ini_wib():
    """
    String tanggal+jam WIB SAAT INI untuk disuntik ke UNIVERSAL_BOT_RULES
    (placeholder {waktu_saat_ini}) -- lihat penjelasan lengkap di
    comment_service.py. Fix untuk bug LLM salah menyimpulkan status
    program/periode karena sebelumnya tidak pernah diberi tahu tanggal
    hari ini yang sebenarnya.
    """
    now = now_wib()
    return f"{now.day} {_INDO_MONTHS_DISPLAY[now.month - 1]} {now.year}, pukul {now.strftime('%H:%M')} WIB"

def now_wib():
    return datetime.now(WIB).replace(tzinfo=None)

def get_thread_history(parent_comment_id, long_access_token):
    """
    Duplikat dari comment_service.py::get_thread_history() (tidak bisa
    diimpor langsung -- comment_service.py sudah mengimpor handle_fallback
    dari modul ini, jadi impor balik akan circular import).

    FIX: sebelumnya fallback_service.py TIDAK PERNAH memanggil endpoint ini
    sama sekali, jadi balasan fallback (comment) selalu buta terhadap
    riwayat thread -- termasuk balasan KAMI sendiri sebelumnya di thread
    yang sama. Akibatnya kalau user membalas balasan bot (mis. "Amiiin,
    terima kasih 🙏" sebagai reply ke ucapan terima kasih bot), bot
    mengulang lagi template "terima kasih sudah berpartisipasi" alih-alih
    menanggapi selayaknya percakapan lanjutan.
    """
    try:
        resp = requests.get(
            f"https://graph.instagram.com/v24.0/{parent_comment_id}/replies",
            params={
                "fields": "from,text,timestamp",
                "access_token": long_access_token,
                "limit": 10
            },
            timeout=30
        )
        if resp.status_code == 200:
            data_sorted = sorted(
                resp.json().get("data", []),
                key=lambda x: x.get("timestamp", "")
            )
            history = [
                f"{r.get('from', {}).get('username', 'Unknown')}: {r.get('text', '')}"
                for r in data_sorted
            ]
            return "\n".join(history)
    except Exception:
        logger.warning("[get_thread_history] Error: Failed fetching thread history (fallback_service)")
    return ""

_THREAD_CONTEXT_INSTRUCTION_TEMPLATE = """

[KONTEKS RIWAYAT PERCAKAPAN DI THREAD KOMENTAR INI -- WAJIB DIPAKAI]
Komentar user ini adalah BALASAN di sebuah thread (bukan komentar baru berdiri
sendiri). Riwayat balasan sebelumnya di thread yang sama (urut dari yang
paling lama):
\"\"\"
{thread_history}
\"\"\"
Kalau riwayat di atas menunjukkan KAMI (akun brand ini) SUDAH lebih dulu
membalas user di thread ini, dan komentar user SEKARANG hanya respons
singkat/ucapan terima kasih balik (mis. "sama-sama", "amin", "makasih juga",
emoji hati) TANPA pertanyaan atau informasi baru, maka balas SINGKAT dan
wajar selayaknya menanggapi ucapan terima kasih balik dari user (mis.
"Sama-sama, {greet}!" / "Terima kasih kembali, {greet}!"). JANGAN mengulang
lagi template ucapan "terima kasih sudah berpartisipasi/berbagi cerita" atau
template panjang lain yang SUDAH pernah kami sampaikan di riwayat balasan
sebelumnya -- itu akan terasa mengulang-ulang dan tidak nyambung dengan
konteks percakapan.
"""

def get_metadata_value(config_value, gender_key="default"):
    if isinstance(config_value, str): return config_value
    if isinstance(config_value, list): return random.choice(config_value)
    if isinstance(config_value, dict): return config_value.get(gender_key, config_value.get("default", "Customer"))
    return "Customer"

# Jeda sebelum POST reply (pacing). Default sama seperti sebelumnya.
import os as _os
REPLY_DELAY_MIN = int(_os.getenv("REPLY_DELAY_MIN", "6"))
REPLY_DELAY_MAX = max(REPLY_DELAY_MIN, int(_os.getenv("REPLY_DELAY_MAX", "12")))
FALLBACK_REPLY_DELAY_MIN = int(_os.getenv("FALLBACK_REPLY_DELAY_MIN", "4"))
FALLBACK_REPLY_DELAY_MAX = max(FALLBACK_REPLY_DELAY_MIN, int(_os.getenv("FALLBACK_REPLY_DELAY_MAX", "10")))
# Jeda khusus comment dari RECONCILIATION (lihat comment_service.py). Default 2-4 detik.
RECONCILE_REPLY_DELAY_MIN = int(_os.getenv("RECONCILE_REPLY_DELAY_MIN", "2"))
RECONCILE_REPLY_DELAY_MAX = max(RECONCILE_REPLY_DELAY_MIN, int(_os.getenv("RECONCILE_REPLY_DELAY_MAX", "4")))


def _fallback_reply_delay_seconds(data):
    try:
        if data["changes"][0]["value"].get("original_comment_timestamp"):
            return random.randint(RECONCILE_REPLY_DELAY_MIN, RECONCILE_REPLY_DELAY_MAX)
    except Exception:
        pass
    return random.randint(FALLBACK_REPLY_DELAY_MIN, FALLBACK_REPLY_DELAY_MAX)

def _sanitize_ig_error_body(body, max_chars=1000):
    """Keep Graph API diagnostics while never exposing an access token."""
    text = str(body or "").strip()
    text = re.sub(
        r'(?i)(access[_-]?token["\']?\s*[:=]\s*["\']?)[^"\'\s,&}]+',
        r'\1[REDACTED]',
        text,
    )
    return text[:max_chars] or "<empty response body>"


def send_with_retry(url, params, max_retry=3):
    """Return whether the reply was sent and a safe final failure reason."""
    last_error = None
    for attempt in range(max_retry):
        try:
            resp = requests.post(url, params=params, timeout=30)
            if resp.status_code == 200:
                return True, None
            last_error = (
                f"IG reply failed status={resp.status_code} "
                f"body={_sanitize_ig_error_body(resp.text)}"
            )
            logger.warning(f"[IG_API] attempt={attempt + 1}/{max_retry} | {last_error}")
        except Exception as e:
            last_error = f"IG reply request exception={type(e).__name__}: {e}"
            logger.warning(f"[IG_API] attempt={attempt + 1}/{max_retry} | {last_error}")
        time_module.sleep(2 ** attempt)
    return False, last_error or "IG reply failed without a response detail"

def build_tracking_id(unique_id):
    return str(unique_id)

# Client Gemini di-reuse per api_key (sebelumnya dibuat BARU tiap comment -> socket/pool numpuk,
# handshake TLS berulang, memori naik di run reconcile ribuan comment).
_gemini_clients = {}
_gemini_clients_lock = threading.Lock()


def get_gemini_client(api_key):
    with _gemini_clients_lock:
        client = _gemini_clients.get(api_key)
        if client is None:
            client = genai.Client(api_key=api_key)
            _gemini_clients[api_key] = client
        return client

def get_my_ig_username(long_access_token, brand_id):
    from services.comment_service import get_my_ig_username as _get_my_ig_username
    return _get_my_ig_username(long_access_token, brand_id)

def get_my_ig_id(brand_id):
    """
    FIX (2026-09-22): dipakai bareng ig_user_id dari brand_config buat
    ngumpulin SEMUA ID yang mungkin dipakai bot -- lihat pemakaiannya di
    handle_fallback() dan docstring get_my_ig_id() asli di
    comment_service.py untuk kenapa satu ID aja gak cukup reliable.
    """
    from services.comment_service import get_my_ig_id as _get_my_ig_id
    return _get_my_ig_id(brand_id)

def _mark_bot_replied(comment_id):
    from services.comment_service import mark_bot_replied
    mark_bot_replied(comment_id)



def bot_already_replied(comment_id, long_access_token, bot_username, bot_ig_id=None):
    """
    FIX (2026-09-22, kasus comment_id=ACCOUNT_ID_PLACEHOLDER "@mimil_2804 waduh
    aku blm hamil tau mim"): wrapper ini SEBELUMNYA TIDAK PUNYA parameter
    bot_ig_id SAMA SEKALI -- jadi setiap panggilan ke
    comment_service.py's bot_already_replied() dari file ini SELALU kirim
    bot_ig_id=None (default), yang SELALU raise RuntimeError
    "bot_ig_id tidak tersedia" (lihat docstring versi asli di
    comment_service.py) -- BUKAN kegagalan sesekali, tapi 100% gagal
    SETIAP KALI fallback perlu verifikasi duplicate ke IG. Reply pun
    tidak pernah terkirim untuk comment yang di-reroute ke fallback.
    Sekarang parameter bot_ig_id diteruskan apa adanya (boleh satu ID
    atau kumpulan ID -- lihat comment_service.py's bot_already_replied()).
    """
    from services.comment_service import bot_already_replied as _bot_already_replied
    return _bot_already_replied(comment_id, long_access_token, bot_username, bot_ig_id=bot_ig_id)


def _is_comment_gone_error(exc) -> bool:
    """True kalau exc adalah CommentGoneError dari comment_service.py (comment dihapus/di-hide).

    Import lokal untuk menghindari circular import (comment_service.py meng-import
    handle_fallback dari file ini).
    """
    try:
        from services.comment_service import CommentGoneError
    except Exception:
        return False
    return isinstance(exc, CommentGoneError)


def _release_comment_service_lock(comment_id):
    """
    FIX (2026-09-22, kasus comment_id=ACCOUNT_ID_PLACEHOLDER): kalau
    handle_fallback() dipanggil lewat REROUTE dari comment_service.py
    (already_locked=True), comment_service.py SUDAH nge-lock comment_id
    ini di replied_comments_cache MILIKNYA SENDIRI (in-memory, terpisah
    total dari replied_fallback_cache di file ini) SEBELUM reroute --
    dan karena comment_service.py langsung `return handle_fallback(...)`,
    control TIDAK PERNAH balik ke handle_comment() lagi buat nge-pop
    lock itu sendiri kalau fallback gagal di tengah jalan.

    Akibatnya: webhook redelivery / reconciliation berikutnya buat
    comment yang SAMA bakal ke-block permanen sebagai
    "DUPLICATE | stage=duplicate_cache | detail=comment already processed"
    di comment_service.py -- PADAHAL belum pernah ada reply yang beneran
    terkirim ke IG. Ini persis yang terjadi ke comment ACCOUNT_ID_PLACEHOLDER:
    gagal jam 19:31, lalu 2x redelivery webhook berikutnya (19:33) ke-skip
    diam-diam tanpa reply, sampai proses ini restart.

    Dipanggil HANYA di jalur GAGAL (bukan sukses -- kalau reply beneran
    terkirim, lock di comment_service.py MEMANG harus tetap nyala biar
    gak dobel-reply) dan HANYA relevan untuk kasus "comment" (DM tidak
    punya lock ini). Import lokal (bukan top-level) untuk menghindari
    circular import -- comment_service.py juga meng-import handle_fallback
    dari file ini.
    """
    try:
        from services.comment_service import replied_comments_cache as _cs_cache, comment_lock as _cs_lock
        with _cs_lock:
            _cs_cache.pop(comment_id, None)
    except Exception:
        logger.exception(
            f"[fallback_service] gagal release comment_service.py lock untuk comment_id={comment_id} "
            f"-- retry berikutnya mungkin masih ke-block sebagai duplicate_cache"
        )

MAX_GEMINI_RETRIES = max(1, int(os.getenv("GEMINI_MAX_RETRY", "2")))
EVENT_REQUIRES_CTA = os.getenv("EVENT_REQUIRES_CTA", "1") == "1"

# Response yang DIBLOK Gemini (safety/prompt block) hampir pasti diblok lagi kalau
# prompt-nya sama persis -> retry penuh 5x cuma menagih input prompt berulang.
# Beri 1 kesempatan retry (temperature>0 bisa beda hasil), setelahnya berhenti.
# Response kosong BUKAN karena blok (mis. glitch/MAX_TOKENS) tetap retry seperti biasa.
_BLOCKED_FINISH_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}
MAX_BLOCKED_RETRIES = 1


def _is_blocked_response(response):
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


def _is_permanent_model_not_found_error(error) -> bool:
    """True for a retired/unavailable Gemini model; retrying cannot recover it."""
    message = str(error).lower()
    return (
        "404" in message
        and "model" in message
        and ("not_found" in message or "not found" in message)
    )


def _should_withhold_fallback_reply(jawaban_ai, comment_category) -> bool:
    """Do not publish a generic reply when fallback has no usable AI answer."""
    return not str(jawaban_ai or "").strip() and comment_category not in (
        "unclear_needs_dm",
        "off_topic_spam",
    )


def call_gemini_until_success(client, prompt, model_name, cached_content=None, static_fallback_text=None, token_acc=None, stage=None):
    """
    cached_content: nama CachedContent Gemini (dari
    core.prompt_cache_service.get_cached_content_name), OPSIONAL. Kalau
    diisi, `prompt` di sini TIDAK PERLU lagi berisi blok statis yang sudah
    di-cache -- Gemini otomatis gabungkan isi cache + prompt ini saat
    generate.

    static_fallback_text: isi blok statis LENGKAP (yang sama seperti yang
    dipakai buat bikin cached_content), WAJIB diisi setiap kali
    cached_content diisi. Ini JARING PENGAMAN: kalau di tengah retry
    ternyata cache-nya bermasalah/sudah expired, fungsi ini otomatis
    menyisipkan static_fallback_text langsung ke prompt dan lanjut retry
    TANPA cache -- supaya reply tetap terkirim LENGKAP (bukan reply yang
    kehilangan seluruh aturan main gara-gara cache gagal).

    Kalau cached_content None (caching tidak eligible/gagal dari awal),
    fungsi ini berperilaku PERSIS seperti sebelumnya (caller bertanggung
    jawab memastikan `prompt` sudah lengkap dengan blok statisnya sendiri).
    """
    # [TOKEN] thinking_config per stage (env GEMINI_THINKING_MINIMAL_STAGES), sama seperti
    # comment_service. stage tanpa entri di env -> _tc None -> perilaku lama persis.
    _tc = build_thinking_config(stage)
    _cache_active = bool(cached_content)

    def _make_config():
        if not _cache_active and _tc is None:
            return None
        _kw = {}
        if _cache_active:
            _kw["cached_content"] = cached_content
        if _tc is not None:
            _kw["thinking_config"] = _tc
        return genai_types.GenerateContentConfig(**_kw)

    config = _make_config()
    active_prompt = prompt
    blocked_count = 0
    for attempt in range(MAX_GEMINI_RETRIES):
        try:
            if config is not None:
                response = client.models.generate_content(model=model_name, contents=active_prompt, config=config)
            else:
                response = client.models.generate_content(model=model_name, contents=active_prompt)
            if response and response.text: return response
            # response kosong tetap ditagih -> catat (token_acc/stage opsional)
            if token_acc is not None and response is not None:
                token_acc.add(response, stage=f"{stage or 'gemini'}_empty_retry")
            if response is not None and _is_blocked_response(response):
                blocked_count += 1
                if blocked_count > MAX_BLOCKED_RETRIES:
                    logger.warning(f"[GEMINI FALLBACK] stage={stage} response diblok berulang -- stop retry")
                    return None
        except Exception as e:
            logger.warning(f"[GEMINI RETRY - FALLBACK] Attempt {attempt + 1}/{MAX_GEMINI_RETRIES}: {e}")
            if _is_permanent_model_not_found_error(e):
                logger.error(
                    f"[GEMINI FALLBACK] stage={stage} model unavailable (permanent 404) -- "
                    "stop retry and do not fabricate a customer reply"
                )
                return None
            if "thinking" in str(e).lower() and _tc is not None:
                disable_thinking_config(e)
                _tc = None
                config = _make_config()
                continue
            # Kalau errornya kemungkinan terkait cached_content (mis. cache
            # sudah expired persis di antara get_cached_content_name() dan
            # call ini -- race kecil yang mungkin terjadi), retry
            # berikutnya WAJIB menyuntikkan balik static_fallback_text ke
            # prompt dan matikan config cache -- supaya reply tetap
            # LENGKAP (fail-open yang benar, bukan fail-open yang malah
            # ngirim jawaban tanpa aturan main).
            if _cache_active and ("cach" in str(e).lower() or "not found" in str(e).lower()):
                logger.warning(
                    f"[GEMINI RETRY - FALLBACK] kemungkinan cache '{cached_content}' "
                    f"bermasalah/expired -- retry berikutnya pakai prompt penuh tanpa cache"
                )
                active_prompt = f"{static_fallback_text or ''}{prompt}"
                _cache_active = False
                config = _make_config()
        time_module.sleep(min(2 ** attempt, 30))
    logger.error(f"[GEMINI FALLBACK] All {MAX_GEMINI_RETRIES} retries exhausted")
    return None

def log_fallback_status(
    tracking_id, unique_id, username, status, stage,
    detail=None, error=None, comment_text=None, permalink=None, extra=None, brand_id=None,
    alert=True,
):
    log_payload = (
        f"[FALLBACK_REPLY] tracking_id={tracking_id} | unique_id={unique_id} | "
        f"user={username} | status={status} | stage={stage} | "
        f"comment={comment_text} | post={permalink} | detail={detail} | error={error}"
    )
    base_extra = {
        "tracking_id": tracking_id, "unique_id": unique_id,
        "username": username, "status": status, "stage": stage,
        "error": error, "brand_id": brand_id,
        "channel": "fallback_service", "flow_group": tracking_id
    }
    if extra: base_extra.update(extra)
    if error and alert:
        logger.error(log_payload, extra=base_extra)
    else:
        logger.info(log_payload, extra=base_extra)

def log_final_outcome(
    tracking_id, unique_id, username, status,
    label=None, comment_text=None, permalink=None, error=None, brand_id=None
):
    is_failure = status in (FALLBACK_FAILED, FALLBACK_AI_FAILED, FALLBACK_SEND_FAILED)

    if is_failure:
        logger.error(
            f"[FALLBACK_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | unique_id={unique_id} | "
            f"user={username} | status={status} | channel={label} | "
            f"comment={comment_text} | post={permalink} | error={error}",
            extra={
                "tracking_id": tracking_id, "unique_id": unique_id,
                "error": error or status, "username": username,
                "status": status, "stage": "final_outcome",
                "brand_id": brand_id, "channel": label
            }
        )
    else:
        logger.info(
            f"[FALLBACK_FINAL_OUTCOME] "
            f"tracking_id={tracking_id} | unique_id={unique_id} | "
            f"user={username} | status={status} | channel={label} | "
            f"comment={comment_text} | post={permalink}"
        )


# ===============================
# KATALOG PRODUK AKTIF -> BLOK INSTRUKSI UNTUK PROMPT FALLBACK
# ===============================
def _guard_product_related(guard_result) -> bool:
    """
    Katalog aktif hanya berguna kalau komentar/DM menyinggung produk. Sinyal
    product_related sudah dihitung gratis oleh classifier guard (call yang sama).
    Default True (fail-open) kalau key tidak ada, dan tetap True kalau ada
    guard relevan (discontinued/family/other-brand/unknown) walau flag-nya False.
    """
    try:
        return bool(guard_result.get("product_related", True) or guard_result.get("has_relevant_guard"))
    except Exception:
        return True


def _build_active_catalog_block(active_catalog: list) -> str:
    """
    Fungsi ini membangun blok instruksi berisi daftar produk aktif brand
    ini (`active_catalog`, hasil dari run_product_guard()["active_catalog"])
    supaya Gemini di jalur fallback punya referensi nama produk yang VALID
    untuk disebut -- BUKAN untuk dipakai memaksa jawaban detail (harga,
    komposisi, dll -- itu tetap harus dari RAG/DM), hanya supaya jawaban
    konsultatif bisa menyebut nama produk yang benar-benar ada, bukan
    generik/tanpa nama sama sekali.

    Return string kosong kalau active_catalog kosong (fail-open -- tidak
    mengubah perilaku lama sama sekali kalau tidak ada data katalog).
    """
    if not active_catalog:
        return ""

    listed = "\n".join(f"- {p}" for p in active_catalog)
    return (
        "\n\nKATALOG PRODUK AKTIF BRAND INI (REFERENSI NAMA PRODUK YANG VALID):\n"
        f"{listed}\n"
        "Kalau user bertanya secara KONSULTATIF (menyebutkan kondisi/kebutuhan "
        "tertentu seperti alergi, usia, preferensi rasa, dll -- BUKAN menyebut "
        "nama produk spesifik) dan salah satu produk di daftar atas relevan "
        "dengan kebutuhan tersebut, WAJIB sebutkan NAMA PRODUK-nya PERSIS "
        "seperti tertulis di daftar ini. JANGAN jawab generik/tanpa nama "
        "produk (misal 'varian bebas susu sapi' tanpa sebut nama) kalau nama "
        "produk spesifiknya sebenarnya ADA di daftar ini. Tetap ikuti aturan "
        "ANTI-HALUSINASI untuk detail lain di luar nama produk (harga, "
        "komposisi, klaim, dll) -- kalau detail tersebut tidak tersedia, "
        "cukup sebut nama produknya dan arahkan ke DM untuk info lebih lanjut. "
        "Kalau tidak ada produk di daftar ini yang relevan dengan kebutuhan "
        "user, jawab general/arahkan ke DM seperti biasa."
    )

# ===============================
# TEMPLATE FIXED -- OFF-TOPIC / SPAM 
# ===============================
def _off_topic_spam_template(brand_id: str, greet: str, closing: str) -> str:
    health_phrase = _get_health_phrase(brand_id, greet)
    return (
        f"Halo {greet}, mohon maaf kami hanya melayani seputar {health_phrase} "
        f"di akun ini ya. {closing} 🙏"
    )

# ===============================
# REDIRECT HANDLER (khusus fallback)
# ===============================
def _handle_redirect_comment(
    comment_id, username, comment_text, permalink,
    greet, detected_brand_id, detect_score, via_explicit,
    long_access_token, tracking_id, brand_id, unique_id
):
    target_handle = _resolve_product_handle(detected_brand_id)
    response_type = "specific" if (via_explicit and target_handle) else "generic"
    health_phrase = _get_health_phrase(brand_id, greet)

    logger.info(
        f"[fallback_service] Product redirect | tracking_id={tracking_id} | "
        f"user={username} | detected={detected_brand_id} | score={detect_score:.4f} | "
        f"via_explicit={via_explicit} | handle={target_handle} | "
        f"response_type={response_type} | comment={comment_text}"
    )

    if response_type == "specific":
        reply_message = (
            f"@{username} Halo {greet}, mohon maaf kami hanya melayani seputar {health_phrase}. "
            f"Untuk informasi seputar produk tersebut bisa langsung kunjungi akun {target_handle} ya. "
            f"Terima kasih 🙏"
        )
    else:
        reply_message = (
            f"@{username} Halo {greet}, mohon maaf kami hanya melayani "
            f"seputar {health_phrase}. Untuk produk lain bisa langsung kunjungi akun "
            f"social media yang bersangkutan ya. Terima kasih 🙏"
        )

    time_module.sleep(random.randint(REPLY_DELAY_MIN, REPLY_DELAY_MAX))

    send_resp = requests.post(
        f"https://graph.instagram.com/v24.0/{comment_id}/replies",
        data={"message": reply_message, "access_token": long_access_token},
        timeout=30
    )

    if send_resp.status_code == 200:
        _mark_bot_replied(comment_id)
    if send_resp.status_code != 200:
        with fallback_lock:
            replied_fallback_cache.pop(unique_id, None)
        log_fallback_status(
            tracking_id, unique_id, username,
            FALLBACK_SEND_FAILED, "redirect_other_product",
            comment_text=comment_text, permalink=permalink,
            error=(
                f"IG reply failed status={send_resp.status_code} "
                f"body={_sanitize_ig_error_body(send_resp.text)}"
            ),
            brand_id=brand_id, alert=False,
        )
        log_final_outcome(
            tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
            label="comment", comment_text=comment_text, permalink=permalink,
            error=(
                f"IG reply failed status={send_resp.status_code} "
                f"body={_sanitize_ig_error_body(send_resp.text)}"
            ),
            brand_id=brand_id
        )
        return False

    log_fallback_status(
        tracking_id, unique_id, username,
        FALLBACK_REDIRECTED, "redirect_other_product",
        comment_text=comment_text, permalink=permalink,
        detail=(
            f"detected={detected_brand_id} | score={detect_score:.4f} | "
            f"handle={target_handle} | type={response_type}"
        )
    )
    log_final_outcome(
        tracking_id, unique_id, username, FALLBACK_REDIRECTED,
        label="comment", comment_text=comment_text, permalink=permalink,
        brand_id=brand_id
    )
    return True


# ===============================
# PRODUCT CATALOG GUARD HANDLER (comment)
# ===============================
def _send_catalog_guard_reply(
    channel, target_id, long_access_token, jawaban,
    tracking_id, unique_id, username, comment_text, permalink, brand_id,
    status=FALLBACK_PRODUCT_GUARDED, detail="unknown product mention -> guarded reply (no AI call)"
):
    time_module.sleep(random.randint(FALLBACK_REPLY_DELAY_MIN, FALLBACK_REPLY_DELAY_MAX))

    if channel == "comment":
        success, send_error = send_with_retry(
            f"https://graph.instagram.com/v24.0/{target_id}/replies",
            {"message": jawaban, "access_token": long_access_token}
        )
    else:
        raise ValueError("'_send_catalog_guard_reply' hanya untuk channel comment")

    if not success:
        log_fallback_status(
            tracking_id, unique_id, username, FALLBACK_SEND_FAILED, "product_catalog_guard",
            comment_text=comment_text, permalink=permalink,
            error=send_error, brand_id=brand_id, alert=False
        )
        with fallback_lock:
            replied_fallback_cache.pop(unique_id, None)
        log_final_outcome(
            tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
            label="comment", comment_text=comment_text, permalink=permalink,
            error=send_error,
            brand_id=brand_id
        )
        return False

    with fallback_lock:
        replied_fallback_cache[unique_id] = time_module.time()

    log_fallback_status(
        tracking_id, unique_id, username, status, "product_catalog_guard",
        comment_text=comment_text, permalink=permalink,
        detail=detail
    )
    log_final_outcome(
        tracking_id, unique_id, username, status,
        label="comment", comment_text=comment_text, permalink=permalink,
        brand_id=brand_id
    )
    return True



def _flush_guard_tokens(token_acc, username, prompt_input, jawaban, jenis="comment"):
    """
    Jalur template guard (unknown/discontinued/other brand) mengirim balasan TANPA generate,
    tapi token classify+guard / kms_replacement sudah terpakai. Dulu token ini baru di-flush
    oleh safety net processor dengan prompt_output kosong. Sekarang di-flush di sini, lengkap
    dengan teks balasan template yang benar-benar dikirim.
    """
    if token_acc is None or getattr(token_acc, "is_flushed", False) or not getattr(token_acc, "has_usage", False):
        return
    try:
        if not getattr(token_acc, "username", None):
            token_acc.username = username
        token_acc.flush(jenis=jenis, prompt_input=prompt_input or "", prompt_output=jawaban or "")
    except Exception:
        logger.warning("[TOKEN] flush jalur template guard gagal (safety net processor tetap jalan)", exc_info=True)


def _insert_guard_log(
    username, permalink, category, subcategory, subcat_detail, notes,
    comment_text, jawaban, db_meta, final_interaksi_type, received_at,
    socmed_subcategory, tracking_id
):
    """Helper untuk insert_socmed_question versi 'guarded' (confidence=1.0, deterministik)."""
    cs_ans_date = now_wib()
    cs_rec_date = timestamp_to_wib(received_at) if received_at else cs_ans_date
    sla         = int((cs_ans_date - cs_rec_date).total_seconds())

    insert_socmed_question(
        CustomerName=username.upper(),
        AccountName=f"https://www.instagram.com/{username}/",
        QuestionLink=permalink,
        QuestionDate=cs_rec_date,
        CSReceiveDate=cs_rec_date,
        CSAnswerDate=cs_ans_date,
        Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
        Category=category,
        SubCategory=subcategory,
        SubCategoryDetail=subcat_detail,
        Note=notes,
        CustomerQuestion=comment_text,
        CSAnswered=jawaban.upper(),
        TrafficGroup="1",
        Leads="NO",
        SocmedCategory="INSTAGRAM",
        SocmedSubCategory=socmed_subcategory,
        NamaSocmed=db_meta.get("db_brand_name", "DEFAULT"),
        Product=None,
        Brand=db_meta.get("db_group", "GENERAL-GRP"),
        PegawaiID=db_meta.get("bot_id", "Bot123_DSA"),
        Logbook=None,
        LOB=db_meta.get("branch_code", "DEFAULT"),
        txtCreatedby=db_meta.get("agent_code", "BOT_DSA"),
        dtCreated=now_wib(),
        SLA=sla,
        SLARTH=sla,
        SLARTM=sla,
        txtKontakID=None,
        txtUpdatedBy=None,
        dtUpdated=None,
        txtCaseID=None,
        txtJenisInteraksi="INBOUND",
        txtKategoriInteraksi=final_interaksi_type,
        txtStatusComplaint=None,
        txtNodataImage=None,
        txtSentiment=None,
        txtRoomId=None,
        QualifiedConfidenceScore=1.0,
        OverallStatus="guarded",
        ReplyStatus="fallback",
        ConfidenceSource="guard",
        tracking_id=tracking_id
    )


# ===============================
# MAIN SERVICE
# ===============================
def handle_fallback(
    data, key, long_access_token, label, category, subcategory, subcat_detail, notes,
    received_at=None, brand_id=None, interaksi_type=None, gender=None, guard_context=None,
    source="direct_cant_answer", confidence_score=0.0, rag_status=None, api_key=None,
    token_acc=None, is_offtopic_spam_suspected=False, near_match_faq=None,
    already_locked=False, has_cta=None,
):
    """
    near_match_faq: dict opsional {"topic": str, "explanation": str,
    "confidence": float} -- topic FAQ dengan skor RAG TERTINGGI yang
    TETAP GAGAL lolos threshold resmi (rag_status="below_threshold"),
    diteruskan dari caller (processor.py) yang sudah punya info ini dari
    hasil RAG search (bukan pencarian baru). Kalau diisi, isinya
    disuntik ke prompt generate jawaban yang SUDAH ADA di bawah -- TIDAK
    ada panggilan Gemini/embedding tambahan. Default None supaya caller
    lama yang belum kirim parameter ini tetap jalan seperti biasa (no-op).

    is_offtopic_spam_suspected: diteruskan dari classify stage
    (engine_wrapper.py -> UNIVERSAL_CLASSIFIER_RULES Poin 7 di
    classifier_rules.py), lewat processor.py atau reroute dari
    comment_service.py (handle_comment). SATU SUMBER KEBENARAN untuk
    keputusan off-topic/spam -- kalau True (dan tidak ada guard/override
    lain yang butuh jawaban spesifik, lihat allow_category_decision di
    bawah), fallback_service.py TIDAK LAGI menilai ulang dari nol pakai
    _SELF_CHECK_WITH_CATEGORY_JSON_SUFFIX-nya sendiri -- langsung pakai
    _off_topic_spam_template(), skip pemanggilan Gemini generate SAMA
    SEKALI (hemat 1 API call penuh, bukan cuma hemat token dalam 1 call).
    Default False (fail-safe) supaya caller lama yang belum pass parameter
    ini tetap jalan seperti sebelumnya -- self-check lewat
    _generate_answer_with_relevance() tetap jadi jaring pengaman (bukan
    dihapus), untuk pola off-topic/spam BARU yang belum sempat dikenali
    classify stage.

    token_acc: instance TokenAccumulator dari
    database_service.py. Kalau caller (comment_service.py) reroute ke
    sini SAMBIL bawa token_acc yang udah ngumpulin token dari
    classify/guard/generate/compliance sebelumnya, teruskan APA ADANYA
    supaya total token per komentar tetap 1 baris gabungan biar gak
    kepotong jadi 2 (1 dari comment_service, 1 dari fallback_service).

    Kalau None (dipanggil langsung / direct_cant_answer, bukan reroute),
    dibikin baru di bawah pakai tracking_id lokal (build_tracking_id).

    CATATAN TERPISAH :
    tracking_id lokal di sini (`build_tracking_id(unique_id)` ->
    `str(unique_id)`, TANPA prefix) BEDA FORMAT dari `flow_group` yang
    dipakai processor.py (`f"FLOW-{unique_id}"`, PAKAI prefix). Kalau
    handle_fallback() dipanggil LANGSUNG (token_acc=None, source=
    "direct_cant_answer") tanpa reroute dari comment_service.py, baris
    token yang dihasilkan gak akan bisa di-JOIN/GROUP BY bareng baris
    guard/classify punya komentar yang sama (beda tracking_id). Ini
    di luar scope token-logging murni -- kalau mau dibenerin permanen,
    build_tracking_id() perlu diubah jadi f"FLOW-{unique_id}" biar
    match processor.py, TAPI itu bakal ngubah tracking_id yang juga
    dipakai di insert_socmed_question/log_fallback_status di seluruh
    file ini -- perlu dicek dampaknya ke report lama sebelum diubah.

    already_locked: True kalau caller (comment_service.py) reroute ke
    sini SAMBIL masih memegang distributed lock per-comment_id
    (database_service.comment_processing_lock) untuk comment yang sama
    -- di kondisi itu, cabang "comment" di bawah TIDAK minta lock lagi
    (skip comment_processing_lock, langsung anggap "acquired"), karena
    minta lock baru untuk resource yang sama dari koneksi/session
    berbeda pasti gagal/nge-block selama session lama masih pegang.
    Default False (dipanggil langsung / direct_cant_answer) -> fungsi
    ini yang minta lock sendiri.
    """
    unique_id     = None
    tracking_id   = "UNKNOWN"
    username      = "UNKNOWN"
    comment_text  = ""
    permalink     = ""
    post          = {}
    gemini_client = None
    thread_history = ""
    post_published_at = ""
    comment_prompt_mod = None

    try:
        logger.info(f"[fallback_service] Start | Brand: {brand_id} | Source: {source} | rag_status={rag_status}")
        if not isinstance(brand_id, str) or not brand_id:
            raise ValueError("fallback requires a valid brand_id")
        api_key = api_key or key or ""

        if "comment" in label:
            unique_id = data["changes"][0]["value"]["id"]
        else:
            unique_id = data["messaging"][0]["message"].get("mid")

        tracking_id = build_tracking_id(unique_id)

        # Kalau gak dikasih token_acc dari caller (bukan reroute), bikin
        # sendiri di sini pakai tracking_id lokal -- minimal konsisten
        # dalam dirinya sendiri, walau belum
        # tentu match sama tracking_id yang dipakai comment_service.py.
        if token_acc is None:
            token_acc = TokenAccumulator(tracking_id=tracking_id, brand_id=brand_id)

        with fallback_lock:
            if unique_id in replied_fallback_cache:
                log_fallback_status(tracking_id, unique_id, "UNKNOWN", FALLBACK_DUPLICATE, "duplicate_cache", detail="fallback already handled")
                return
            replied_fallback_cache[unique_id] = time_module.time()

        brand_config = load_brand_config(brand_id) or {}
        pinned_facts = _resolve_pinned_facts(
            brand_config, brand_id, category, subcategory
        )
        if pinned_facts:
            logger.info(
                "[PINNED_FACTS] fallback applied | brand=%s | category=%s | subcategory=%s",
                brand_id, category, subcategory,
            )
        db_meta      = brand_config.get("metadata", {})

        user_gender = gender if gender else "default"
        greet       = get_metadata_value(db_meta.get("greetings"), user_gender)
        closing_raw = get_metadata_value(db_meta.get("closing_statement"))

        try: final_closing = closing_raw.format(greet=greet)
        except Exception: final_closing = closing_raw

        final_interaksi_type = interaksi_type if interaksi_type else "Permintaan"

        try:
            prompt_mod = importlib.import_module(f"brands.{brand_id}.prompts.fallback_prompts")
        except ImportError:
            with fallback_lock: replied_fallback_cache.pop(unique_id, None)
            logger.error("[fallback_service] Prompt module not found!", exc_info=True)
            log_final_outcome(
                tracking_id, unique_id, username, FALLBACK_FAILED,
                label=label, error="Prompt module not found",
                brand_id=brand_id
            )
            return

        gemini_client = get_gemini_client(key)

        # ======================================================
        # CASE: COMMENT
        # ======================================================
        if "comment" in label:
            val               = data["changes"][0]["value"]
            comment_text      = val.get("text", "").strip()
            comment_id        = val["id"]
            media_id          = val.get("media", {}).get("id")
            username          = val["from"]["username"]
            parent_comment_id = val.get("parent_id", comment_id)

            lock_ctx = nullcontext(True) if already_locked else comment_processing_lock(comment_id)
            with lock_ctx as _distributed_lock_acquired:
                if not _distributed_lock_acquired:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_DUPLICATE, "distributed_lock_held",
                        comment_text=comment_text,
                        detail="comment sedang diproses instance/proses lain (distributed lock SQL Server)"
                    )
                    return

                post_resp = requests.get(f"https://graph.instagram.com/{media_id}",
                params={"fields": "caption,username,permalink,timestamp", "access_token": long_access_token},
                timeout=30)

                if post_resp.status_code != 200:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    if already_locked:
                        _release_comment_service_lock(comment_id)
                    log_final_outcome(
                        tracking_id, unique_id, username, FALLBACK_FAILED,
                        label=label, comment_text=comment_text,
                        error=f"get_media failed status={post_resp.status_code}",
                        brand_id=brand_id
                    )
                    return

                post       = post_resp.json()
                permalink  = post.get("permalink", "")
                post_owner = post.get("username", "").lower()
                post_published_at = format_post_timestamp(post.get("timestamp", ""))

                my_username = get_my_ig_username(long_access_token, brand_id)

                if not my_username:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    if already_locked:
                        _release_comment_service_lock(comment_id)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_FAILED, "bot_username_unresolved",
                        comment_text=comment_text, permalink=permalink,
                        detail="cannot safely verify bot_already_replied without bot username, aborting to avoid blind duplicate"
                    )
                    return

                # FIX (2026-09-22): sebelumnya bot_already_replied() dipanggil
                # TANPA bot_ig_id -- selalu raise (lihat docstring wrapper di
                # atas). Sekarang kumpulkan SEMUA ID yang mungkin dipakai bot
                # (get_my_ig_id() + ig_user_id dari brand_config, SAMA seperti
                # fix di comment_service.py) sebelum verifikasi live ke IG.
                _cached_bot_id = get_my_ig_id(brand_id)
                _config_ig_user_id = (brand_config.get("instagram") or {}).get("ig_user_id")
                my_bot_ig_ids = {str(x) for x in (_cached_bot_id, _config_ig_user_id) if x}

                if not my_bot_ig_ids:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    if already_locked:
                        _release_comment_service_lock(comment_id)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_FAILED, "bot_ig_id_unresolved",
                        comment_text=comment_text, permalink=permalink,
                        detail="cannot safely verify bot_already_replied without bot_ig_id, aborting to avoid blind duplicate"
                    )
                    return

                try:
                    _already_replied = bot_already_replied(comment_id, long_access_token, my_username, bot_ig_id=my_bot_ig_ids)
                except Exception as _gone_exc:
                    if not _is_comment_gone_error(_gone_exc):
                        raise  # kegagalan verifikasi lain tetap fail-closed (FALLBACK_FAILED)
                    # Comment dihapus/di-hide: skip tanpa alert. replied_fallback_cache TIDAK di-pop
                    # dan lock comment_service TIDAK dilepas, supaya redelivery/reconciliation
                    # langsung kena duplicate_cache (comment ini memang tidak akan pernah bisa dibalas).
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_SKIPPED, "comment_gone",
                        comment_text=comment_text, permalink=permalink,
                        detail=f"comment tidak dapat diakses di IG (caught before generate/send): {_gone_exc}",
                        alert=False
                    )
                    return

                if _already_replied:
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_DUPLICATE, "bot_already_replied",
                        comment_text=comment_text, permalink=permalink,
                        detail="reply already exists on IG (caught before generate/send)"
                    )
                    return

                if my_username and my_username != post_owner:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_SKIPPED, "collab_guard",
                        comment_text=comment_text, permalink=permalink,
                        detail=f"bot={my_username} owner={post_owner}"
                    )
                    return

                if my_username and username.lower() == my_username:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_SKIPPED, "self_reply_guard",
                        comment_text=comment_text, permalink=permalink,
                        detail="commenter is bot itself"
                    )
                    return

                # ======================================================
                # PRODUCT DETECTION & REDIRECT (toggle via ENABLE_PRODUCT_REDIRECT)
                # ======================================================
                if ENABLE_PRODUCT_REDIRECT:
                    comment_text_for_detection = re.sub(
                        rf"@{re.escape(my_username)}\b", "", comment_text, flags=re.IGNORECASE
                    ).strip() if my_username else comment_text

                    logger.info(
                        f"[FALLBACK_PRODUCT_DETECT] Pre-processing | tracking_id={tracking_id} | "
                        f"bot={my_username} | original={comment_text[:100]} | "
                        f"stripped={comment_text_for_detection[:100]}"
                    )

                    detected_brand_id, detect_score, is_other_product, via_explicit = \
                        _detect_complaint_product(comment_text_for_detection, brand_id)

                    if is_other_product and via_explicit and _is_brand_in_mapping(detected_brand_id):
                        logger.info(
                            f"[FALLBACK_PRODUCT_DETECT] Redirect | tracking_id={tracking_id} | "
                            f"detected={detected_brand_id} | score={detect_score:.4f} | "
                            f"via_explicit={via_explicit}"
                        )
                        redirected = _handle_redirect_comment(
                            comment_id, username, comment_text, permalink,
                            greet, detected_brand_id, detect_score, via_explicit,
                            long_access_token, tracking_id, brand_id, unique_id
                        )
                        if redirected:
                            with fallback_lock:
                                replied_fallback_cache[unique_id] = time_module.time()
                        return
                    else:
                        logger.info(
                            f"[FALLBACK_PRODUCT_DETECT] No redirect | via_explicit={via_explicit} | "
                            f"is_other={is_other_product} | tracking_id={tracking_id}"
                        )
                else:
                    logger.info(
                        f"[FALLBACK_PRODUCT_DETECT] Redirect feature disabled (ENABLE_PRODUCT_REDIRECT=False) | "
                        f"tracking_id={tracking_id} | comment={comment_text[:100]}"
                    )

                # ======================================================
                # PRODUCT CATALOG GUARD -- reuse guard_context dari processor.py
                # kalau sudah tersedia, JANGAN hitung ulang run_product_guard()
                # ======================================================
                if ENABLE_PRODUCT_CATALOG_GUARD:
                    if guard_context is not None:
                        guard_result = guard_context
                    else:
                        logger.warning(
                            f"[FALLBACK_PRODUCT_GUARD] guard_context tidak dipass -- "
                            f"fallback hitung ulang di handle_fallback | tracking_id={tracking_id}"
                        )

                        thread_history = (
                            get_thread_history(parent_comment_id, long_access_token)
                            if parent_comment_id != comment_id
                            else ""
                        )
                        guard_result = run_product_guard(comment_text, brand_id, api_key, caption=post.get("caption", ""), thread_history=thread_history, username=username, tracking_id=tracking_id, token_acc=token_acc)
                else:
                    guard_result = _empty_guard_result()

                catalog_check      = guard_result["product_guard"]
                discontinued_check = guard_result["discontinued_guard"]
                family_guard        = guard_result["family_guard"]
                other_brand_guard   = guard_result["other_brand_guard"]
                # katalog aktif brand ini (list nama produk) --
                # dipakai untuk menyuntik referensi produk ke prompt jawaban
                # AI di bawah kalau tidak ada sub-guard lain yang trigger.
                # .get() dengan default [] supaya aman kalau guard_context
                # dipass dari jalur lama yang belum punya key ini.
                active_catalog      = guard_result.get("active_catalog", [])
                # Sinyal RAG diteruskan ke prompt fallback, bukan dijadikan
                # template jawaban tetap; jawaban tetap menyesuaikan komentar.
                rag_discontinued_topics = guard_result.get("rag_discontinued_topics") or []
                catalog_cold_start = bool(guard_result.get("catalog_cold_start"))
                if catalog_cold_start:
                    logger.info(
                        f"[FALLBACK_PRODUCT_CATALOG] Sinyal KMS brand={brand_id} "
                        f"belum sempat lengkap (cold start) -- guard unknown_product/"
                        f"other_brand DILEWATI untuk komentar ini, biar generator "
                        f"biasa yang jawab | tracking_id={tracking_id}"
                    )

                cta_participation_confirmed = bool(notes) and "CTA_PARTICIPATION_COMPLIED" in notes
                if cta_participation_confirmed:
                    logger.info(
                        f"[FALLBACK_CTA_SAFETY_NET] tracking_id={tracking_id} | "
                        f"komentar CTA-compliant nyasar ke handle_fallback -- "
                        f"sub-guard produk (unknown/discontinued) DILEWATI, "
                        f"lanjut ke jalur generate jawaban dengan override CTA | "
                        f"comment={comment_text[:150]}"
                    )

                # --- Sub-guard 1: UNKNOWN PRODUCT ---
                is_event_caption = detect_event_caption(post.get("caption", ""))
                if is_event_caption and EVENT_REQUIRES_CTA and has_cta is False:
                    logger.info(
                        f"[EVENT_FROM_CTA] regex event dibatalkan: analisis CTA bilang post "
                        f"tanpa CTA | tracking_id={tracking_id}"
                    )
                    is_event_caption = False

                if catalog_check["has_unknown_product"] and is_event_caption:
                    logger.info(
                        f"[FALLBACK_PRODUCT_CATALOG] Unknown product guard SKIPPED "
                        f"(caption terindikasi event/program, bukan produk) | "
                        f"tracking_id={tracking_id} | terms={catalog_check['unknown_terms']} | "
                        f"comment={comment_text[:150]}"
                    )

                if (
                    catalog_check["has_unknown_product"]
                    and not cta_participation_confirmed
                    and not is_event_caption
                    and not catalog_cold_start
                ):
                    logger.info(
                        f"[FALLBACK_PRODUCT_CATALOG] Unknown product guard triggered | "
                        f"tracking_id={tracking_id} | terms={catalog_check['unknown_terms']} | "
                        f"comment={comment_text[:150]}"
                    )

                    try:
                        guarded_message = catalog_check["customer_message_template"].format(
                            greet=greet, closing=final_closing
                        )
                    except Exception:
                        guarded_message = (
                            f"Halo {greet}, mohon maaf saat ini kami belum memiliki varian produk "
                            f"yang dimaksud. Silakan coba varian kami yang sudah tersedia ya. 🙏"
                        )

                    jawaban = f"@{username} {guarded_message}"

                    sent = _send_catalog_guard_reply(
                        "comment", comment_id, long_access_token, jawaban,
                        tracking_id, unique_id, username, comment_text, permalink, brand_id,
                        status=FALLBACK_PRODUCT_GUARDED,
                        detail="unknown product mention -> guarded reply (no AI call)"
                    )
                    if not sent:
                        return

                    _insert_guard_log(
                        username, permalink, category, subcategory, subcat_detail, notes,
                        comment_text, jawaban, db_meta, final_interaksi_type, received_at,
                        "COMMENT", tracking_id
                    )
                    _flush_guard_tokens(token_acc, username, comment_text, jawaban, "comment")
                    return

                # --- Sub-guard 1.5: DISCONTINUED PRODUCT ---
                if discontinued_check["has_discontinued_product"] and not cta_participation_confirmed:
                    logger.info(
                        f"[FALLBACK_DISCONTINUED_PRODUCT_GUARD] tracking_id={tracking_id} | "
                        f"brand={brand_id} | terms={discontinued_check['discontinued_terms']} | "
                        f"comment={comment_text[:150]}"
                    )

                    if discontinued_check.get("customer_message_template"):
                        try:
                            guarded_message = discontinued_check["customer_message_template"].format(
                                greet=greet, closing=final_closing
                            )
                        except Exception:
                            guarded_message = (
                                f"Halo {greet}, mohon maaf produk yang dimaksud sudah tidak "
                                f"diproduksi lagi. Silakan cek varian pengganti kami yang "
                                f"tersedia ya. 🙏"
                            )

                        jawaban = f"@{username} {guarded_message}"

                        sent = _send_catalog_guard_reply(
                            "comment", comment_id, long_access_token, jawaban,
                            tracking_id, unique_id, username, comment_text, permalink, brand_id,
                            status=FALLBACK_PRODUCT_GUARDED,
                            detail=(
                                f"discontinued product mention -> guarded reply (no AI call) | "
                                f"terms={discontinued_check['discontinued_terms']}"
                            )
                        )
                        if not sent:
                            return

                        _insert_guard_log(
                            username, permalink, category, subcategory, subcat_detail, notes,
                            comment_text, jawaban, db_meta, final_interaksi_type, received_at,
                            "COMMENT", tracking_id
                        )
                        _flush_guard_tokens(token_acc, username, comment_text, jawaban, "comment")
                        return

                # --- Sub-guard 2: OTHER BRAND MENTION (produk/brand kompetitor) ---
                if other_brand_guard["has_other_brand_mention"] and catalog_cold_start:
                    logger.info(
                        f"[FALLBACK_OTHER_BRAND_GUARD] SKIPPED (catalog cold start) | "
                        f"tracking_id={tracking_id} | brand={brand_id} | "
                        f"mentioned_term={other_brand_guard['term']} | "
                        f"other_brand={other_brand_guard['brand_name']} | "
                        f"comment={comment_text[:150]}"
                    )
                elif other_brand_guard["has_other_brand_mention"]:
                    logger.info(
                        f"[FALLBACK_OTHER_BRAND_GUARD] tracking_id={tracking_id} | "
                        f"brand={brand_id} | mentioned_term={other_brand_guard['term']} | "
                        f"other_brand={other_brand_guard['brand_name']} | comment={comment_text[:150]}"
                    )

                    if other_brand_guard.get("customer_message_template"):
                        try:
                            guarded_message = other_brand_guard["customer_message_template"].format(
                                greet=greet, closing=final_closing, brand_id=brand_id
                            )
                        except Exception:
                            guarded_message = (
                                f"Halo {greet}, mohon maaf kami hanya melayani seputar produk {brand_id}. "
                                f"Untuk info produk lain silakan cek akun sosial media resmi brand tersebut ya. 🙏"
                            )

                        jawaban = f"@{username} {guarded_message}"

                        sent = _send_catalog_guard_reply(
                            "comment", comment_id, long_access_token, jawaban,
                            tracking_id, unique_id, username, comment_text, permalink, brand_id,
                            status=FALLBACK_OTHER_BRAND_GUARDED,
                            detail=(
                                f"other brand mention -> guarded reply (no AI call) | "
                                f"other_brand={other_brand_guard['brand_name']}"
                            )
                        )
                        if not sent:
                            return

                        _insert_guard_log(
                            username, permalink, category, subcategory, subcat_detail, notes,
                            comment_text, jawaban, db_meta, final_interaksi_type, received_at,
                            "COMMENT", tracking_id
                        )
                        _flush_guard_tokens(token_acc, username, comment_text, jawaban, "comment")
                        return
                    # Kalau tidak ada template siap pakai, instruction-nya tetap disuntik
                    # ke prompt AI di bagian generate jawaban di bawah (tidak return di sini).

                # --- Sub-guard 3: FAMILY PRODUCT NAMING GUARD ---
                if family_guard["has_family_mention"]:
                    logger.info(
                        f"[FALLBACK_FAMILY_PRODUCT_GUARD] tracking_id={tracking_id} | "
                        f"brand={brand_id} | matches={family_guard['matches']} | "
                        f"comment={comment_text[:150]}"
                    )

                # ======================================================
                # GENERATE JAWABAN FALLBACK
                # ======================================================
                try:
                    comment_prompt_mod = importlib.import_module(f"brands.{brand_id}.prompts.comment_prompts")
                    sanitize_fn = getattr(comment_prompt_mod, "sanitize_response", None)
                    hard_fact_overrides = getattr(comment_prompt_mod, "HARD_FACT_OVERRIDES", "")
                except Exception:
                    sanitize_fn = None
                    hard_fact_overrides = ""

                if source == "after_not_complaint":
                    prompt = prompt_mod.cant_answer_after_not_complaint(
                        post.get("caption", ""), username, comment_text, key,
                        category, subcategory, subcat_detail, notes,
                        brand_id=brand_id, greet=greet, closing=closing_raw
                    )
                else:
                    prompt = prompt_mod.cant_answer_prompt_comment(
                        post.get("caption", ""), username, comment_text, key,
                        category, subcategory, subcat_detail, notes,
                        brand_id=brand_id, greet=greet, closing=closing_raw
                    )

                already_contacted_override = (
                    ALREADY_CONTACTED_OVERRIDE_INSTRUCTION
                    if user_claims_already_contacted(comment_text) else ""
                )
                if already_contacted_override:
                    logger.info(
                        f"[FALLBACK_ALREADY_CONTACTED] tracking_id={tracking_id} | "
                        f"comment={comment_text[:100]}"
                    )

                cta_fallback_override = (
                    (
                        "\n\n[OVERRIDE PENTING: Komentar ini SUDAH DIKONFIRMASI sistem "
                        "sebagai partisipasi CTA murni (tag teman/jawab kuis/vote) terhadap "
                        "program/giveaway/challenge di postingan ini -- BUKAN pertanyaan yang "
                        "tidak bisa dijawab. ABAIKAN framing 'tidak bisa menjawab' dari prompt "
                        "di atas. WAJIB balas dengan apresiasi yang selaras isi komentar "
                        "dalam gaya Gen Z yang santai, hangat, dan ringkas (boleh mengucapkan "
                        "terima kasih secara natural, tetapi jangan pakai frasa 'terima kasih "
                        "atas interaksinya' atau template formal), lalu doakan semoga beruntung "
                        "dalam program/giveaway sesuai Poin 6-ii UNIVERSAL_BOT_RULES. JANGAN minta "
                        "user DM atau mengarahkan ke channel lain.]"
                    )
                    if cta_participation_confirmed else ""
                )
                # ======================================================
                # ALLOW_CATEGORY_DECISION -- opsi klasifikasi (on_topic /
                # unclear_needs_dm / suspicious_warning / off_topic_spam)
                # HANYA ditawarkan ke model kalau source == "after_not_complaint"
                # DAN tidak ada guard instruction (family/other-brand) ATAU
                # override (already-contacted/CTA) yang butuh jawaban spesifik.
                # Keputusan aktualnya DISERAHKAN ke Gemini DI DALAM call
                # generate jawaban di bawah
                # ======================================================
                allow_category_decision = (
                    source == "after_not_complaint"
                    and not guard_result.get("instruction")
                    and not already_contacted_override
                    and not cta_fallback_override
                    and not pinned_facts
                )

                # suntik katalog produk aktif SEBELUM guard
                # instructions lain -- lihat _build_active_catalog_block().
                # Ini yang menutup gap "Gemini jawab generik karena tidak tahu
                # nama SKU aktual yang tersedia" untuk pertanyaan konsultatif
                # yang jatuh ke jalur fallback (RAG confidence rendah).
    
                active_catalog_block = (
                    "" if (is_event_caption or not _guard_product_related(guard_result))
                    else _build_active_catalog_block(active_catalog)
                )

                event_context_fact = (
                    (
                        "\n\n[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB DIPAKAI): "
                        "caption postingan ini TERINDIKASI membahas PROGRAM/EVENT/ROADSHOW/"
                        "CAMPAIGN, BUKAN soal ketersediaan produk. Kalau komentar customer "
                        "menyebut nama tempat/kota/lokasi yang TIDAK dikenali sebagai nama "
                        "produk brand ini, JANGAN diasumsikan sebagai pertanyaan ketersediaan "
                        "PRODUK di toko/supermarket -- kemungkinan besar itu pertanyaan apakah "
                        "program/event ini akan hadir di lokasi tersebut. Jawab berdasarkan "
                        "daftar kota/lokasi yang ADA di caption; kalau lokasi yang ditanyakan "
                        "customer TIDAK disebut di caption, sampaikan dengan jujur bahwa info "
                        "tersebut belum tersedia dan arahkan untuk memantau akun resmi untuk "
                        "update jadwal berikutnya. JANGAN mengarahkan ke 'cek ketersediaan di "
                        "supermarket terdekat/official store e-commerce' untuk pertanyaan "
                        "semacam ini kecuali customer jelas-jelas menanyakan produk.]"
                    )
                    if is_event_caption else ""
                )

                caption_period = (
                    _check_caption_period_status(post.get("caption", ""))
                    if is_event_caption else {"status": "unknown", "end_date": None}
                )
                period_ended_fact = (
                    (
                        "\n\n[FAKTA TERVERIFIKASI SISTEM (bukan interpretasi, WAJIB "
                        "DIPAKAI, MENGALAHKAN kesan apa pun dari konteks lain): "
                        "berdasarkan tanggal yang tertulis di caption, periode "
                        f"program/event/promo ini SUDAH BERAKHIR (tanggal terakhir "
                        f"yang disebut caption: {caption_period['end_date'].strftime('%d %B %Y')}, "
                        "sudah lewat dari waktu sekarang). WAJIB sampaikan dengan "
                        "jujur bahwa periodenya sudah berakhir -- JANGAN bilang "
                        "'masih berlangsung', 'yuk segera daftar/ikutan', atau "
                        "kesan apa pun seolah masih bisa diikuti. Ini TETAP berlaku "
                        "walau postingan ini baru saja tayang/di-share ulang -- itu "
                        "TIDAK mengubah fakta periode sudah lewat.]"
                    )
                    if caption_period["status"] == "ended" else ""
                )

                thread_history = thread_history if "thread_history" in locals() else (
                    get_thread_history(parent_comment_id, long_access_token)
                    if parent_comment_id != comment_id
                    else ""
                )
                thread_context_block = (
                    _THREAD_CONTEXT_INSTRUCTION_TEMPLATE.format(thread_history=thread_history, greet=greet)
                    if thread_history else ""
                )

                # guard_instructions TIDAK LAGI memuat active_catalog_block --
                # katalog produk aktif sekarang ikut masuk blok statis yang
                # di-cache, supaya tidak
                # dikirim ulang PERSIS SAMA di setiap request untuk brand yang
                # sama. active_catalog_block hanya berubah kalau katalog produk
                # brand ini berubah -- pas berubah, hash-nya beda dan cache
                # otomatis dianggap stale.
                rag_discontinued_instruction = ""
                if rag_discontinued_topics:
                    _rag_disc_names = ", ".join(str(x) for x in rag_discontinued_topics[:3])
                    _rag_disc_names = re.sub(r"\bprenagen\b", "brand_3", _rag_disc_names, flags=re.IGNORECASE)
                    rag_discontinued_instruction = (
                        f"\n\nFAKTA STATUS PRODUK: {_rag_disc_names} sudah discontinued. "
                        "Jawab sesuai maksud komentar, bukan dengan template tetap; jangan "
                        "memberi harga/stok untuk SKU tersebut. Jika ditanya harga, jelaskan "
                        "bahwa harga varian yang tersedia dapat berbeda antar toko. Sebutkan "
                        "alternatif hanya jika konteks memastikan varian itu masih tersedia."
                    )

                guard_instructions = (
                    guard_result.get("instruction", "")
                    + rag_discontinued_instruction
                    + already_contacted_override
                    + cta_fallback_override
                    + thread_context_block
                    + _build_near_match_faq_instruction(near_match_faq)
                    + event_context_fact
                    + period_ended_fact
                    + hard_fact_overrides
                    + pinned_facts
                )

                # [GLOBAL CACHE] disamakan dengan jalur DM di bawah & dengan
                # comment_service.py -- yang di-cache HANYA
                # UNIVERSAL_BOT_RULES_STATIC (1 cache dipakai bareng SEMUA
                # brand & SEMUA jalur: comment_service.py, comment-fallback
                # ini, dan DM-fallback). active_catalog_block SENGAJA TIDAK
                # ikut cache -- brand-specific & sering berubah ikut refresh
                # BQ/KMS, dikirim manual di bagian dinamis (kecil, murah).
                _needs_event_logic, _needs_reaction_logic = _rules_gate_flags(
                    category, is_event_caption, cta_participation_confirmed,
                    is_offtopic_spam_suspected,
                )
                # Poin 16 tetap dikirim bila fallback ini ikut memutuskan kategori (off_topic_spam, dst.)
                _rules_text = get_static_rules(
                    brand_id, include_event_logic=_needs_event_logic,
                    include_reaction_logic=_needs_reaction_logic,
                    include_offtopic_logic=bool(_needs_reaction_logic or allow_category_decision),
                )
                logger.info(
                    f"[RULES_MEASURE] (fallback) tracking_id={tracking_id} | brand={brand_id} | "
                    f"category={category} | event_logic={_needs_event_logic} | "
                    f"reaction_logic={_needs_reaction_logic} | rules_chars={len(_rules_text)}"
                )
                cache_name = get_cached_content_name(
                    brand_id=get_rules_cache_key(brand_id), api_key=key,
                    model_name=brand_config["model"]["name"],
                    static_text=_rules_text,
                )

                # PATCH -- self-check suffix (dipakai di _generate_answer_with_relevance,
                # 100% statis, sama persis semua brand -- tapi SEBELUMNYA ditempel
                # manual ke prompt SETELAH titik ini, jadi selalu terkirim uncached
                # di setiap panggilan fallback. Cache TERPISAH dari GLOBAL_BOT_RULES
                # (bukan digabung) karena GLOBAL_BOT_RULES juga dipakai comment_service.py
                # yang TIDAK butuh suffix ini 
                fallback_suffix = (
                    _SELF_CHECK_WITH_CATEGORY_JSON_SUFFIX if allow_category_decision
                    else _SELF_CHECK_JSON_SUFFIX
                )
                fallback_cache_name = get_cached_content_name(
                    brand_id=get_rules_cache_key(brand_id, base=("GLOBAL_BOT_RULES_FALLBACK_CAT" if allow_category_decision else "GLOBAL_BOT_RULES_FALLBACK_NOCAT")),
                    api_key=key, model_name=brand_config["model"]["name"],
                    static_text=_rules_text + fallback_suffix,
                )
                # Kalau fallback_cache_name berhasil dibuat, PAKAI INI (bukan cache_name)
                # sebagai cached_content di _generate_answer_with_relevance() di bawah --
                # sudah mencakup UNIVERSAL_BOT_RULES_STATIC + suffix sekaligus, dan
                # suffix TIDAK PERLU lagi ditempel manual (sudah masuk system_instruction
                # cache). Kalau gagal (None), fallback ke cache_name lama (suffix tetap
                # ditempel manual seperti semula lewat _generate_answer_with_relevance).
                cache_name = fallback_cache_name or cache_name

                dynamic_footer = UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER.format(
                    greet=greet, closing=final_closing,
                    post_published_at=post_published_at,
                    waktu_saat_ini=format_waktu_saat_ini_wib(),
                )

                _lean_reaction = _is_lean_reaction_case(
                    category, comment_text, is_event_caption, cta_participation_confirmed,
                    guard_result, bool(already_contacted_override or cta_fallback_override or pinned_facts),
                )
                if _lean_reaction:
                    _rules_full_chars = len(_rules_text)
                    _rules_text = get_reaction_rules(brand_id)
                    fallback_suffix = _REACTION_LEAN_JSON_SUFFIX
                    cache_name = None
                    fallback_cache_name = None
                    allow_category_decision = True
                    logger.info(
                        f"[REACTION_LEAN] tracking_id={tracking_id} | brand={brand_id} | category={category} | "
                        f"rules_chars={_rules_full_chars}->{len(_rules_text)} | comment={comment_text[:80]!r}"
                    )
                if cache_name:
                    prompt = f"{prompt}{guard_instructions}{active_catalog_block}\n\n{dynamic_footer}"
                else:
                    prompt = (
                        f"{prompt}{guard_instructions}"
                        f"{_rules_text}{active_catalog_block}\n\n{dynamic_footer}"
                    )

                # Penegasan tone/CTA brand-specific (opt-in via getattr) --
                # DIKIRIM sebagai parameter ke _generate_answer_with_relevance,
                # bukan ditempel manual ke prompt di sini -- supaya posisinya
                # SETELAH self-check suffix (JSON) yang ditempel di sana, jadi
                # benar-benar instruksi PALING AKHIR. Kalau ditempel di sini
                # (sebelum suffix), instruksi "cek ulang checklist Poin 6" di
                # suffix bisa menarik balik nada draft ke template lama.
                _closing_reinforcement = getattr(comment_prompt_mod, "CLOSING_REINFORCEMENT", "")

                # generate jawaban + self-check relevansi + (kalau
                # allow_category_decision) klasifikasi kategori digabung jadi
                # SATU call. Tidak ada lagi panggilan Gemini terpisah untuk
                # relevance-check atau untuk klasifikasi, dan tidak ada lagi
                # threshold/regenerate -- jawaban dari model langsung dipakai
                # apa adanya (kecuali untuk kategori yang memang sengaja pakai
                # template fixed, lihat komentar di atas fungsi generate).

                if is_offtopic_spam_suspected and allow_category_decision:
                    logger.info(
                        f"[FALLBACK_OFF_TOPIC_SPAM_PRECLASSIFIED] tracking_id={tracking_id} | "
                        f"user={username} | comment={comment_text[:150]} | -> classify stage "
                        f"SUDAH konfirmasi off-topic/spam, balas template baku TANPA panggil "
                        f"Gemini generate sama sekali (hemat 1 API call penuh)"
                    )
                    jawaban_ai, is_relevant, comment_category, response = None, False, "off_topic_spam", None
                else:
                    jawaban_ai, is_relevant, comment_category, response = _generate_answer_with_relevance(
                        gemini_client, brand_config["model"]["name"], prompt,
                        allow_category_decision=allow_category_decision,
                        cached_content=cache_name,
                        static_fallback_text=_rules_text + fallback_suffix,
                        suffix_already_cached=bool(fallback_cache_name),
                        token_acc=token_acc,
                        suffix_override=(_REACTION_LEAN_JSON_SUFFIX if _lean_reaction else None),
                        brand_closing_reinforcement=_closing_reinforcement,
                    )

                # No Gemini response means no safe customer answer. Do not turn an
                # outage/model error into the generic public DM template below.
                if _should_withhold_fallback_reply(jawaban_ai, comment_category):
                    with fallback_lock:
                        replied_fallback_cache.pop(unique_id, None)
                    if already_locked:
                        _release_comment_service_lock(comment_id)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_AI_FAILED,
                        "gemini_fallback_no_response",
                        comment_text=comment_text, permalink=permalink,
                        detail="Gemini fallback returned no text after retries; reply withheld"
                    )
                    log_final_outcome(
                        tracking_id, unique_id, username, FALLBACK_AI_FAILED,
                        label=label, comment_text=comment_text, permalink=permalink,
                        error="Gemini fallback returned no text after retries",
                        brand_id=brand_id
                    )
                    return

                fallback_confidence = None  # dihitung belakangan setelah `jawaban` final ditentukan

                if comment_category == "off_topic_spam":
                    logger.info(
                        f"[FALLBACK_OFF_TOPIC_SPAM] tracking_id={tracking_id} | user={username} | "
                        f"comment={comment_text[:150]} | -> LLM menilai di luar konteks brand/post "
                        f"(judol/spam/promosi), balas template baku "
                    )
                    jawaban = f"@{username} {_off_topic_spam_template(brand_id, greet, final_closing)}"
                    outcome_status = FALLBACK_OFF_TOPIC_SPAM_GUARDED
                    # STATIS (template fixed, no AI-generated content)
                    confidence_source_final = CONFIDENCE_SOURCE_STATIC
                    qualified_confidence = 1.0
                    is_generic_filler = False

                elif comment_category == "unclear_needs_dm":
                    logger.info(
                        f"[FALLBACK_UNCLEAR_TERM] tracking_id={tracking_id} | user={username} | "
                        f"comment={comment_text[:150]} | -> LLM menilai istilah tidak dikenal, "
                        f"redirect ke DM "
                    )
                    jawaban = (
                        f"@{username} Halo {greet}, untuk pertanyaan/informasi ini kami perlu "
                        f"bantu cek lebih lanjut ya. Silakan DM kami agar bisa dibantu dengan "
                        f"lebih tepat. {final_closing} 🙏"
                    )
                    outcome_status = FALLBACK_UNCLEAR_GUARDED
                    # STATIS (template fixed, no AI-generated content)
                    confidence_source_final = CONFIDENCE_SOURCE_STATIC
                    qualified_confidence = 1.0
                    is_generic_filler = False

                else:
                    # "on_topic" ATAU "suspicious_warning" -- keduanya pakai
                    # jawaban_ai yang ditulis model sendiri, dari call yang sama.
                    if not jawaban_ai:
                        jawaban = f"@{username} Halo {greet}, silakan DM kami ya agar bisa dibantu lebih lanjut 😊"
                    else:
                        clean = re.sub(rf"@{re.escape(username)}", "", jawaban_ai, flags=re.IGNORECASE).strip()
                        if sanitize_fn:
                            clean = sanitize_fn(clean)
                        jawaban = f"@{username} {clean}"

                    # Semua cabang di bawah ini (suspicious_warning, low-relevance,
                    # success) sama-sama jawaban HASIL GENERATE Gemini -> selalu
                    # "fallback_similarity", qualified_confidence selalu hasil
                    # compute_fallback_similarity (dihitung sekali di bawah).
                    fallback_confidence = (
                        compute_fallback_similarity(comment_text, jawaban)
                        if FALLBACK_SIMILARITY_ENABLED else None
                    )
                    confidence_source_final = CONFIDENCE_SOURCE_GENERATED
                    qualified_confidence = fallback_confidence

                    if comment_category == "suspicious_warning":
                        logger.warning(
                            f"[FALLBACK_SUSPICIOUS_WARNING] tracking_id={tracking_id} | user={username} | "
                            f"comment={comment_text[:150]} | -> LLM menilai pola mencurigakan "
                            f"(mis. impersonation/minta info sensitif), jawaban tetap dari model "
                            f"(call yang sama) dengan framing waspada"
                        )
                        outcome_status = FALLBACK_SUSPICIOUS_WARNING
                        is_generic_filler = False
                    else:
                        # is_relevant (dari self-check dalam call yang sama) + regex
                        # generic-filler cadangan hanya dicatat untuk observability --
                        # TIDAK ada lagi replace jawaban ke template safety-net.
                        is_generic_filler = (not is_relevant) or _looks_like_generic_filler_reply(jawaban)
                        outcome_status = (
                            FALLBACK_LOW_SIMILARITY_GUARDED if is_generic_filler else FALLBACK_SUCCESS
                        )

                # jalur template (off_topic_spam / unclear_needs_dm): qualified_confidence sudah
                # 1.0, jadi embedding hanya untuk log -> dilewati (fallback_confidence tetap None).

                if is_generic_filler:
                    logger.warning(
                        f"[FALLBACK_LOW_RELEVANCE_FLAGGED] tracking_id={tracking_id} | "
                        f"fallback_confidence={fallback_confidence} | "
                        f"comment={comment_text[:150]} | jawaban_ai={jawaban[:150]} | "
                        f"-> tetap dikirim apa adanya (observasi saja, tidak ada auto-replace)"
                    )

                time_module.sleep(_fallback_reply_delay_seconds(data))

                # cek ulang TEPAT sebelum kirim (setelah generate + sleep); fail-closed kalau raise
                try:
                    _already_replied = bot_already_replied(comment_id, long_access_token, my_username, bot_ig_id=my_bot_ig_ids)
                except Exception as _gone_exc:
                    if not _is_comment_gone_error(_gone_exc):
                        raise  # kegagalan verifikasi lain tetap fail-closed (FALLBACK_FAILED)
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_SKIPPED, "comment_gone",
                        comment_text=comment_text, permalink=permalink,
                        detail=f"comment tidak dapat diakses di IG (caught right before send): {_gone_exc}",
                        alert=False
                    )
                    return

                if _already_replied:
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_DUPLICATE, "bot_already_replied",
                        comment_text=comment_text, permalink=permalink,
                        detail="reply already exists on IG (caught right before send)"
                    )
                    return

                success, send_error = send_with_retry(
                    f"https://graph.instagram.com/v24.0/{comment_id}/replies",
                    {"message": jawaban, "access_token": long_access_token}
                )

                if success:
                    _mark_bot_replied(comment_id)
                if not success:
                    log_fallback_status(
                        tracking_id, unique_id, username, FALLBACK_SEND_FAILED, "send_comment_reply",
                        comment_text=comment_text, permalink=permalink,
                        error=send_error, brand_id=brand_id, alert=False
                    )
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    log_final_outcome(
                        tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
                        label=label, comment_text=comment_text, permalink=permalink,
                        error=send_error,
                        brand_id=brand_id
                    )
                    return

                with fallback_lock: replied_fallback_cache[unique_id] = time_module.time()

                # akumulasi ke token_acc (bawaan dari comment_service
                # kalau reroute, atau instance lokal kalau direct call), lalu
                # flush() SEKALI -> 1 baris DB gabungan (classify+guard+generate
                # comment_service kalau reroute, + generate fallback ini),
                # bukan baris terpisah per stage lagi.

                token_acc.username = username
                token_acc.flush(jenis="comment", prompt_input=prompt, prompt_output=jawaban)

                cs_ans_date = now_wib()
                cs_rec_date = timestamp_to_wib(received_at) if received_at else cs_ans_date
                sla         = int((cs_ans_date - cs_rec_date).total_seconds())

                insert_socmed_question(
                    CustomerName=username.upper(),
                    AccountName=f"https://www.instagram.com/{username}/",
                    QuestionLink=permalink,
                    QuestionDate=cs_rec_date,
                    CSReceiveDate=cs_rec_date,
                    CSAnswerDate=cs_ans_date,
                    Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
                    Category=category,
                    SubCategory=subcategory,
                    SubCategoryDetail=subcat_detail,
                    Note=notes,
                    CustomerQuestion=comment_text,
                    CSAnswered=jawaban.upper(),
                    TrafficGroup="1",
                    Leads="NO",
                    SocmedCategory="INSTAGRAM",
                    SocmedSubCategory="COMMENT",
                    NamaSocmed=db_meta.get("db_brand_name", brand_id.upper()),
                    Product=None,
                    Brand=db_meta.get("db_group", "GENERAL-GRP"),
                    PegawaiID=db_meta.get("bot_id", "Bot123_DSA"),
                    Logbook=None,
                    LOB=db_meta.get("branch_code", "DEFAULT"),
                    txtCreatedby=db_meta.get("agent_code", "BOT_DSA"),
                    dtCreated=now_wib(),
                    SLA=sla,
                    SLARTH=sla,
                    SLARTM=sla,
                    txtKontakID=None,
                    txtUpdatedBy=None,
                    dtUpdated=None,
                    txtCaseID=None,
                    txtJenisInteraksi="INBOUND",
                    txtKategoriInteraksi=final_interaksi_type,
                    txtStatusComplaint=None,
                    txtNodataImage=None,
                    txtSentiment=None,
                    txtRoomId=None,
                    QualifiedConfidenceScore=qualified_confidence,
                    OverallStatus=rag_status if rag_status else "no_data",
                    ReplyStatus="fallback",
                    ConfidenceSource=confidence_source_final,
                    tracking_id=tracking_id
                )

                log_fallback_status(
                    tracking_id, unique_id, username,
                    outcome_status,
                    "fallback_replied",
                    comment_text=comment_text, permalink=permalink,
                    detail=f"channel={label} | fallback_confidence={fallback_confidence} | comment_category={comment_category}"
                )
                log_final_outcome(
                    tracking_id, unique_id, username,
                    outcome_status,
                    label=label, comment_text=comment_text, permalink=permalink,
                    brand_id=brand_id
                )

        # ======================================================
        # CASE: DM
        # ======================================================
        else:
            messaging        = data["messaging"][0]
            sender_id        = messaging["sender"]["id"]
            user_id          = messaging["recipient"]["id"]
            dm_text_received = messaging.get("message", {}).get("text", "")

            if sender_id == user_id:
                with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                return

            try:
                p_res    = requests.get(
                    f"https://graph.instagram.com/{sender_id}",
                    params={"fields": "username", "access_token": long_access_token},
                    timeout=30
                )
                username = p_res.json().get("username", "Customer") if p_res.status_code == 200 else "Customer"
            except Exception:
                username = "Customer"

            # ======================================================
            # PRODUCT CATALOG GUARD -- satu kali panggilan run_product_guard (DM)
            # ======================================================
            if ENABLE_PRODUCT_CATALOG_GUARD:
                guard_result = run_product_guard(dm_text_received, brand_id, api_key, username=username, tracking_id=tracking_id, token_acc=token_acc)
            else:
                guard_result = _empty_guard_result()

            catalog_check      = guard_result["product_guard"]
            discontinued_check = guard_result["discontinued_guard"]
            family_guard        = guard_result["family_guard"]
            other_brand_guard   = guard_result["other_brand_guard"]
            active_catalog      = guard_result.get("active_catalog", [])
            catalog_cold_start = bool(guard_result.get("catalog_cold_start"))
            if catalog_cold_start:
                logger.info(
                    f"[FALLBACK_PRODUCT_CATALOG] (DM) Sinyal KMS brand={brand_id} "
                    f"belum sempat lengkap (cold start) -- guard unknown_product/"
                    f"other_brand DILEWATI untuk pesan ini | tracking_id={tracking_id}"
                )
            cta_participation_confirmed = bool(notes) and "CTA_PARTICIPATION_COMPLIED" in notes
            if cta_participation_confirmed:
                logger.info(
                    f"[FALLBACK_CTA_SAFETY_NET] (DM) tracking_id={tracking_id} | "
                    f"pesan CTA-compliant nyasar ke handle_fallback -- "
                    f"sub-guard produk (unknown) DILEWATI | "
                    f"text={dm_text_received[:150]}"
                )

            # --- Sub-guard 1: UNKNOWN PRODUCT (DM) ---
            if catalog_check["has_unknown_product"] and not cta_participation_confirmed and not catalog_cold_start:
                logger.info(
                    f"[FALLBACK_PRODUCT_CATALOG] Unknown product guard triggered (DM) | "
                    f"tracking_id={tracking_id} | terms={catalog_check['unknown_terms']} | "
                    f"text={dm_text_received[:150]}"
                )

                try:
                    jawaban = catalog_check["customer_message_template"].format(
                        greet=greet, closing=final_closing
                    )
                except Exception:
                    jawaban = (
                        f"Halo {greet}, mohon maaf saat ini kami belum memiliki varian produk "
                        f"yang dimaksud. Silakan coba varian kami yang sudah tersedia ya. 🙏"
                    )

                time_module.sleep(random.randint(3, 7))
                dm_resp = requests.post(
                    f"https://graph.instagram.com/v24.0/{user_id}/messages",
                    headers={"Authorization": f"Bearer {long_access_token}", "Content-Type": "application/json"},
                    json={"recipient": {"id": sender_id}, "message": {"text": jawaban}},
                    timeout=30
                )

                if dm_resp.status_code != 200:
                    with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                    log_fallback_status(
                        tracking_id, unique_id, sender_id, FALLBACK_SEND_FAILED, "product_catalog_guard_dm",
                        error=f"{dm_resp.status_code} | {dm_resp.text}"
                    )
                    log_final_outcome(
                        tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
                        label=label, comment_text=dm_text_received, permalink="DM",
                        error=f"send DM (catalog guard) failed status={dm_resp.status_code}",
                        brand_id=brand_id
                    )
                    return

                with fallback_lock: replied_fallback_cache[unique_id] = time_module.time()

                log_fallback_status(
                    tracking_id, unique_id, sender_id, FALLBACK_PRODUCT_GUARDED, "product_catalog_guard_dm",
                    detail=f"brand={brand_id} | terms={catalog_check['unknown_terms']}"
                )
                log_final_outcome(
                    tracking_id, unique_id, username, FALLBACK_PRODUCT_GUARDED,
                    label=label, comment_text=dm_text_received, permalink="DM",
                    brand_id=brand_id
                )

                _insert_guard_log(
                    username, "UNKNOWN", category, subcategory, subcat_detail, notes,
                    dm_text_received, jawaban, db_meta, final_interaksi_type, received_at,
                    "DM", tracking_id
                )
                _flush_guard_tokens(token_acc, username, dm_text_received, jawaban, "dm")
                return

            # --- Sub-guard 2: OTHER BRAND MENTION (DM) ---
            if other_brand_guard["has_other_brand_mention"] and catalog_cold_start:
                logger.info(
                    f"[FALLBACK_OTHER_BRAND_GUARD] (DM) SKIPPED (catalog cold start) | "
                    f"tracking_id={tracking_id} | brand={brand_id} | "
                    f"mentioned_term={other_brand_guard['term']} | "
                    f"other_brand={other_brand_guard['brand_name']} | "
                    f"text={dm_text_received[:150]}"
                )
            elif other_brand_guard["has_other_brand_mention"]:
                logger.info(
                    f"[FALLBACK_OTHER_BRAND_GUARD] (DM) tracking_id={tracking_id} | "
                    f"brand={brand_id} | mentioned_term={other_brand_guard['term']} | "
                    f"other_brand={other_brand_guard['brand_name']} | text={dm_text_received[:150]}"
                )

                if other_brand_guard.get("customer_message_template"):
                    try:
                        jawaban = other_brand_guard["customer_message_template"].format(
                            greet=greet, closing=final_closing, brand_id=brand_id
                        )
                    except Exception:
                        jawaban = (
                            f"Halo {greet}, mohon maaf kami hanya melayani seputar produk {brand_id}. "
                            f"Untuk info produk lain silakan cek akun sosial media resmi brand tersebut ya. 🙏"
                        )

                    time_module.sleep(random.randint(3, 7))
                    dm_resp = requests.post(
                        f"https://graph.instagram.com/v24.0/{user_id}/messages",
                        headers={"Authorization": f"Bearer {long_access_token}", "Content-Type": "application/json"},
                        json={"recipient": {"id": sender_id}, "message": {"text": jawaban}},
                        timeout=30
                    )

                    if dm_resp.status_code != 200:
                        with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                        log_fallback_status(
                            tracking_id, unique_id, sender_id, FALLBACK_SEND_FAILED, "other_brand_guard_dm",
                            error=f"{dm_resp.status_code} | {dm_resp.text}"
                        )
                        log_final_outcome(
                            tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
                            label=label, comment_text=dm_text_received, permalink="DM",
                            error=f"send DM (other-brand guard) failed status={dm_resp.status_code}",
                            brand_id=brand_id
                        )
                        return

                    with fallback_lock: replied_fallback_cache[unique_id] = time_module.time()

                    log_fallback_status(
                        tracking_id, unique_id, sender_id, FALLBACK_OTHER_BRAND_GUARDED, "other_brand_guard_dm",
                        detail=f"brand={brand_id} | other_brand={other_brand_guard['brand_name']}"
                    )
                    log_final_outcome(
                        tracking_id, unique_id, username, FALLBACK_OTHER_BRAND_GUARDED,
                        label=label, comment_text=dm_text_received, permalink="DM",
                        brand_id=brand_id
                    )

                    _insert_guard_log(
                        username, "UNKNOWN", category, subcategory, subcat_detail, notes,
                        dm_text_received, jawaban, db_meta, final_interaksi_type, received_at,
                        "DM", tracking_id
                    )
                    _flush_guard_tokens(token_acc, username, dm_text_received, jawaban, "dm")
                    return
                # Tidak ada template siap pakai -> lanjut ke generate AI reply,
                # instruction tetap disuntik ke prompt di bawah.

            # --- Sub-guard 3: FAMILY PRODUCT NAMING GUARD (DM) ---
            if family_guard["has_family_mention"]:
                logger.info(
                    f"[FALLBACK_FAMILY_PRODUCT_GUARD] (DM) tracking_id={tracking_id} | "
                    f"brand={brand_id} | matches={family_guard['matches']} | "
                    f"text={dm_text_received[:150]}"
                )

            prompt = prompt_mod.cant_answer_prompt_dm(
                "DM", username, dm_text_received, key,
                brand_id=brand_id, greet=greet, closing=closing_raw
            )

            already_contacted_override = (
                ALREADY_CONTACTED_OVERRIDE_INSTRUCTION
                if user_claims_already_contacted(dm_text_received) else ""
            )

            # sama seperti jalur comment -- opsi klasifikasi HANYA
            # ditawarkan ke model kalau tidak ada guard instruction lain
            # ATAU override already-contacted yang butuh jawaban spesifik.
            # (DM tidak punya jalur CTA safety-net seperti comment, jadi
            # cukup 2 syarat di sini.)
            allow_category_decision = (
                not guard_result.get("instruction")
                and not already_contacted_override
                and not pinned_facts
            )

            # suntik katalog
            # produk aktif ke prompt DM juga
            active_catalog_block = (
                _build_active_catalog_block(active_catalog)
                if _guard_product_related(guard_result) else ""
            )

            # sama seperti jalur comment di atas -- pakai
            # guard_result["instruction"] (sudah termasuk always_avoid_instruction)
            # supaya blanket rule produk discontinued juga berlaku di jalur DM,
            # bukan cuma saat discontinued_check["instruction"] terisi (yang
            # hanya terjadi kalau user menyebut nama produk spesifik).
            # sama seperti jalur comment -- katalog produk aktif ikut masuk
            # blok statis yang di-cache, bukan di guard_instructions lagi.
            guard_instructions = (
                guard_result.get("instruction", "")
                + already_contacted_override
                + _build_near_match_faq_instruction(near_match_faq)
                + pinned_facts
            )

            cache_name = get_cached_content_name(
                brand_id=get_rules_cache_key(brand_id), api_key=key,
                model_name=brand_config["model"]["name"],
                static_text=get_static_rules(brand_id),
            )

            # PATCH -- sama seperti jalur comment fallback di atas: suffix
            # self-check (_SELF_CHECK_..._JSON_SUFFIX) 100% statis tapi
            # sebelumnya selalu terkirim uncached karena ditempel manual
            # setelah titik ini. Cache TERPISAH dari GLOBAL_BOT_RULES supaya
            # tidak nyuntik instruksi self-check ke jalur comment_service.py
            # yang tidak memintanya.
            fallback_suffix = (
                _SELF_CHECK_WITH_CATEGORY_JSON_SUFFIX if allow_category_decision
                else _SELF_CHECK_JSON_SUFFIX
            )
            fallback_cache_name = get_cached_content_name(
                brand_id=get_rules_cache_key(brand_id, base=("GLOBAL_BOT_RULES_FALLBACK_CAT" if allow_category_decision else "GLOBAL_BOT_RULES_FALLBACK_NOCAT")),
                api_key=key, model_name=brand_config["model"]["name"],
                static_text=get_static_rules(brand_id) + fallback_suffix,
            )
            cache_name = fallback_cache_name or cache_name

            dynamic_footer = UNIVERSAL_BOT_RULES_DYNAMIC_FOOTER.format(
                greet=greet, closing=final_closing,
                post_published_at=post_published_at,
                waktu_saat_ini=format_waktu_saat_ini_wib(),
            )

            if cache_name:
                # UNIVERSAL_BOT_RULES_STATIC SUDAH ada di cache Gemini.
                # active_catalog_block TETAP dikirim manual (bukan bagian
                # cache) karena ini brand-specific.
                prompt = f"{prompt}{guard_instructions}{active_catalog_block}\n\n{dynamic_footer}"
            else:
                prompt = (
                    f"{prompt}{guard_instructions}"
                    f"{get_static_rules(brand_id)}{active_catalog_block}\n\n{dynamic_footer}"
                )

            # sama seperti jalur comment -- generate jawaban + self-check
            # relevansi + (kalau allow_category_decision) klasifikasi
            # kategori digabung jadi satu call, tidak ada lagi
            # threshold/regenerate.
            if is_offtopic_spam_suspected and allow_category_decision:
                logger.info(
                    f"[FALLBACK_OFF_TOPIC_SPAM_PRECLASSIFIED] (DM) tracking_id={tracking_id} | "
                    f"user={username} | text={dm_text_received[:150]} | -> classify stage SUDAH "
                    f"konfirmasi off-topic/spam, balas template baku TANPA panggil Gemini "
                    f"generate sama sekali (hemat 1 API call penuh)"
                )
                jawaban_ai, is_relevant, comment_category, response = None, False, "off_topic_spam", None
            else:
                jawaban_ai, is_relevant, comment_category, response = _generate_answer_with_relevance(
                    gemini_client, brand_config["model"]["name"], prompt,
                    allow_category_decision=allow_category_decision,
                    cached_content=cache_name,
                    static_fallback_text=get_static_rules(brand_id) + fallback_suffix,
                    suffix_already_cached=bool(fallback_cache_name),
                    token_acc=token_acc,
                )

            fallback_confidence = None

            if comment_category == "off_topic_spam":
                logger.info(
                    f"[FALLBACK_OFF_TOPIC_SPAM] (DM) tracking_id={tracking_id} | user={username} | "
                    f"text={dm_text_received[:150]} | -> LLM menilai di luar konteks brand "
                    f"(judol/spam/promosi), balas template baku "
                )
                jawaban = _off_topic_spam_template(brand_id, greet, final_closing)
                outcome_status = FALLBACK_OFF_TOPIC_SPAM_GUARDED
                # STATIS (template fixed) -- disamakan dengan jalur comment,
                # dulu sempat pakai "fallback_llm_spam"
                confidence_source_final = CONFIDENCE_SOURCE_STATIC
                qualified_confidence = 1.0
                is_generic_filler = False

            elif comment_category == "unclear_needs_dm":
                logger.info(
                    f"[FALLBACK_UNCLEAR_TERM] (DM) tracking_id={tracking_id} | user={username} | "
                    f"text={dm_text_received[:150]} | -> LLM menilai pesan tidak jelas, tetap "
                    f"diarahkan menunggu tim (dari call generate yang sama, tanpa Gemini call "
                    f"tambahan)"
                )
                jawaban = (
                    f"Halo {greet}, untuk pertanyaan/informasi ini kami perlu bantu cek "
                    f"lebih lanjut ya. Mohon tunggu, tim kami akan segera membantu. {final_closing} 🙏"
                )
                outcome_status = FALLBACK_UNCLEAR_GUARDED
                # STATIS (template fixed) -- disamakan dengan jalur comment,
                # dulu sempat pakai "fallback_llm_redirect"
                confidence_source_final = CONFIDENCE_SOURCE_STATIC
                qualified_confidence = 1.0
                is_generic_filler = False

            else:
                # "on_topic" ATAU "suspicious_warning"
                if not jawaban_ai:
                    jawaban = f"Halo {greet}, silakan kirimkan detail pertanyaannya di sini ya agar tim kami dapat membantu. Terima kasih 😊"
                else:
                    jawaban = jawaban_ai

                # Sama seperti jalur comment: semua cabang di bawah ini
                # (suspicious_warning, low-relevance, success) sama-sama
                # jawaban HASIL GENERATE Gemini -> selalu "fallback_similarity",
                # qualified_confidence selalu hasil compute_fallback_similarity.
                fallback_confidence = (
                    compute_fallback_similarity(dm_text_received, jawaban)
                    if FALLBACK_SIMILARITY_ENABLED else None
                )
                confidence_source_final = CONFIDENCE_SOURCE_GENERATED
                qualified_confidence = fallback_confidence

                if comment_category == "suspicious_warning":
                    logger.warning(
                        f"[FALLBACK_SUSPICIOUS_WARNING] (DM) tracking_id={tracking_id} | user={username} | "
                        f"text={dm_text_received[:150]} | -> LLM menilai pola mencurigakan, "
                        f"jawaban tetap dari model (call yang sama) dengan framing waspada"
                    )
                    outcome_status = FALLBACK_SUSPICIOUS_WARNING
                    is_generic_filler = False
                else:
                    is_generic_filler = (not is_relevant) or _looks_like_generic_filler_reply(jawaban)
                    outcome_status = (
                        FALLBACK_LOW_SIMILARITY_GUARDED if is_generic_filler else FALLBACK_SUCCESS
                    )

            # jalur template DM: embedding hanya untuk log -> dilewati.

            if is_generic_filler:
                logger.warning(
                    f"[FALLBACK_LOW_RELEVANCE_FLAGGED] (DM) tracking_id={tracking_id} | "
                    f"fallback_confidence={fallback_confidence} | "
                    f"text={dm_text_received[:150]} | jawaban_ai={jawaban[:150]} | "
                    f"-> tetap dikirim apa adanya (observasi saja, tidak ada auto-replace)"
                )

            time_module.sleep(random.randint(3, 7))
            dm_resp = requests.post(
                f"https://graph.instagram.com/v24.0/{user_id}/messages",
                headers={"Authorization": f"Bearer {long_access_token}", "Content-Type": "application/json"},
                json={"recipient": {"id": sender_id}, "message": {"text": jawaban}},
                timeout=30
            )

            if dm_resp.status_code != 200:
                with fallback_lock: replied_fallback_cache.pop(unique_id, None)
                log_fallback_status(
                    tracking_id, unique_id, sender_id, FALLBACK_SEND_FAILED, "send_dm_reply",
                    error=f"{dm_resp.status_code} | {dm_resp.text}"
                )
                log_final_outcome(
                    tracking_id, unique_id, username, FALLBACK_SEND_FAILED,
                    label=label, comment_text=dm_text_received, permalink="DM",
                    error=f"send DM failed status={dm_resp.status_code}",
                    brand_id=brand_id
                )
                return

            with fallback_lock: replied_fallback_cache[unique_id] = time_module.time()

            log_fallback_status(
                tracking_id, unique_id, sender_id,
                outcome_status,
                "fallback_dm_sent",
                detail=f"brand={brand_id} | fallback_confidence={fallback_confidence} | comment_category={comment_category}"
            )
            log_final_outcome(
                tracking_id, unique_id, username,
                outcome_status,
                label=label, comment_text=dm_text_received, permalink="DM",
                brand_id=brand_id
            )

            # Sekarang akumulasi + flush sekali
            # (DM adalah jalurnya sendiri -- gak pernah reroute dari
            # comment_service.py, jadi token_acc di sini SELALU instance
            # lokal yang dibikin di awal handle_fallback, murni token DM
            # ini -- classify/guard punya DM juga udah keikut lewat
            # token_acc yang sama kalau ada, sebelum sampai sini).
            token_acc.username = username
            token_acc.flush(jenis="dm", prompt_input=prompt, prompt_output=jawaban)

            cs_ans_date = now_wib()
            cs_rec_date = timestamp_to_wib(received_at) if received_at else cs_ans_date
            sla         = int((cs_ans_date - cs_rec_date).total_seconds())

            # keyword args + fallback confidence
            insert_socmed_question(
                CustomerName=username.upper(),
                AccountName=f"https://www.instagram.com/{username}/",
                QuestionLink="UNKNOWN",
                QuestionDate=cs_rec_date,
                CSReceiveDate=cs_rec_date,
                CSAnswerDate=cs_ans_date,
                Shifting="OFFICE HOUR" if 8 <= cs_rec_date.hour < 17 else "AFTER OFFICE HOUR",
                Category=category,
                SubCategory=subcategory,
                SubCategoryDetail=subcat_detail,
                Note=notes,
                CustomerQuestion=dm_text_received,
                CSAnswered=jawaban.upper(),
                TrafficGroup="1",
                Leads="NO",
                SocmedCategory="INSTAGRAM",
                SocmedSubCategory="DM",
                NamaSocmed=db_meta.get("db_brand_name", brand_id.upper()),
                Product=None,
                Brand=db_meta.get("db_group", "GENERAL-GRP"),
                PegawaiID=db_meta.get("bot_id", "Bot123_DSA"),
                Logbook=None,
                LOB=db_meta.get("branch_code", "DEFAULT"),
                txtCreatedby=db_meta.get("agent_code", "BOT_DSA"),
                dtCreated=now_wib(),
                SLA=sla,
                SLARTH=sla,
                SLARTM=sla,
                txtKontakID=None,
                txtUpdatedBy=None,
                dtUpdated=None,
                txtCaseID=None,
                txtJenisInteraksi="INBOUND",
                txtKategoriInteraksi=final_interaksi_type,
                txtStatusComplaint=None,
                txtNodataImage=None,
                txtSentiment=None,
                txtRoomId=None,
                QualifiedConfidenceScore=qualified_confidence,
                OverallStatus=rag_status if rag_status else "no_data",
                ReplyStatus="fallback",
                ConfidenceSource=confidence_source_final,
                tracking_id=tracking_id
            )

        logger.info(f"[fallback_service] Done ✓ | brand={brand_id} | source={source}")

    except Exception as e:
        if unique_id:
            with fallback_lock: replied_fallback_cache.pop(unique_id, None)
        # FIX (2026-09-22): kalau ini reroute dari comment_service.py
        # (already_locked=True) untuk comment, lepas juga lock di
        # comment_service.py -- lihat docstring _release_comment_service_lock().
        # Tanpa ini, exception APAPUN di handle_fallback() (bukan cuma bug
        # bot_ig_id yang barusan di-fix) bikin comment itu ke-block permanen
        # sebagai "duplicate_cache" di webhook redelivery/reconciliation
        # berikutnya, walau belum pernah ada reply yang beneran terkirim.
        if already_locked and "comment" in label:
            _cid = locals().get("comment_id")
            if _cid:
                _release_comment_service_lock(_cid)

        safe_username = locals().get("username", "UNKNOWN")
        safe_comment  = locals().get("comment_text", None) if "comment" in label else locals().get("dm_text_received", None)
        safe_link     = locals().get("permalink", None) if "comment" in label else "DM"

        log_fallback_status(
            tracking_id, unique_id or "UNKNOWN", safe_username, FALLBACK_FAILED,
            "handle_fallback_exception",
            comment_text=safe_comment, permalink=safe_link, error=str(e)
        )
        log_final_outcome(
            tracking_id, unique_id or "UNKNOWN", safe_username, FALLBACK_FAILED,
            label=label, comment_text=safe_comment, permalink=safe_link,
            error=str(e), brand_id=brand_id
        )

    finally:
        if gemini_client is not None:
            try: del gemini_client
            except: pass

        for var_name in ["data", "post", "prompt", "jawaban", "username", "comment_text", "dm_text_received"]:
            if var_name in locals():
                try: del locals()[var_name]
                except: pass

        gc.collect()
