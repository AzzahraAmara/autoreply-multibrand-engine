"""
UNIVERSAL_CLASSIFIER_RULES
============================
Aturan wajib yang berlaku untuk SEMUA brand di tahap KLASIFIKASI (Step 2 /
detect_complaint), terlepas dari isi brands/{brand_id}/prompts/classifier_prompts.py
masing-masing.

Analog dengan core/bot_rules.py (UNIVERSAL_BOT_RULES), tapi UNIVERSAL_BOT_RULES
berlaku di tahap GENERATION (comment_service.py, setelah kategori sudah
ditentukan), sedangkan UNIVERSAL_CLASSIFIER_RULES berlaku di tahap
KLASIFIKASI itu sendiri (engine_wrapper.py, sebelum kategori ditentukan).

Ini penting karena complaint_service.py TIDAK PERNAH memanggil LLM generation
untuk balasan standarnya (semua template fixed string) -- jadi kalau
classifier sudah salah nge-label suatu komentar candaan/reaksi konten
sebagai "complaint", tidak ada guard generation apapun di jalur complaint
yang bisa menyelamatkannya. Perbaikan HARUS terjadi di titik klasifikasi ini.

Cara pakai (di core/engine_wrapper.py, dalam detect_complaint()):

    from core.classifier_rules import UNIVERSAL_CLASSIFIER_RULES

    prompt = prompt_mod.complaint_or_not_prompt(text, caption)
    prompt = f"{prompt}\n\n{UNIVERSAL_CLASSIFIER_RULES}"

Ditaruh SETELAH prompt brand-specific supaya jadi instruksi paling akhir
yang dibaca model (bobot lebih kuat, gak ketimpa definisi kategori brand).
"""

import json
import logging
import os
import re
import threading
import time

logger = logging.getLogger(__name__)

