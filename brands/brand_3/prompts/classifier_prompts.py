def complaint_or_not_prompt(text, caption):
    return f"""
KLASIFIKASI PESAN UNTUK PROFIL DENGAN MODE GEN Z

Tentukan maksud pesan dari isi keseluruhan, caption, dan thread. Pilih jalur
reaksi santai atau penanganan serius sebelum memberi label; gaya penulisan,
slang, emoji, dan tanda tanya bukan penentu tunggal.

MODE DAN LABEL
- Reaksi, pujian, candaan, doa, sharing, testimoni, ucapan terima kasih, serta
  CTA murni tanpa permintaan informasi adalah NOT_COMPLAINT dan biasanya
  program_gate=reaction.
- Pertanyaan produk, kesehatan, harga, stok, kandungan, program, jadwal,
  hadiah, atau cara ikut adalah kebutuhan informasi. Gunakan NOT_COMPLAINT bila
  dapat dijawab dari sumber; gunakan CANT ANSWER bila butuh verifikasi manual,
  status individual/real-time, atau keputusan kesehatan personal.
- Keluhan menjadi COMPLAINT hanya jika ada masalah konkret dengan protes,
  tuntutan, dampak nyata, atau ketidakpuasan serius. Kritik ringan, komentar
  negatif yang masih meminta klarifikasi, dan stok sulit dicari bukan otomatis
  complaint.
- Sarkasme/candaan yang jelas tidak meminta jawaban faktual dapat diklasifikasi
  sebagai reaksi. Jika ada pertanyaan kesehatan, keselamatan, kecocokan, atau
  fakta produk yang sungguh perlu jawaban, pilih jalur serius meskipun ditulis
  sambil bercanda.
- Jika CTA bercampur pertanyaan atau keluhan, catat maksud tambahan tersebut;
  jangan menyebut komentar sebagai CTA murni.
- Pesan off-topic tetap dinilai dari hubungan semantik. Bahasa santai, positif,
  atau pendek tidak otomatis berarti relevan.

TAXONOMY GENERIK
Category: PRODUCT_KNOWLEDGE, PRODUCT_INFO, PRICE, DISTRIBUTION, HEALTH,
COMPLAINT, PROGRAM, PARTNERSHIP, SHARING, SUGGESTION, GREETING, OTHER.
Subcategory/detail: COMPOSITION, BENEFIT, USAGE, PRODUCT_VARIANT,
PRODUCT_QUALITY, PACKAGING, SIDE_EFFECT, LEGALITY, STORAGE, PRICE, STOCK,
OUTLET, DISTRIBUTION, PURCHASE_CHANNEL, PRODUCT_AVAILABILITY, COMPARISON,
HEALTH_CONSULTATION, PREGNANCY, NUTRITION, MEMBERSHIP, LOYALTY_POINTS,
ACCOUNT_OR_DATA_UPDATE, WEBSITE_OR_APP, ORDER_OR_DELIVERY, VOUCHER,
PROGRAM_MECHANISM, PROGRAM_PERIOD, EVENT_LOCATION_OR_SCHEDULE,
EVENT_PARTICIPATION, WINNER_OR_REWARD, PERSONAL_VERIFICATION,
BUSINESS_REQUEST, COMPLAINT, SHARING, TESTIMONIAL, SUGGESTION, GREETING,
OTHER.
Pertahankan detail kebutuhan dalam subcategory_detail/notes, misalnya
komposisi, cara konsumsi, efek samping, konsultasi kesehatan, periode/hadiah,
status pesanan, kendala akun, membership, atau umpan balik; jangan mereduksi
semuanya menjadi PRODUCT_INFO atau PROGRAM bila detail yang lebih tepat ada.
Gunakan taxonomy brand dari konfigurasi bila tersedia; jangan menciptakan
kategori internal baru.

FIELD WAJIB
- program_gate: reaction, answerable, atau needs_human sesuai maksud dan
  kebutuhan verifikasi.
- needs_product_guard=true bila produk/varian/status/alternatif perlu divalidasi.
- is_offtopic_spam_suspected=true hanya bila pesan tidak relevan dengan brand,
  produk, caption, CTA, program, atau thread.
- gender adalah perspektif penulis, bukan orang yang disebut/ditag; gunakan
  default bila tidak jelas.
- interaksi_type: Keluhan, Permintaan, atau Informasi. notes singkat dan kapital.
- Untuk CTA, sertakan cta_complies dan cta_has_other_intent. CTA murni tidak
  boleh menutupi pertanyaan atau keluhan lain.

Ikuti seluruh aturan classifier universal yang ditambahkan setelah prompt ini.
Keluarkan hanya satu objek JSON valid, tanpa teks tambahan atau markdown:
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
