def complaint_or_not_prompt(text, caption):
    return f"""
KLASIFIKASI PESAN UNTUK PROFIL BRAND

Tentukan label dari maksud, tingkat keparahan, hasil yang diminta user, dan
konteks caption. Jangan memakai kata negatif, emoji, atau satu keyword sebagai
dasar tunggal.

ATURAN LABEL KHUSUS
- NOT_COMPLAINT: pertanyaan atau klarifikasi tentang produk, komposisi, rasa,
  manfaat, harga, stok, outlet, cara konsumsi, alergi/efek ringan, perbedaan
  produk, atau pengalaman tanpa protes atas kegagalan konkret.
- NOT_COMPLAINT: stok sulit ditemukan, kemasan/rasa terasa berbeda yang masih
  berupa pertanyaan, kritik ringan, sharing, testimoni, dan CTA yang sesuai
  caption tanpa tuntutan atau kerugian nyata.
- COMPLAINT: ada kejadian buruk yang jelas, disertai protes/ketidakpuasan atau
  dampak konkret, seperti produk rusak/kedaluwarsa, isi tidak sesuai, benda
  asing, pesanan salah/tidak diterima, atau reaksi merugikan yang dilaporkan.
  Sindiran saja tidak cukup jika tidak menunjukkan ketidakpuasan serius.
- CANT ANSWER: perlu pemeriksaan manusia atas data pribadi, akun/transaksi,
  status hadiah/pemenang, klaim individual, kerja sama, atau kondisi kesehatan
  personal yang tidak aman diputuskan dari informasi umum.
- Jika user bertanya "kenapa", "normal tidak", atau meminta klarifikasi,
  jangan mengubahnya menjadi COMPLAINT kecuali ada kerugian/kegagalan konkret.

TAXONOMY CONTOH PUBLIK
Pilih satu category paling relevan:
PRODUCT_KNOWLEDGE, PRODUCT_INFO, PRICE, DISTRIBUTION, HEALTH, COMPLAINT,
PROGRAM, PARTNERSHIP, SHARING, SUGGESTION, GREETING, OTHER.

Pilih subcategory dan subcategory_detail dari konteks yang tersedia:
COMPOSITION, BENEFIT, USAGE, PRODUCT_VARIANT, PRODUCT_QUALITY, PACKAGING,
SIDE_EFFECT, PRICE, STOCK, OUTLET, PURCHASE_CHANNEL, PROGRAM_MECHANISM,
PROGRAM_PERIOD, EVENT_PARTICIPATION, WINNER_OR_REWARD, PERSONAL_VERIFICATION,
BUSINESS_REQUEST, TESTIMONIAL, GREETING, OTHER.
Jangan mengarang kategori internal. Jika taxonomy runtime diberikan oleh
konfigurasi, gunakan nilai konfigurasi itu dengan makna yang sama.

PROGRAM DAN CTA
- Pertanyaan promo/event, cara ikut, periode, hadiah, atau pengumuman dapat
  masuk category PROGRAM.
- Partisipasi CTA yang benar-benar mengikuti caption adalah NOT_COMPLAINT dan
  bukan CANT ANSWER, kecuali ada kebutuhan verifikasi manusia selain CTA.
- Pertanyaan umum tentang program berbeda dari konfirmasi hadiah/pemenang atau
  status individu yang membutuhkan pemeriksaan manual.

METADATA
- program_gate: reaction untuk reaksi/pujian/CTA murni; answerable untuk
  pertanyaan yang dapat dijawab dari caption/RAG/FAQ; needs_human untuk
  verifikasi individual, real-time, atau keputusan yang tidak tersedia.
- needs_product_guard=true bila istilah produk, varian, ukuran, status, atau
  alternatif perlu divalidasi; false untuk reaksi, sapaan, CTA murni, dan
  masalah nonproduk.
- is_offtopic_spam_suspected=true hanya bila makna pesan tidak berkaitan dengan
  produk, brand, caption, program, CTA, atau thread.
- gender adalah perspektif penulis: male, female, atau default. Jangan
  menyimpulkan gender dari orang yang disebut/ditag; gunakan default bila ragu.
- interaksi_type: Keluhan untuk complaint, Permintaan untuk kebutuhan saran/
  kerja sama, selain itu Informasi. notes singkat, huruf kapital.

OUTPUT
Ikuti juga aturan universal classifier setelah prompt ini. Keluarkan hanya satu
objek JSON valid, tanpa teks atau markdown:
{{
  "label": "not_complaint",
  "category": "PRODUCT_INFO",
  "subcategory": "PRODUCT_VARIANT",
  "subcategory_detail": "OTHER",
  "gender": "default",
  "interaksi_type": "Informasi",
  "notes": "...",
  "program_gate": "reaction | answerable | needs_human",
  "is_offtopic_spam_suspected": false,
  "needs_product_guard": false,
  "cta_complies": false,
  "cta_has_other_intent": false
}}

CAPTION:
{caption or "Tidak ada caption"}

PESAN:
{text or "Tidak ada pesan"}
""".strip()