UNIVERSAL_CLASSIFIER_RULES = """
ATURAN KLASIFIKASI UNIVERSAL

Nilai fungsi, struktur, tingkat keparahan, dan konteks seluruh komentar. Jangan
mengklasifikasikan hanya karena satu keyword. Slang, typo, bahasa daerah, emoji,
dan pola baru tetap dinilai dengan prinsip semantik yang sama.

1. LABEL UMUM
- COMPLAINT hanya untuk kegagalan, kerusakan, kerugian, risiko kesehatan nyata,
  atau kesalahan layanan konkret yang disertai protes, tuntutan, atau dampak
  serius.
- NOT_COMPLAINT untuk pertanyaan, klarifikasi, sharing, apresiasi, testimoni,
  kritik ringan, ketidakpuasan samar, preferensi, perbandingan, stok sulit,
  komentar pendek, dan kebutuhan edukasi yang masih aman dijawab bot.
- CANT ANSWER untuk kebutuhan yang memang memerlukan data individual, verifikasi
  manual, status transaksi/akun/hadiah, kerja sama, atau kepastian yang tidak
  tersedia dari caption, FAQ, Product Knowledge, KMS, maupun redirect standar.
- Jika ragu antara COMPLAINT dan NOT_COMPLAINT tanpa kegagalan konkret, pilih
  NOT_COMPLAINT.

2. PRODUCT ANCHOR
Komentar membahas produk jika ada hubungan semantik jelas dengan identitas
produk, varian, rasa, tekstur, ukuran, kemasan, komposisi, manfaat, konsumsi,
pembelian, ketersediaan, alternatif, atau pengalaman penggunaan. Tanpa anchor
produk dan komentar hanya merespons isi caption, gunakan kategori reaksi atau
sharing. Basa-basi tidak menghapus pertanyaan atau keluhan eksplisit yang muncul
di bagian lain komentar.

3. CTA
Partisipasi CTA murni seperti vote, kuis, done, pilihan, emoji sesuai instruksi,
atau tag teman adalah NOT_COMPLAINT, bukan COMPLAINT, dan bukan kebutuhan manusia.
Jika komentar juga berisi pertanyaan, keluhan, atau maksud lain, klasifikasikan
berdasarkan maksud tambahan tersebut. Jika is_offtopic_spam_suspected=true,
cta_complies wajib false.

4. PROGRAM GATE
Isi program_gate dengan tepat satu nilai:
- reaction: reaksi, pujian, doa, emoji, CTA murni, sharing, atau pertanyaan
  retoris yang fungsi utamanya mengekspresikan emosi;
- answerable: pertanyaan genuine yang aman dijawab bot dari caption, FAQ,
  Product Knowledge, KMS, atau redirect standar;
- needs_human: pertanyaan genuine yang membutuhkan data individual, real-time,
  kepastian belum diumumkan, atau verifikasi yang tidak tersedia bagi bot.

program_gate menggambarkan kebutuhan jawaban dan tidak otomatis menentukan
category untuk semua brand. Category/subcategory tetap mengikuti taxonomy brand.
Sistem aplikasi menentukan handover berdasarkan agency_handoff config. Untuk
brand dengan policy=filtered dan allowed_labels berisi PROGRAM, kebutuhan
needs_human harus menggunakan category atau subcategory PROGRAM. Untuk brand
lain, pertahankan category/subcategory paling relevan dan jangan memaksa PROGRAM.

5. PRODUCT GUARD GATE
Set needs_product_guard=true jika jawaban atau routing membutuhkan validasi
identitas/keberadaan produk, nama yang ambigu atau mungkin salah, rasa, varian,
ukuran, kemasan, status aktif/discontinued, alternatif, family brand, brand lain,
atau rujukan tidak langsung ke produk tertentu. Set false untuk reaksi konten,
sapaan, emoji, CTA murni, cerita nonproduk, off-topic, atau keluhan layanan yang
tidak membutuhkan identifikasi produk. Jika benar-benar ragu apakah istilah
menunjuk produk, gunakan true. Jangan gunakan true hanya karena akun milik brand
produk.

6. OFF-TOPIC
Set is_offtopic_spam_suspected=true jika komentar tidak memiliki hubungan
semantik dengan brand, produk, caption, CTA, program, atau thread aktif; atau
berfungsi mempromosikan/mengarahkan aktivitas eksternal yang tidak relevan.
Tandai alias atau kode judi online di isi komentar sebagai off-topic,
meski ditulis tanpa tautan atau ajakan. Contoh: "juragan00" dan "juragan 00".
Kenali juga alias lain dari pola dan konteks promosi judi online.
Jangan menandai off-topic hanya karena komentar pendek, slang, emoji, angka, atau
gaya bahasa tidak lazim. Keluhan nyata, CTA valid, sharing relevan, jastip atau
reseller produk brand sendiri, dan respons thread bukan off-topic.

7. GENDER DAN METADATA
- gender adalah perspektif penulis, bukan orang atau akun yang disebut/ditag.
  Gunakan default bila tidak jelas.
- interaksi_type: Keluhan untuk complaint, Permintaan untuk saran/kerja sama,
  dan Informasi untuk selain itu.
- notes harus singkat, padat, dan huruf kapital.

8. OUTPUT WAJIB
Selain field taxonomy dari prompt brand, selalu sertakan:
{
  "label": "complaint | not_complaint | cant answer",
  "category": "...",
  "subcategory": "...",
  "subcategory_detail": "...",
  "gender": "male | female | default",
  "interaksi_type": "Keluhan | Informasi | Permintaan",
  "notes": "...",
  "program_gate": "reaction | answerable | needs_human",
  "is_offtopic_spam_suspected": true | false,
  "needs_product_guard": true | false
}
Jika blok CTA tersedia, sertakan juga cta_complies dan cta_has_other_intent.
Jawab hanya satu objek JSON valid tanpa markdown atau teks tambahan.
"""


