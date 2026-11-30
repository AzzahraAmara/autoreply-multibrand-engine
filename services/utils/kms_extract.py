
import os
import sys

def _find_root():
    """Naik dari lokasi script sampai ketemu folder yang punya brands/ dan services/ (root project),
    jadi script boleh ditaruh di scripts/ maupun services/utils/."""
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(5):
        if os.path.isdir(os.path.join(d, "brands")) and os.path.isdir(os.path.join(d, "services")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return os.getcwd()


ROOT = _find_root()
sys.path.insert(0, ROOT)
os.chdir(ROOT)  # path brands/<brand>/... relatif ke root project

try:
    from dotenv import load_dotenv
    # Path eksplisit ke .env di root project (tidak bergantung pada lokasi script / cwd).
    _ENV_PATH = os.path.join(ROOT, ".env")
    _ENV_LOADED = load_dotenv(_ENV_PATH) if os.path.exists(_ENV_PATH) else load_dotenv()
except Exception as _e:
    _ENV_PATH, _ENV_LOADED = None, False
    print(f"PERHATIAN: gagal memuat .env ({_e})")

# Sync di script ini TIDAK boleh memicu ekstraksi background (thread daemon mati saat script
# selesai dan akan dobel dengan ekstraksi sinkron di bawah). Harus di-set SEBELUM faq_sync di-import.
os.environ["KMS_WARM_AFTER_SYNC"] = "0"

from services import product_catalog_service as pcs  # noqa: E402


def _all_brands():
    base = os.path.join(ROOT, "brands")
    if not os.path.isdir(base):
        return []
    return sorted(d for d in os.listdir(base)
                  if os.path.isdir(os.path.join(base, d)) and not d.startswith("__"))


def warm(brand: str, api_key: str, synced: bool = False) -> bool:
    arts = pcs.get_kms_articles_cached(brand)
    if not arts:
        if synced:
            # Setelah --sync artikel tetap kosong = sync gagal (mis. Postgres tak terjangkau).
            # Jangan lolos diam-diam: di Jenkins ini akan mem-bake image tanpa cache KMS.
            print(f"[{brand}] GAGAL: tidak ada artikel setelah sync (cek log [Sync] di atas, env PG_*)")
            return False
        print(f"[{brand}] tidak ada artikel KMS (pk.json/faq.json kosong?) -> dilewati")
        return True
    before = pcs._kms_disk_load(brand) or {}
    todo = sum(1 for a in arts if pcs._kms_article_key(brand, a) not in before)
    print(f"[{brand}] artikel={len(arts)} | belum ada di cache={todo}")
    signals = pcs._extract_kms_product_signals(brand, arts, api_key)
    after = pcs._kms_disk_load(brand) or {}
    covered = sum(1 for a in arts if pcs._kms_article_key(brand, a) in after)
    print(
        f"[{brand}] selesai | coverage={covered}/{len(arts)} ({covered / len(arts):.0%}) | "
        f"discontinued={len(signals.get('discontinued', []))} | aktif={len(signals.get('active_mentioned', []))} | "
        f"file={pcs._kms_cache_file(brand)}"
    )
    return covered == len(arts)


def main(args):
    do_sync = "--sync" in args
    args = [a for a in args if a != "--sync"]
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        sys.exit("GEMINI_API_KEY belum diisi (.env atau env)")
    if os.getenv("KMS_CACHE_DIR"):
        print("PERHATIAN: KMS_CACHE_DIR terisi -> file TIDAK jatuh di samping pk.json.")
    brands = _all_brands() if args == ["--all"] else args
    if do_sync:
        print(f"[env] .env={_ENV_PATH} terbaca={_ENV_LOADED} | PG_HOST={os.getenv('PG_HOST')!r} "
              f"PG_PORT={os.getenv('PG_PORT')!r} PG_NAME={os.getenv('PG_NAME')!r} PG_USER={os.getenv('PG_USER')!r}")
        if not os.getenv("PG_HOST"):
            print("PERHATIAN: PG_HOST kosong -> psycopg2 akan memakai localhost. Isi PG_HOST/PG_PORT/"
                  "PG_NAME/PG_USER/PG_PASSWORD di .env (atau env Jenkins).")
    ok = True
    for b in brands:
        if do_sync:
            from core.faq_sync import sync_faq_universal
            print(f"[{b}] sync PostgreSQL -> pk.json/faq.json ...")
            sync_faq_universal(b)
        ok = warm(b, api_key, synced=do_sync) and ok
    if not ok:
        sys.exit("coverage belum 100% untuk sebagian brand; jalankan ulang (hanya artikel kurang yang diekstrak)")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("pemakaian: python <path script> [--sync] <brand ...> | --all")
    main(sys.argv[1:])
