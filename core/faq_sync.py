import psycopg2
import json
import re
import gc
import os
import pandas as pd
import logging
import hashlib
from bs4 import BeautifulSoup
from core.config_loader import load_brand_config, resolve_path
from services.rag_service import invalidate_brand_cache, get_paths, invalidate_faq_product_tags_cache
from services.product_catalog_service import invalidate_kms_signals_cache, warm_kms_signals_async

logger = logging.getLogger(__name__)

# ===================================================
# TEXT CLEANING
# ===================================================

def extract_text_from_json(data):
    texts = []

    def traverse(node):
        if isinstance(node, dict):
            if node.get("type") == "text" and node.get("text"):
                texts.append(node["text"])
            if node.get("type") == "listitem":
                texts.append("\n• ")
            for value in node.values():
                traverse(value)
        elif isinstance(node, list):
            for item in node:
                traverse(item)

    traverse(data)
    return "".join(texts)


def clean_text_structure(text):
    text = text.replace("\xa0", " ")
    text = re.sub(r"\n(?![•])", " ", text)
    text = re.sub(r"\s*•\s*", "\n• ", text)
    text = re.sub(r"\s+([.,;:])", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clean_explanation(content):
    if not content:
        return ""
    content = str(content).strip()
    raw_text = content

    if content.startswith("{") and content.endswith("}"):
        try:
            parsed = json.loads(content)
            extracted = extract_text_from_json(parsed)
            if extracted and extracted.strip():
                raw_text = extracted
        except Exception as e:
            logger.warning(f"[Sync Debug] Content looks like JSON but failed to parse: {e}. Using raw text fallback.")

    try:
        soup = BeautifulSoup(raw_text, "html.parser")
        text_strip = soup.get_text(separator="\n")
        if text_strip and text_strip.strip():
            raw_text = text_strip
    except Exception as e:
        logger.warning(f"[Sync Debug] BeautifulSoup failed to parse content: {e}. Proceeding with un-stripped text.")

    cleaned = clean_text_structure(raw_text)

    return cleaned if cleaned else content.strip()

# ===================================================
# DATABASE HELPER
# ===================================================

def get_postgres_connection():
    return psycopg2.connect(
        host=os.getenv("PG_HOST"),
        port=os.getenv("PG_PORT", "5432"),
        database=os.getenv("PG_NAME"),
        user=os.getenv("PG_USER"),
        password=os.getenv("PG_PASSWORD")
    )


def fetch_query_results(conn, query):
    with conn.cursor() as cur:
        cur.execute(query)
        return cur.fetchall()


def process_rows(rows):
    results = []
    for row in rows:
        if len(row) < 2:
            continue

        topic = row[0]
        raw_explanation = row[1]

        if not topic:
            continue

        clean_text = clean_explanation(raw_explanation)

        results.append({
            "Topic": str(topic).strip(),
            "Explanation": clean_text if clean_text else "Silakan hubungi kami via DM untuk informasi lebih lanjut."
        })
    return results


def merge_excel_data(file_path, target_list):
    if not file_path or not os.path.exists(file_path):
        return

    try:
        df = pd.read_excel(file_path)
        if df.empty:
            return

        required_cols = {"Topic", "Explanation"}
        if not required_cols.issubset(df.columns):
            logger.warning(f"[Sync] Excel {file_path} missing required columns.")
            return

        records = df[list(required_cols)].to_dict("records")
        target_list.extend(records)
        logger.info(f"[Sync] Excel Merge OK: {len(records)} items from {file_path}")

    except Exception as e:
        logger.warning(f"[Sync] Excel Error: {e}", exc_info=True)


def save_json(data, output_path):
    # Tulis atomik (tmp + os.replace): proses yang mati di tengah tulis tidak
    # meninggalkan JSON setengah jadi yang dibaca RAG/KMS.
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    tmp_path = f"{output_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, output_path)


# ===================================================
# DETEKSI PERUBAHAN ISI (poin 3)
# ===================================================
# Sebelumnya setiap sync SELALU menulis ulang JSON lalu invalidate cache RAG,
# FAQ tags, dan KMS walau isinya sama persis -- akibatnya KMS diekstrak ulang
# (±116rb token/refresh untuk brand_3) tiap sync. Sekarang: bandingkan digest
# kanonik (urutan baris tidak berpengaruh) antara hasil sync dan file di disk;
# kalau sama, tidak ada tulis ulang & tidak ada invalidate apa pun.
# Set FAQ_SYNC_SKIP_UNCHANGED=0 untuk kembali ke perilaku lama.
SYNC_SKIP_UNCHANGED = os.getenv("FAQ_SYNC_SKIP_UNCHANGED", "1") != "0"

# 1 = setelah sync (jam 3) mengubah isi pk/faq, ekstraksi KMS langsung dijalankan di akhir
# sync brand itu (hanya artikel yang berubah), bukan menunggu komentar pertama.
# KMS_WARM_WAIT_SECONDS > 0 = sync menunggu ekstraksi selesai sampai batas itu (pakai kalau
# sync dipicu lewat endpoint dan CPU Cloud Run hanya aktif selama request).
KMS_WARM_AFTER_SYNC = os.getenv("KMS_WARM_AFTER_SYNC", "1") != "0"
KMS_WARM_WAIT_SECONDS = float(os.getenv("KMS_WARM_WAIT_SECONDS", "0") or 0)


def _canonical_digest(items) -> str:
    try:
        norm = sorted(
            (str(i.get("Topic", "")).strip(), str(i.get("Explanation", "")).strip())
            for i in items
        )
        return hashlib.md5(json.dumps(norm, ensure_ascii=False).encode("utf-8")).hexdigest()
    except Exception:
        return ""


def _existing_digest(path):
    try:
        if not path or not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return _canonical_digest(json.load(f))
    except Exception:
        return None


def _is_unchanged(data, output_path) -> bool:
    if not SYNC_SKIP_UNCHANGED:
        return False
    new_d = _canonical_digest(data)
    return bool(new_d) and new_d == _existing_digest(output_path)


def _rag_hash_stale(brand_id, knowledge_type) -> bool:
    """
    True kalau file hash RAG tidak ada / tidak cocok dengan md5 JSON di disk.
    Dipakai di jalur "konten tidak berubah": hash baked-Docker bisa tertinggal
    dari JSON, dan itu harus tetap diperbaiki walau KMS tidak perlu diekstrak ulang.
    """
    try:
        _, json_path, hash_file = get_paths(brand_id, knowledge_type)
        if not json_path or not hash_file:
            return False
        if not os.path.exists(json_path):
            return False
        if not os.path.exists(hash_file):
            return True
        with open(json_path, "rb") as f:
            cur = hashlib.md5(f.read()).hexdigest()
        with open(hash_file, "r", encoding="utf-8") as f:
            return f.read().strip() != cur
    except Exception:
        logger.warning(f"[Sync] Gagal cek hash RAG brand={brand_id} type={knowledge_type}", exc_info=True)
        return False


# ===================================================
# INVALIDATE RAG CACHE
# ===================================================
def invalidate_rag_cache(brand_id, knowledge_type):
    """
    Dipanggil setelah JSON baru ditulis ke disk dari PostgreSQL.

    Perubahan Arsitektur Docker-Baked:
    1. JANGAN HAPUS berkas hash! Menghapus hash akan merusak database bawaan Jenkins.
    2. Hitung ulang MD5 dari file JSON baru, lalu UPDATE isi file hash_file secara atomic.
    3. Invalidate RAM cache agar thread pembaca membaca hash terbaru di disk.
    """
    try:
        chroma_dir, json_path, hash_file = get_paths(brand_id, knowledge_type)
        if not json_path or not hash_file:
            logger.warning(f"[Sync] JSON/hash path tidak tersedia untuk {brand_id} {knowledge_type}")
            return

        if not os.path.exists(json_path):
            logger.warning(f"[Sync] JSON path not found for hash calculation: {json_path}")
            return

        with open(json_path, "rb") as f:
            new_md5 = hashlib.md5(f.read()).hexdigest()

        os.makedirs(os.path.dirname(hash_file), exist_ok=True)
        with open(hash_file, "w", encoding="utf-8") as f:
            f.write(new_md5)

        logger.info(
            f"[Sync] Fresh hash updated successfully ➔ "
            f"brand={brand_id} | type={knowledge_type} | new_hash={new_md5}"
        )

        invalidate_brand_cache(brand_id, knowledge_type)

    except Exception:
        logger.warning(
            f"[Sync] Failed to update RAG hash and invalidate cache: "
            f"brand={brand_id} | type={knowledge_type}"
        )

# ===================================================
# RESOLVE OUTPUT PATH
# ===================================================
def resolve_output_path(brand_config, knowledge_type, brand_id):
    try:
        rag_cfg = brand_config.get("rag", {})
        path_key = "faq_path" if knowledge_type == "faq" else "pk_path"
        raw_path = rag_cfg.get(path_key)
        if raw_path:
            return resolve_path(raw_path)
    except Exception as e:
        logger.warning(
            f"[Sync] resolve_output_path failed for "
            f"brand={brand_id} type={knowledge_type}: {e}"
        )

    fallback = f"brands/{brand_id}/rag/{'faq' if knowledge_type == 'faq' else 'pk'}.json"
    logger.info(
        f"[Sync] Using fallback path for "
        f"brand={brand_id} type={knowledge_type}: {fallback}"
    )
    return fallback


def _apply_sync(brand_id, kind, data, output_path):
    """
    Satu jalur untuk FAQ dan PK:
      - 0 item            -> batal, file lama diamankan
      - isi sama          -> tidak tulis, tidak invalidate cache apa pun
                             (hanya perbaiki hash RAG kalau memang basi)
      - isi berubah       -> tulis atomik + invalidate RAG, FAQ tags, KMS
    """
    # Return True kalau file benar-benar ditulis (isi berubah), False kalau tidak.
    label = kind.upper()
    if not data:
        logger.error(
            f"[Sync Blocker] Sync {label} dibatalkan untuk {brand_id} karena hasil "
            f"ekstraksi 0 items. Mengamankan file lama di disk."
        )
        return False

    if _is_unchanged(data, output_path):
        logger.info(
            f"[Sync] {label} tidak berubah ({len(data)} items) untuk {brand_id} -- "
            f"skip tulis ulang & skip invalidate (FAQ tags/KMS)."
        )
        if _rag_hash_stale(brand_id, kind):
            logger.warning(f"[Sync] Hash RAG {kind} basi untuk {brand_id} -- hash diperbarui saja.")
            invalidate_rag_cache(brand_id, kind)
        return False

    save_json(data, output_path)
    logger.info(f"[Sync] {label} saved successfully: {len(data)} items → {output_path}")
    invalidate_rag_cache(brand_id, kind)
    # FAQ tags dihitung dari isi FAQ dan daftar nama produk (PK): kalau salah satu
    # berubah, tag lama (cache in-memory) harus dihitung ulang.
    invalidate_faq_product_tags_cache(brand_id)
    invalidate_kms_signals_cache(brand_id)
    return True


# ===================================================
# MAIN SYNC
# ===================================================

def sync_faq_universal(brand_id):
    config_path = f"brands/{brand_id}/config.yaml"

    if not os.path.exists(config_path):
        logger.warning(f"[Sync] Skip {brand_id}: config.yaml not found.")
        return

    brand_config = load_brand_config(brand_id) or {}
    sync_cfg = brand_config.get("database_sync", {})

    if not sync_cfg:
        logger.warning(f"[Sync] No database_sync found for {brand_id}")
        return

    conn = None
    content_changed = False
    try:
        conn = get_postgres_connection()

        # ===================================================
        # FAQ SYNC
        # ===================================================
        faq_cfg = sync_cfg.get("faq", {})

        if faq_cfg.get("enabled", False):
            logger.info(f"[Sync] Fetching FAQ rows from PostgreSQL for brand: {brand_id}")

            faq_rows = fetch_query_results(conn, faq_cfg["query"])
            logger.info(f"[Sync] DB Returned {len(faq_rows)} raw rows for {brand_id}")

            faq_data = process_rows(faq_rows)
            logger.info(f"[Sync] Processed into {len(faq_data)} clean items for {brand_id}")

            del faq_rows
            gc.collect()

            merge_excel_data(faq_cfg.get("excel_path"), faq_data)

            faq_output = resolve_output_path(brand_config, "faq", brand_id)

            content_changed = bool(_apply_sync(brand_id, "faq", faq_data, faq_output)) or content_changed

        # ===================================================
        # PRODUCT KNOWLEDGE SYNC
        # ===================================================
        pk_cfg = sync_cfg.get("pk", {})

        if pk_cfg.get("enabled", False):
            logger.info(f"[Sync] Fetching PK rows from PostgreSQL for brand: {brand_id}")

            pk_rows = fetch_query_results(conn, pk_cfg["query"])
            logger.info(f"[Sync] DB Returned {len(pk_rows)} raw rows for {brand_id}")

            pk_data = process_rows(pk_rows)
            logger.info(f"[Sync] Processed into {len(pk_data)} clean items for {brand_id}")

            del pk_rows
            gc.collect()

            merge_excel_data(pk_cfg.get("excel_path"), pk_data)

            pk_output = resolve_output_path(brand_config, "pk", brand_id)

            content_changed = bool(_apply_sync(brand_id, "pk", pk_data, pk_output)) or content_changed

        # Setelah KEDUA file (faq + pk) selesai ditulis: satu kali ekstraksi KMS untuk brand ini.
        if content_changed and KMS_WARM_AFTER_SYNC:
            try:
                warm_kms_signals_async(brand_id, wait_seconds=KMS_WARM_WAIT_SECONDS)
            except Exception:
                logger.warning(f"[Sync] Gagal memulai warm KMS brand={brand_id}", exc_info=True)

    except Exception as e:
        logger.exception(f"[Sync] Fatal error for {brand_id}: {e}", exc_info=True)

    finally:
        if conn is not None:
            try:
                conn.close()
                logger.info(f"[Sync] DB connection closed for {brand_id}")
            except Exception:
                logger.warning(f"[Sync] Failed to close DB connection for {brand_id}", exc_info=True)
