from sklearn.metrics.pairwise import cosine_similarity
import numpy as np
from core.config_loader import load_brand_config
import re
import json
import logging
from typing import Optional
logger = logging.getLogger(__name__)

# ===============================
# 1. TEXT NORMALIZATION & CLEANING
# ===============================

def normalize_text(text: str):
    """Membersihkan teks dari mention, hashtag, dan spasi berlebih"""
    if not text: return ""
    text = text.lower()
    text = re.sub(r"@\w+", "", text)
    text = re.sub(r"#\w+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()

def remove_greeting(text, brand_id):
    """
    Menghapus sapaan spesifik brand dari teks.
    Anti error untuk semua format config.
    """
    if not text:
        return ""
    
    text = str(text)

    try:
        config = load_brand_config(brand_id) or {}
        greeting_config = config.get("metadata", {}).get("greetings", {})

        if isinstance(greeting_config, dict):
            greeting = greeting_config.get("default", "")
        else:
            greeting = greeting_config

        greeting = str(greeting).strip()

        if not greeting:
            return text

        safe_greeting = re.escape(greeting)
        pattern = rf"^(dear\s+)?{safe_greeting}[\s,!.]*"
        cleaned_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
        return cleaned_text

    except Exception as e:
        return text

# ===============================
# 2. QUESTION SPLITTING & MERGING
# ===============================

def split_questions(text: str):
    """Memecah komentar panjang menjadi beberapa sub-pertanyaan"""
    text = normalize_text(text)
    parts = re.split(r"[?.!]\s*|\b(?:dan|lalu|terus|&)\b", text)
    
    questions = []
    for part in parts:
        sub_parts = re.split(r",\s*", part)
        for sp in sub_parts:
            sp = sp.strip()
            if len(sp.split()) >= 2:
                questions.append(sp)
    
    return list(dict.fromkeys(questions))

def merge_similar_questions(candidate_questions, faq_embeddings, threshold=0.75):
    """Menggabungkan pertanyaan yang secara semantik mirip"""
    if not candidate_questions or faq_embeddings is None or len(candidate_questions) <= 1:
        return candidate_questions

    question_embeddings = np.asarray(
        [faq_embeddings.embed_query(q) for q in candidate_questions],
        dtype=float,
    )
    sim_matrix = cosine_similarity(question_embeddings)

    merged_questions_idx = set()
    for i, q in enumerate(candidate_questions):
        if i in merged_questions_idx: continue
        for j in range(i + 1, len(candidate_questions)):
            if sim_matrix[i][j] >= threshold:
                merged_questions_idx.add(j)

    return [q for idx, q in enumerate(candidate_questions) if idx not in merged_questions_idx]

def merge_context(old, new):
    """Menggabungkan konteks lama dan baru (untuk thread memory)"""
    return list(dict.fromkeys(old + new))

# ===============================
# 3. EVENT & QUIZ DETECTION
# ===============================

def detect_event_caption(caption: str):
    if not caption: return False
    event_keywords = ["tebak", "quiz", "kuis", "menang", "hadiah", "tulis jawaban", "challenge"]
    return any(k in caption.lower() for k in event_keywords)

def looks_like_quiz_answer(comment: str, brand_quiz_keywords=None):
    comment = normalize_text(comment)
    comment = re.sub(r"[^\w\s@.()?!]", "", comment)

    if re.match(r"^[abcd][\.\)]?(\s+\w+)?$", comment): return True
    if re.match(r"^(jawabannya|jawaban|aku pilih)\s+[abcd]", comment): return True

    if brand_quiz_keywords and any(p in comment for p in brand_quiz_keywords):
        return True
    
    return False

# ===============================
# 4. SHARING / GIVEAWAY / CHALLENGE DETECTION
# ===============================
# Deteksi komentar yang sifatnya sharing pengalaman, ikut giveaway,
# atau challenge — bukan pertanyaan/komplain.
# Tujuan: skip product detection, langsung apresiasi.
# ===============================

_SHARING_PATTERNS = [
    # giveaway / challenge / ikut-ikutan
    r"\bgive\s*away\b", r"\bgiveway\b", r"\bgiveaway\b",
    r"\bchallenge\b",
    r"\bikut\s*(give|ga?wai|lomba|kontes|event|berhadiah)\b",
    r"\bjoin\b",
    r"\bnomor\s*urut\b", r"\bno\s*urut\b",
    r"\bdapet\s+(hadiah|bonus|prize|kado)\b",
    r"\bmenang\b", r"\bsemoga\s*menang\b",
    r"\bpajamas?\b", 
    r"\bcerita\b", r"\bsharing\b",

    # --- PATCH: cover variasi "anak" ---
    r"\banak\s*(aku|ku|saya|gue|gw|kami)\b",   
    r"\banak(ku|saya|nya)\b",                  
    r"\bsi\s*kecil\b", r"\bbuah\s*hati\b",
    r"\bsebelum\s*tidur\b", r"\bpagi\s*hari\b", r"\bmalam\s*hari\b",
    r"\bbiasanya\b",
    r"\bsetiap\s*(hari|pagi|malam|minum|kali)\b",

    # --- PATCH: cover "tiap hari" (sinonim "setiap hari") ---
    r"\btiap\s*(hari|pagi|malam|minum|kali)\b", # PATCH

    r"\brutinitas\b",
    r"\bsudah\s*(pakai|minum|coba|lama)\b",
    r"\budah\s*(pakai|minum|coba|lama)\b",
    r"\bselalu\s*(minum|pakai|makan|kasih)\b",
    r"\brekomen(dasi)?\b",

    # --- PATCH: ekspresi suka/konsumsi positif ---
    r"\bsuka\s+(banget|sekali|bgt|banger|bangen)\b", 
    r"\bdoyan\b",                                     
    r"\b(nanyain|nagih|minta)\s*terus\b", 

    # ekspresi positif / emosional non-pertanyaan
    r"\bseru\s*banget\b",
    r"\bseneng\b", r"\bsenang\b",
    r"\bbismillah\b", r"\balhamdulillah\b", r"\baamiin\b", r"\bamin\b",
    r"\bmasyaallah\b", r"\bsubhanallah\b",
    r"\buwuu+\b", r"\buhh+\b",                  # ekspresi emosional
    r"\b(so\s*)?sweet\b", r"\bcute\b",
    r"\bkangen\b",
]

_SHARING_COMPILED = [
    re.compile(p, re.IGNORECASE) for p in _SHARING_PATTERNS
]

# Pattern yang menandakan ini bukan sekadar sharing,
# tapi ada pertanyaan/komplain di dalamnya — override sharing guard.
_SHARING_OVERRIDE_PATTERNS = [
    r"\?",                                       # ada tanda tanya
    r"\bkenapa\b", r"\bknp\b",
    r"\bbagaimana\b", r"\bgimana\b", r"\bgemana\b",
    r"\bberapa\b",
    r"\bapa\s*(itu|ini|bedanya|manfaat|kandungan|harga)?\b",
    r"\bkomplain\b", r"\bkeluhan\b",
    r"\brusak\b", r"\bbasi\b", r"\bbocor\b", r"\bkadaluarsa\b",
    r"\btidak\s*(enak|cocok|bagus|aman)\b",
    r"\bnggak\s*(enak|cocok|bagus|aman)\b",
    r"\bkecewa\b", r"\bkesel\b", r"\bsebel\b", r"\bmarah\b", r"\bkesal\b",
    r"\b(gak|nggak|ga|tidak|blm|belum)\s*dapat\b",
    r"\b(gak|nggak|ga|tidak|blm|belum)\s*dapet\b",
    r"\befek\s*samping\b", r"\bbahaya\b",
    r"\bcara\s*(pakai|minum|masak|konsumsi)\b",
    r"\bbeli\s*(di|dimana|mana)\b",
    r"\bharga\b", r"\bdiskon\b", r"\bpromo\b",
    r"\bada\s*(gak|ga+|nggak|ngga)\b",
    r"\bkapan\b",
]

_SHARING_OVERRIDE_COMPILED = [
    re.compile(p, re.IGNORECASE) for p in _SHARING_OVERRIDE_PATTERNS
]

# taruh dekat _SHARING_OVERRIDE_COMPILED, sebelum def looks_like_sharing
_ENCLITIC_RE = re.compile(r"(?<=[a-zA-Z]{3})(nya|lah|kah|pun)\b", re.IGNORECASE)

def strip_enclitics_for_matching(text: str) -> str:
    """
    Preprocessing KHUSUS untuk pattern-matching berbasis \b (bukan untuk
    teks yang ditampilkan/dikirim ke user) -- menghapus partikel enklitik
    Bahasa Indonesia (-nya/-lah/-kah/-pun) yang lazim nempel langsung ke
    kata benda/loanword tanpa spasi (mis. "giveawaynya", "hadiahnya",
    "eventnya"), yang bikin \bkata\b gagal match karena boundary hilang.
    Syarat minimal 3 huruf sebelum partikel untuk hindari strip kata pendek
    yang kebetulan berakhiran sama (mis. "hanya", "punya"). General untuk
    kata apa pun -- bukan daftar kata spesifik.
    """
    if not text:
        return text
    return _ENCLITIC_RE.sub("", text)


def looks_like_sharing(comment_text: str) -> bool:
    """
    Deteksi apakah komentar adalah sharing pengalaman, ikut giveaway,
    atau challenge — bukan pertanyaan/komplain.

    Return True  → skip product detection, langsung apresiasi.
    Return False → lanjut flow normal (product detection + RAG).

    Logic:
      1. Cek apakah ada pattern sharing → kandidat sharing
      2. Cek apakah ada override (tanda tanya, kata komplain) → batalkan sharing

    FIX: sebelumnya fungsi ini didefinisikan 2x di file ini -- Python cuma
    memakai definisi TERAKHIR, jadi versi yang pakai
    strip_enclitics_for_matching() (di bawah) jadi dead code, tidak pernah
    kepakai. Akibatnya kata yang nempel enclitic tanpa spasi (mis.
    "hadiahnya", "giveawaynya") gagal match pattern \\bkata\\b karena word
    boundary hilang. Sekarang cuma ada 1 definisi, dan preprocessing
    enclitic-stripping ini AKTIF.
    """
    if not comment_text:
        return False

    comment_for_match = strip_enclitics_for_matching(comment_text)

    has_sharing = any(p.search(comment_for_match) for p in _SHARING_COMPILED)
    if not has_sharing:
        return False

    has_override = any(p.search(comment_for_match) for p in _SHARING_OVERRIDE_COMPILED)
    if has_override:
        return False

    return True

# ===============================
# 5. MENTION / TAG DETECTION
# ===============================
_MENTION_RE = re.compile(r"@(\w+)")

def extract_mentioned_usernames(comment_text: str, exclude_username: Optional[str] = None):
    """
    Ambil semua @username yang di-tag di komentar, urutan kemunculan,
    tanpa duplikat. exclude_username (kalau diisi, case-insensitive)
    dibuang dari hasil -- dipakai buat exclude bot itu sendiri kalau user
    tag bot di komentar (mis. "@brand_official done min @teman1 @teman2"),
    supaya bot gak salah anggap tag ke dirinya sendiri sebagai partisipasi
    tag-teman CTA.
    """
    if not comment_text:
        return []

    exclude_lower = exclude_username.strip().lower() if exclude_username else None
    seen = set()
    result = []
    for m in _MENTION_RE.finditer(comment_text):
        uname = m.group(1)
        uname_lower = uname.lower()
        if exclude_lower and uname_lower == exclude_lower:
            continue
        if uname_lower in seen:
            continue
        seen.add(uname_lower)
        result.append(uname)
    return result


def detect_specific_praise(comment_text: str, gemini_client, model_name: str) -> bool:
    """
    Klasifikasi semantik: apakah komentar user berisi pujian spesifik
    ke rasa/kualitas produk ATAU ke konten/postingan.
    """
    classify_prompt = f"""Komentar Instagram berikut: "{comment_text}"

Apakah komentar ini mengandung PUJIAN SPESIFIK terhadap rasa/kualitas/manfaat
produk, ATAU terhadap kualitas konten/postingan (foto/video/caption)?

Termasuk pujian spesifik: menyebut rasa enak, kualitas bagus, kecocokan,
kecintaan pada produk, ATAU visual/ide/gaya konten yang menarik -- dalam
bahasa APAPUN, termasuk slang, singkatan, typo, atau bahasa daerah.

TIDAK termasuk: reaksi kosong generik (emoji/stiker/kata pendek tanpa
atribut spesifik), cerita personal panjang, partisipasi CTA (tag teman/
jawab kuis), atau komentar yang tidak nyambung sama sekali.

Jawab HANYA dengan "YA" atau "TIDAK", tanpa penjelasan."""

    try:
        response = gemini_client.models.generate_content(
            model=model_name, contents=classify_prompt,
            config={"temperature": 0.0}
        )
        return "YA" in (response.text or "").strip().upper()
    except Exception:
        logger.warning("[PRAISE_CLASSIFIER] Failed, default to False", exc_info=True)
        return False

def generate_praise_reply(comment_text: str, greet: str, closing: str, guard_instruction: str, gemini_client, model_name: str, opening: str = "Dear") -> str:
    """
    Generate balasan KHUSUS untuk kasus has_specific_praise=True.
    Prompt dibuat ringkas & prioritized -- tugas parafrase di paling atas,
    aturan global penting tetap disertakan (ringkas), TANPA ikut membawa
    seluruh UNIVERSAL_BOT_RULES/brand prompt yang jadi kompetisi tidak perlu.
    """
    prompt = f"""TUGAS UTAMA (PRIORITAS TERTINGGI, WAJIB DIIKUTI PERSIS):
Komentar user: "{comment_text}"
User memuji sesuatu secara spesifik (rasa/kualitas produk, atau kualitas
konten/postingan) -- SUDAH DIKONFIRMASI sistem.
Tulis 1 balasan yang PARAFRASE inti pujian tersebut ke bahasa natural
(JANGAN quote persis kata user), dengan apresiasi HANGAT dan SPESIFIK.
Format: "{opening} {greet}, [parafrase pujian + apresiasi]. {closing}"
DILARANG pakai kalimat generik "terima kasih atas interaksinya" atau
"terima kasih sudah mampir".

ATURAN GLOBAL WAJIB (tetap berlaku, prioritas kedua setelah tugas di atas):
- Gunakan nama program loyalty persis sesuai konfigurasi.
- Gunakan HANYA "{greet}" sebagai kata ganti orang, JANGAN "Anda"/"Kamu".
- Maksimal 4 kalimat total, maksimal 1 emoji di akhir kalimat.
- JANGAN mengarang klaim medis, angka, atau info produk yang tidak ditanyakan.
{guard_instruction}

Tulis HANYA kalimat balasannya, tanpa penjelasan tambahan."""

    try:
        response = gemini_client.models.generate_content(
            model=model_name, contents=prompt, config={"temperature": 0.4}
        )
        return (response.text or "").strip()
    except Exception:
        logger.warning("[PRAISE_REPLY] generation failed", exc_info=True)
        return ""


def detect_and_generate_praise_reply(
    comment_text: str, greet: str, closing: str, guard_instruction: str,
    gemini_client, model_name: str, caption: str = "", opening: str = "Dear",
    allow_light_reaction: bool = False, brand_rules: str = "", reply_style: str = "",
):
    """
    allow_light_reaction=True (dipakai comment_service jalur SHARING): selain pujian spesifik,
    REAKSI RINGAN (emoji/stiker, sapaan, tag teman/ajak orang lihat konten, antusiasme umum,
    cerita positif singkat) juga langsung dibalas di call yang SAMA -- bukan jatuh ke generate
    dengan aturan penuh (±10rb token). Pertanyaan, keluhan, sindiran, spam, dan jawaban
    tantangan caption tetap dikembalikan False (lanjut jalur lama).
    brand_rules: aturan khusus brand (mis. kapitalisasi nama brand, sapaan di tengah kalimat)
    yang wajib diikuti saat menulis balasan.
    Return tetap (bisa_dibalas: bool, jawaban: str, response).

    [OPTIMASI TOKEN] Gabungan detect_specific_praise() + generate_praise_reply()
    jadi SATU call Gemini (pola sama seperti merge CTA+classify dan
    generate+self-check di file lain) -- sebelumnya SELALU 1 call
    (classify), dan KADANG 2 call (classify + generate kalau
    has_praise=True). Sekarang SELALU 1 call untuk kedua kasus.

    Model diminta klasifikasi DAN (kalau relevan) langsung tulis balasannya
    dalam satu respons JSON, supaya tidak perlu round-trip kedua ke Gemini
    hanya untuk generate teks balasan berdasarkan hasil klasifikasi yang
    baru saja didapat.

    Fail-safe: kalau call gagal/parsing gagal, return (False, "", None) --
    caller lanjut ke jalur lama seperti has_specific_praise=False (SAMA
    seperti behavior detect_specific_praise() gagal sebelumnya).

    Sebelumnya prompt ini TIDAK punya
    gerbang sentimen negatif -- komentar kekecewaan/kritik/keluhan (mis.
    "sebel banget", "produknya jelek", "kurang worth it dibanding produk
    sebelah") berisiko ke-misklasifikasi has_praise=true (rawan tertipu
    sebutan atribut produk walau nadanya negatif), lalu balasan HAPPY
    template langsung dikirim ke Instagram TANPA lewat self-check/critic
    compliance apapun (jalur ini return langsung di caller, bypass total
    pipeline compliance di comment_service.py). LANGKAH 0 di bawah menutup
    celah ini: sentimen negatif apapun WAJIB has_praise=false, sehingga
    caller otomatis fallback ke jalur context_data biasa yang SUDAH punya
    percabangan (a)/(b)/(c)/(d) untuk pujian/kritik-ringan/komplain-serius/
    pertanyaan, dan tetap lewat self-check + critic independen sesuai
    kondisi Opsi B di comment_service.py.

    Gap serupa ditemukan untuk pertanyaan/
    permintaan genuine (mis. "kandungan gizinya berapa ya?",
    "mimin mau ikutan program giveaway dongg") -- tidak negatif jadi lolos
    Langkah 0, tapi tetap salah ke-generate balasan pujian generik karena
    menyebut atribut produk/program dalam rangka BERTANYA, bukan memuji.
    LANGKAH 0B menutup celah ini dengan gerbang yang sama seperti GERBANG
    PERTANYAAN di UNIVERSAL_BOT_RULES_STATIC Poin 6 (comment_service.py) --
    ditambahkan ke prompt yang SAMA (bukan call terpisah) supaya tidak ada
    biaya token/latency tambahan, cuma memperluas gerbang yang sudah ada.

    Gap tambahan: komentar yang SECARA SUBSTANSI menjawab tebakan/tantangan
    di CAPTION (mis. caption minta tebak jumlah barang di foto, lalu user
    balas dengan jumlah/varian spesifik yang tidak didukung sumber") ikut
    lolos ke Langkah 1 dan salah ke-klasifikasi has_praise=true karena
    menyebut produk & anak dengan nada positif -- padahal ini jawaban
    partisipasi, bukan pujian/cerita. Fungsi ini sebelumnya TIDAK menerima
    caption sama sekali sehingga tidak mungkin membedakan keduanya.
    LANGKAH 0C menutup celah ini dengan menyertakan CAPTION sebagai bahan
    baca (bukan keyword list) -- model membaca makna utuh caption+komentar
    dulu, sama seperti pola Poin 0B di product_catalog_service.py. Caption
    dikirim sebagai parameter baru (`caption`), bukan call Gemini tambahan --
    tetap satu call yang sama.

    [DECOMPOSED JSON FIELDS] Sebelumnya gerbang
    negatif/pertanyaan/jawaban-tantangan-caption ditulis sebagai instruksi
    prosa panjang (LANGKAH 0/0B/0C) yang harus "diingat" model sepanjang
    prompt -- rawan kalah lawan sinyal permukaan yang kuat (mis. emoji,
    nada antusias, sebutan anak/produk) walau instruksinya eksplisit
    melarang. Sekarang tiap penilaian dipaksa jadi FIELD JSON tersendiri
    yang WAJIB diisi model sebelum "has_praise" -- model harus benar-benar
    menjawab pertanyaan spesifik itu (bukan sekadar comply ke aturan umum
    di awal prompt), dan hasilnya masih dari SATU call yang sama (tidak
    ada call/token tambahan yang signifikan -- total prompt malah lebih
    pendek dari versi lama). Sebagai jaring pengaman terakhir, has_praise
    final di-AND-kan di kode Python dari field-field itu -- ini KONSISTENSI
    LOGIS atas penilaian semantik model sendiri, bukan pencocokan
    kata/regex baru.

    Return: (has_praise: bool, jawaban: str, response) -- response
    dikembalikan supaya caller bisa log token usage (token_acc.add(...)).
    """
    caption_block = (
        f'\nCAPTION postingan ini: "{caption}"' if caption else
        "\nCAPTION postingan ini: (tidak tersedia/kosong)"
    )
    if allow_light_reaction:
        light_field = (
            '3b. "reaksi_ringan" (bool): isi true HANYA KALAU field 1 dan 2 false, field 3 false,\n'
            "DAN komentar adalah reaksi ringan yang relevan dengan postingan: emoji/stiker, sapaan,\n"
            "men-tag/ajak orang lain melihat konten, antusiasme umum, doa/dukungan, atau cerita\n"
            "positif singkat. BUKAN reaksi ringan: sindiran/sarkasme, kritik/keluhan, spam/promosi/\n"
            "judi/kode angka mencurigakan, komentar yang tidak nyambung, atau pertanyaan apa pun.\n\n"
        )
        light_or = " ATAU field 3b true"
        light_or_short = " dan 3b"
        light_style = (
            "Untuk reaksi ringan (field 3b): balasan hangat & singkat yang nyambung dengan isi komentar/\n"
            "konten (bukan template datar); tag teman -> apresiasi sudah mengajak teman melihat konten,\n"
            "tanpa menjanjikan hadiah/undian/kemenangan; emoji saja -> terima kasih atas dukungannya.\n"
            "Jangan menambah info produk/promo/program yang tidak ditanya. Jangan menyebut ulang nama\n"
            "orang/sosok yang ditulis user.\n"
        )
        json_format = ('{"menjawab_tantangan_caption": true/false, "ada_pertanyaan_atau_komplain": '
                       'true/false, "has_praise": true/false, "reaksi_ringan": true/false, "jawaban": "..."}')
    else:
        light_field = light_or = light_or_short = light_style = ""
        json_format = ('{"menjawab_tantangan_caption": true/false, "ada_pertanyaan_atau_komplain": '
                       'true/false, "has_praise": true/false, "jawaban": "..."}')
    brand_rules_block = (
        f"\nATURAN KHUSUS BRAND (wajib diikuti saat menulis jawaban):\n{brand_rules.strip()}"
        if brand_rules and brand_rules.strip() else ""
    )
    if (reply_style or "").strip():
        jawaban_spec = (
            "1 balasan yang PARAFRASE inti pujian ke bahasa natural (jangan quote "
            "persis kata user), dengan gaya brand berikut yang MENGGANTIKAN format "
            "sapaan/penutup baku:\n" + reply_style.strip()
        )
        extra_rules = (
            "Aturan tambahan: jangan mengarang klaim medis/angka/info produk yang "
            f"tidak ditanyakan.{guard_instruction}"
        )
    else:
        jawaban_spec = (
            "1 balasan yang PARAFRASE inti pujian ke bahasa natural (jangan quote "
            "persis kata user), hangat & spesifik. Format persis: "
            f'"{opening} {greet}, [parafrase pujian + apresiasi]. {closing}" -- '
            'dilarang kalimat generik "terima kasih atas interaksinya"/'
            '"terima kasih sudah mampir".'
        )
        extra_rules = (
            'Aturan tambahan kalau menulis balasan: nama program loyalty harus '
            'persis sesuai konfigurasi dan jangan dipakai sebagai pengganti '
            'satuan poin; gunakan HANYA sapaan yang dikonfigurasi '
            f'"{greet}" sebagai kata ganti '
            'orang (jangan "Anda"/"Kamu"); maksimal 4 kalimat, maksimal 1 emoji di '
            "akhir; jangan mengarang klaim medis/angka/info produk yang tidak "
            f"ditanyakan.{guard_instruction}"
        )
    prompt = f"""Baca makna komentar Instagram berikut secara utuh, sebagai satu
kesatuan dengan captionnya (bukan per kata) -- lalu isi tiap field JSON di
bawah SESUAI URUTAN, masing-masing jawab pertanyaannya sendiri-sendiri:

Komentar: "{comment_text}"
{caption_block}

1. "menjawab_tantangan_caption" (bool): apakah caption di atas mengajukan
tebakan/tantangan/permintaan hitung-menghitung/pertanyaan apa pun ke
pembaca, DAN komentar ini SECARA SUBSTANSI adalah upaya menjawabnya (mis.
menyebut angka/hasil/jawaban) -- walau dibungkus cerita personal, sebutan
anak, atau emoji? Kalau caption tidak ada tantangan, atau komentar bukan
upaya menjawabnya, isi false.

2. "ada_pertanyaan_atau_komplain" (bool): apakah komentar ini SECARA
SUBSTANSI adalah pertanyaan/permintaan info-kepastian-partisipasi, ATAU
mengandung kekecewaan/kritik/keluhan/perbandingan yang lebih memilih
produk/brand lain -- dalam nada/bahasa apapun, eksplisit maupun tersirat?
Sebutan atribut produk dalam rangka bertanya/mengkritik BUKAN pujian --
nilai dari fungsi kalimatnya, bukan kata benda produk yang kebetulan
disebut. Kalau tidak ada keduanya, isi false.

3. "has_praise" (bool): isi true HANYA KALAU field 1 dan 2 di atas
sama-sama false, DAN komentar mengandung pujian SPESIFIK ke rasa/kualitas/
manfaat produk atau ke kualitas konten/postingan (bahasa/slang/typo apapun
boleh). Reaksi kosong generik, cerita personal tanpa atribut spesifik, atau
partisipasi CTA (tag teman/jawab kuis) BUKAN pujian. Kalau field 1 atau 2
true, WAJIB isi false di sini juga.

{light_field}4. "jawaban" (string): isi HANYA kalau field 3 true{light_or} -- {jawaban_spec}
{light_style}Kalau komentarnya sendiri bernada bercanda/hyperbolic (bukan pujian lugas
serius) -- nilai dari NADA KESELURUHAN (klaim mustahil/absurd, hiperbola,
emoji ekspresif/lucu, gaya bahasa santai), bukan cuma bentuk kalimatnya --
boleh ikut nada cair/playful di parafrase: akui/ikuti dulu candanya dengan
hangat, baru selipkan info ringan. Pagar yang tetap berlaku APAPUN nadanya:
jangan menegaskan klaim di luar klaim resmi produk (mis. fisik/kelamin/wajah/
bakat anak) sekalipun sambil bercanda -- tapi pagar ini bukan alasan mundur
ke nada kaku/formal kalau komentarnya sendiri jelas guyonan.
{extra_rules}{brand_rules_block}
Kalau field 3{light_or_short} false, isi "" (string kosong) di sini.

Jawab HANYA JSON valid, urutan field seperti di atas, tanpa markdown/teks
lain:
{json_format}"""

    response = None
    try:
        response = gemini_client.models.generate_content(
            model=model_name, contents=prompt, config={"temperature": 0.2}
        )
        raw = (response.text or "").strip()
        cleaned = re.sub(r"^```(json)?|```$", "", raw, flags=re.IGNORECASE | re.MULTILINE).strip()
        parsed = json.loads(cleaned) if cleaned else {}

        menjawab_tantangan = bool(parsed.get("menjawab_tantangan_caption", False))
        ada_pertanyaan = bool(parsed.get("ada_pertanyaan_atau_komplain", False))
        has_praise = (
            bool(parsed.get("has_praise", False))
            and not menjawab_tantangan
            and not ada_pertanyaan
        )
        reaksi_ringan = (
            allow_light_reaction and bool(parsed.get("reaksi_ringan", False))
            and not menjawab_tantangan and not ada_pertanyaan
        )
        bisa_dibalas = has_praise or reaksi_ringan
        jawaban = (parsed.get("jawaban") or "").strip() if bisa_dibalas else ""
        if reaksi_ringan and not has_praise:
            logger.info(f"[PRAISE_CLASSIFIER] reaksi_ringan=True -> dibalas di call yang sama | comment={comment_text[:80]!r}")
        return bisa_dibalas and bool(jawaban), jawaban, response
    except Exception:
        logger.warning("[PRAISE_CLASSIFIER] Merged call gagal, default to has_praise=False", exc_info=True)
        return False, "", response


_ALREADY_CONTACTED_RE = re.compile(
    r"\b(su(?:dah|dh)|udah|dah|telah)\s*(?:ku\s*|nge)?(?:di\s*)?(dm|pm|inbox|chat|hubungi|kirim(?:in)?)\b"
    r"|\b(dm|pm)\s*(?:udah|sudah)?\s*(?:kekirim|terkirim|sent|ke\s*kirim)\b",
    re.IGNORECASE,
)

def user_claims_already_contacted(text: str) -> bool:
    """
    True kalau user menyatakan SUDAH mengirim DM/pesan/data sebelumnya
    (mis. "sudah DM min", "udah kirim pesan", "dm nya udah kekirim").
    Dipakai untuk cegah bot minta DM lagi di jalur mana pun (comment_service,
    fallback_service) -- beda tujuan dari _DM_VERBS di complaint_service.py
    yang mendeteksi keluhan "DM BELUM dibalas".
    """
    if not text:
        return False
    return bool(_ALREADY_CONTACTED_RE.search(text))


ALREADY_CONTACTED_OVERRIDE_INSTRUCTION = (
    "\n\n[STATE OVERRIDE -- WAJIB PATUHI, MENGALAHKAN INSTRUKSI/RAG/TEMPLATE "
    "MANAPUN DI ATAS: User dalam komentar/pesan ini MENYATAKAN SUDAH mengirim "
    "DM/pesan/data sebelumnya. JANGAN sekali-kali meminta atau mengarahkan user "
    "untuk DM/menghubungi lagi. Balas dengan mengucapkan terima kasih, konfirmasi "
    "bahwa tim akan mengecek pesan yang sudah dikirim, dan minta user menunggu "
    "proses/antrean sesegera mungkin.]"
)