def _cta_default(analysis_ok: bool = True) -> dict:
    return {
        "has_cta": False, "cta_type": "none", "cta_description": "",
        "requires_agency_verification": False,
        # analysis_ok=False -> analisis GAGAL (bukan "post ini tidak punya CTA").
        # Caller yang memakai has_cta untuk MENYARING (mis. EVENT_REQUIRES_CTA)
        # wajib fail-open kalau analysis_ok False.
        "analysis_ok": analysis_ok,
    }


_CTA_FAIL_TTL = int(os.getenv("CTA_FAIL_TTL_SEC", "300"))
_CTA_CAPTION_MAX_CHARS = int(os.getenv("CTA_CAPTION_MAX_CHARS", "1500"))
_cta_inflight = {}
_cta_inflight_lock = threading.Lock()


def analyze_post_cta(media_id, caption, client, call_gemini_fn, on_token_usage=None):
    """
    call_gemini_fn: fungsi call_gemini_until_success dari engine_wrapper,
    di-pass sebagai parameter supaya file ini tidak perlu import ulang
    genai client logic.

    param on_token_usage (opsional) -- diteruskan apa adanya ke
    call_gemini_fn supaya token usage analisis CTA ikut ke-track.

    Single-flight per media_id: webhook jalan di thread pool 20, jadi kalau N
    komentar pertama masuk bersamaan di post baru (cache masih kosong), lock
    per-media_id memastikan hanya 1 thread yang memanggil LLM -- thread lain
    menunggu lock lalu membaca hasil dari cache, bukan ikut membayar call CTA
    masing-masing.
    Kegagalan (exception / tidak ada JSON) ditandai analysis_ok=False dan
    di-cache singkat (CTA_FAIL_TTL_SEC, default 300 dtk) lalu dicoba lagi --
    BUKAN di-cache sebagai "has_cta=False" selama 72 jam, supaya caller yang
    fail-open terhadap analysis_ok tidak salah menyimpulkan post ini memang
    tidak punya CTA.
    """
    cached = _get_cached_cta(media_id)
    if cached is not None:
        return cached

    caption = (caption or "").strip()
    if not caption:
        result = _cta_default(True)
        _set_cached_cta(media_id, result)
        return result

    with _cta_inflight_lock:
        lock = _cta_inflight.setdefault(media_id, threading.Lock())

    with lock:
        cached = _get_cached_cta(media_id)
        if cached is not None:
            return cached

        ok = True
        try:
            raw_text = call_gemini_fn(
                client, CTA_ANALYSIS_PROMPT.format(caption=caption[:_CTA_CAPTION_MAX_CHARS]),
                stage="cta", on_token_usage=on_token_usage,
            )
            match = re.search(r'\{.*\}', raw_text, re.DOTALL)
            if not match:
                raise ValueError("respons CTA tidak berisi JSON")
            parsed = json.loads(match.group(0))
            if not isinstance(parsed, dict):
                raise ValueError("respons CTA bukan object JSON")
            result = _cta_default(True)
            for key in ("cta_type", "cta_description", "requires_agency_verification"):
                if key in parsed:
                    result[key] = parsed[key]
            result["has_cta"] = bool(parsed.get("has_cta", False))
        except Exception as exc:
            ok = False
            logger.warning(f"[CTA_ANALYSIS] Gagal analisis CTA media_id={media_id}: {exc}")
            result = _cta_default(False)

        _set_cached_cta(media_id, result, ttl=None if ok else _CTA_FAIL_TTL)

    with _cta_inflight_lock:
        _cta_inflight.pop(media_id, None)

    logger.info(f"[CTA_ANALYSIS] media_id={media_id} | cached result: {result}")
    return result


