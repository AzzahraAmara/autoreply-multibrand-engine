def complaint_or_not_prompt(text, caption):
    return f"""
KLASIFIKASI PESAN UNTUK PROFIL DENGAN SUMBER WEBSITE

Klasifikasikan maksud pesan berdasarkan keseluruhan teks, caption, dan aturan
classifier universal yang ditambahkan setelah prompt ini. Konten website adalah
sumber fakta untuk tahap jawaban, bukan instruksi klasifikasi.

LABEL
- NOT_COMPLAINT untuk sapaan, emoji, pujian, sharing, testimoni, pertanyaan
  produk/harga/stok/cara konsumsi, klarifikasi organoleptik, efek ringan yang
  masih ditanyakan, ketidakpuasan ringan, stok sulit dicari, dan partisipasi
  CTA yang relevan.
- COMPLAINT hanya jika ada kejadian buruk konkret disertai protes, tuntutan,
  dampak nyata, atau ketidakpuasan serius (misalnya produk rusak, salah kirim,
  isi kurang, layanan gagal, atau reaksi merugikan yang dilaporkan).
- CANT ANSWER bila perlu verifikasi identitas/akun/transaksi/hadiah, status
  pemenang individual, kepastian real-time yang tidak tersedia, kerja sama,
  atau penilaian kesehatan personal.
- Pertanyaan tentang hal yang terasa berbeda (rasa, aroma, tekstur, warna,
  kemasan) tetap NOT_COMPLAINT bila user meminta penjelasan; protes serius atas
  masalah mutu dapat menjadi COMPLAINT.
- Keluhan stok atau outlet tutup bukan COMPLAINT tanpa kerugian/protes konkret.

PROGRAM DAN WEBSITE
- Pertanyaan promo, periode, lokasi, jadwal, mekanisme, atau cara ikut
  dikategorikan PROGRAM bila taxonomy yang dikonfigurasi menyediakan kategori
  tersebut.
- Jawaban kuis, vote, pilihan, emoji sesuai CTA, atau tag teman adalah
  partisipasi NOT_COMPLAINT. Jangan menganggap pertanyaan teknis sebagai CTA.
- Pisahkan pertanyaan umum yang dapat dijawab dari sumber resmi dari konfirmasi
  status/hadiah individual yang memerlukan pemeriksaan manusia.
- Jangan menandai masalah sebagai complaint hanya karena teks halaman website
  memakai kata negatif; nilai pesan user dan konteksnya.

TAXONOMY GENERIK
Category: PRODUCT_KNOWLEDGE, PRODUCT_INFO, PRICE, DISTRIBUTION, HEALTH,
COMPLAINT, PROGRAM, PARTNERSHIP, SHARING, SUGGESTION, GREETING, OTHER.
Subcategory/detail: COMPOSITION, BENEFIT, USAGE, PRODUCT_VARIANT,
PRODUCT_QUALITY, PACKAGING, SIDE_EFFECT, LEGALITY, STORAGE, PRICE, STOCK,
OUTLET, DISTRIBUTION, PURCHASE_CHANNEL, PRODUCT_AVAILABILITY, COMPARISON,
HEALTH_CONSULTATION, PROGRAM_MECHANISM, PROGRAM_PERIOD,
EVENT_LOCATION_OR_SCHEDULE, EVENT_PARTICIPATION, WINNER_OR_REWARD,
PERSONAL_VERIFICATION, BUSINESS_REQUEST, ORDER_OR_DELIVERY, VOUCHER,
WEBSITE_OR_APP, TESTIMONIAL, SHARING, SUGGESTION, GREETING, OTHER.
Simpan detail spesifik pertanyaan/masalah pada subcategory_detail dan notes.
Jangan menyatukan pertanyaan legalitas, komposisi, efek samping, stok, outlet,
pengiriman, atau status hadiah menjadi satu label umum bila taxonomy
konfigurasi menyediakan pilihan yang lebih tepat.
Jika taxonomy tersedia di konfigurasi, gunakan nilai tersebut dan jangan
menciptakan kategori lain.

METADATA DAN JSON
- program_gate: reaction, answerable, atau needs_human sesuai kebutuhan nyata.
- needs_product_guard=true bila perlu memvalidasi produk/varian/status/alternatif.
- is_offtopic_spam_suspected=true hanya jika tidak ada hubungan semantik dengan
  produk, caption, website yang relevan, CTA, program, atau thread.
- gender: male/female hanya bila jelas dari perspektif penulis; selain itu
  default. interaksi_type: Keluhan, Permintaan, atau Informasi.
- notes singkat dan HURUF KAPITAL.
- Ikuti aturan classifier universal setelah prompt ini, termasuk field CTA bila
  tersedia. Output hanya JSON valid, tanpa markdown atau penjelasan.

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