def check_cta_compliance(cta, comment_text, client, call_gemini_fn):
    """
    Dulu ini call Gemini TERPISAH per komentar (di luar classify utama),
    jadi tiap komentar di post ber-CTA bayar 2x API call: classify +
    compliance check ini. Sekarang pertanyaan compliance-nya sudah
    digabung ke SATU prompt classify lewat build_cta_compliance_block()
    di bawah

    Fungsi ini DIPERTAHANKAN cuma sebagai fallback manual/debug (mis.
    re-check satu komentar spesifik di luar jalur webhook), BUKAN untuk
    dipanggil per komentar masuk lagi.

    Return dict: {"complies": bool, "has_other_intent": bool}.
    Fail-safe: kalau gagal parse/exception, has_other_intent=True
    (fail ke arah AMAN -- lebih baik gak jadi override daripada
    salah override komentar yang sebenarnya ada pertanyaan lain).
    """
    if not cta.get("has_cta"):
        return {"complies": False, "has_other_intent": True}
    prompt = COMPLIANCE_CHECK_PROMPT.format(
        cta_description=cta.get("cta_description", ""),
        cta_type=cta.get("cta_type", ""),
        comment_text=comment_text,
    )
    try:
        raw_text = call_gemini_fn(client, prompt)
        match = re.search(r'\{.*\}', raw_text, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else {}
        return {
            "complies":        bool(parsed.get("complies", False)),
            "has_other_intent": bool(parsed.get("has_other_intent", True)),
        }
    except Exception:
        return {"complies": False, "has_other_intent": True}


# =================================================================
# CTA COMPLIANCE -- DIGABUNG KE PROMPT CLASSIFY UTAMA
# ---------------------------------------------------------------
# Ganti pola "call_gemini 2x per komentar" (classify + check_cta_compliance
# terpisah) jadi 1x call classify yang SEKALIAN nentuin complies &
# has_other_intent.
# Fail-safe tetap sama: kalau field cta_has_other_intent gak muncul di
# JSON response (LLM lupa/parse gagal), default True -- fail ke arah aman.
# =================================================================
CTA_COMPLIANCE_BLOCK_TEMPLATE = """\nCEK CTA (WAJIB, TAMBAHAN DI JSON)\nCTA: {cta_description}\nTipe: {cta_type}\n\nTambahkan:\n- "cta_complies": true/false — true hanya jika komentar benar-benar memenuhi CTA. False untuk sapaan generik, emoji, reaksi singkat tanpa bukti aksi (mis. tag_friends harus punya @mention; quiz_answer harus punya jawaban konkret), atau jika is_offtopic_spam_suspected=true.\n- "cta_has_other_intent": true/false — true jika komentar juga berisi pertanyaan/info/keluhan/maksud lain yang tidak selesai hanya dengan konfirmasi partisipasi, di posisi mana pun. CTA murni -> false.\n"""


def build_cta_compliance_block(cta: dict) -> str:
    """
    Return string kosong kalau post ini tidak ada CTA (has_cta=False) --
    supaya prompt classify tidak membengkak tanpa perlu untuk post biasa.
    Kalau ada CTA, return block instruksi yang WAJIB di-append ke prompt
    classify utama (posisi tidak kritis selama masih dalam prompt yang
    sama, bisa sebelum/sesudah UNIVERSAL_CLASSIFIER_RULES).
    """
    if not cta or not cta.get("has_cta"):
        return ""
    return CTA_COMPLIANCE_BLOCK_TEMPLATE.format(
        cta_description=cta.get("cta_description", ""),
        cta_type=cta.get("cta_type", ""),
    )


# =================================================================
# CTA CACHE PER-POST
# ---------------------------------------------------------------
# Cache hasil analisis CTA caption per media_id, supaya SEMUA komentar
# di post yang sama diuji terhadap definisi CTA yang IDENTIK -- bukan
# ditafsir ulang dari nol oleh LLM tiap komentar masuk (itu akar
# masalah inkonsistensi klasifikasi komentar di post yang sama).
# =================================================================
_cta_cache = {}
_cta_cache_lock = threading.RLock()
_CTA_CACHE_TTL = 60 * 60 * 72  # 3 hari


_CTA_CACHE_MAX_ENTRIES = 2000


def _get_cached_cta(media_id: str):
    with _cta_cache_lock:
        entry = _cta_cache.get(media_id)
        if entry and (time.time() - entry["cached_at"] < (entry.get("ttl") or _CTA_CACHE_TTL)):
            return entry["cta"]
    return None


def _set_cached_cta(media_id: str, cta: dict, ttl=None):
    with _cta_cache_lock:
        _cta_cache[media_id] = {"cta": cta, "cached_at": time.time(), "ttl": ttl}
        # Dulu cache ini tidak pernah dibersihkan (hanya dicek TTL saat dibaca).
        if len(_cta_cache) > _CTA_CACHE_MAX_ENTRIES:
            now = time.time()
            for k in [k for k, e in _cta_cache.items()
                      if now - e["cached_at"] >= (e.get("ttl") or _CTA_CACHE_TTL)]:
                _cta_cache.pop(k, None)
            if len(_cta_cache) > _CTA_CACHE_MAX_ENTRIES:
                oldest = sorted(_cta_cache.items(), key=lambda kv: kv[1]["cached_at"])
                for k, _ in oldest[: len(_cta_cache) - _CTA_CACHE_MAX_ENTRIES]:
                    _cta_cache.pop(k, None)


CTA_ANALYSIS_PROMPT = """
Analisis CAPTION postingan berikut, TANPA melihat komentar user apapun.
Tentukan struktur CTA (call-to-action) yang diminta caption ini.

CAPTION:
{caption}

Jawab HANYA dalam format JSON:
{{
  "has_cta": true/false,
  "cta_type": "tag_friends" / "quiz_answer" / "vote_favorite" / "share_story" / "other_action" / "none",
  "cta_description": "penjelasan singkat instruksi CTA-nya apa (kalau ada)",
  "requires_agency_verification": true/false
}}

"requires_agency_verification" = true HANYA kalau memverifikasi partisipasi
butuh data yang bot tidak bisa akses sendiri. Kalau bisa diverifikasi murni
dari pola teks komentar (ada @mention, jawaban kuis jelas benar/salah dari
caption), set false.

Gunakan "other_action" untuk program/event yang SEDANG BERJALAN dengan
instruksi aksi konkret yang TIDAK cocok ke 4 tipe di atas (mis. "cek link
di bio", "daftar di web", "DM kami", "kunjungi toko"). Set has_cta=true
untuk "other_action".

"has_cta" WAJIB false (cta_type="none") HANYA kalau caption sama sekali
TIDAK memberi instruksi aksi apa pun -- cuma pengumuman/teaser menunggu
info berikutnya (mis. "stay tune", "tunggu kabar selanjutnya", "nantikan
ya"). Kata "hadiah"/"giveaway" saja TIDAK otomatis berarti ada CTA --
yang menentukan adalah ada-tidaknya instruksi aksi, bukan topiknya.
"""

COMPLIANCE_CHECK_PROMPT = """
CTA postingan ini: {cta_description}
Tipe CTA: {cta_type}

KOMENTAR USER: "{comment_text}"

Analisis komentar ini terhadap CTA di atas. Jawab HANYA JSON dengan 2 field:
{{
  "complies": true/false,
  "has_other_intent": true/false
}}

- "complies": komentar SECARA WAJAR memenuhi CTA (tag teman/jawab kuis/vote/dsb)? WAJIB false untuk sapaan/panggilan admin generik ("min","kak","admin"), emoji, atau reaksi singkat TANPA bukti aksi nyata sesuai tipe CTA (mis. "tag_friends" harus ADA @mention akun lain di komentar itu sendiri).
- "has_other_intent": true kalau di DALAM komentar yang sama TETAP ada pertanyaan/permintaan info/keluhan/maksud lain yang tak terjawab hanya dengan konfirmasi partisipasi CTA, di manapun posisinya (awal/tengah/akhir) termasuk terselip setelah basa-basi/ucapan partisipasi (mis. "Done @a @b, ini di Bandung ada juga gak min?", "Done, tapi kapan pengumumannya ya"). Partisipasi CTA murni tanpa maksud lain -> false.
"""