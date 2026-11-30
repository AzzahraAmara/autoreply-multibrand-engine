import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

BASE_URL = "https://example.com"
FAQ_URL = "https://example.com/faq"

# Seed URLs mempertahankan struktur sumber dengan nama sensitif disamarkan.
PK_SEED_URLS = [
    "https://example.com/",
    "https://example.com/rangkaian-produk-brand-2",
    "https://example.com/perencanaan-kehamilan",
    "https://example.com/ingredients",
    "https://example.com/tanya-jawab-bareng-ahli",
    "https://example.com/produk/produk-a",
    "https://example.com/produk/produk-b",
]
PK_MAX_DEPTH = 3
PK_MAX_PAGES = 150

# Halaman boilerplate di-skip karena FAQ diproses terpisah.
EXCLUDE_PATH_PATTERNS = [
    "faq",
    "kebijakan-privasi",
    "sitemap",
    "node/",
]

OUTPUT_FAQ = Path("brands/brand_2/rag/faq.json")
OUTPUT_PK = Path("brands/brand_2/rag/pk.json")

# Penanda referensi yang mengakhiri isi satu blok FAQ.
REFERENSI_MARKER = re.compile(r"^\**referensi\s*:?\**", re.IGNORECASE)

# Pertanyaan FAQ biasanya pendek dan diakhiri tanda tanya.
QUESTION_PATTERN = re.compile(r"^.{5,220}\?$")


def fetch_html(url: str, retries: int = 3, delay: float = 1.5) -> str:
    last_err = None
    for _ in range(retries):
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            return response.text
        except requests.RequestException as exc:
            last_err = exc
            time.sleep(delay)
    raise RuntimeError(
        f"Gagal mengambil {url} setelah {retries} percobaan: {last_err}"
    )


def clean_lines(html: str) -> list[str]:
    """Ambil teks terlihat per baris setelah elemen nonkonten dihapus."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()

    return [
        line.strip()
        for line in soup.get_text("\n").split("\n")
        if line.strip()
    ]


def parse_faq(html: str) -> list[dict]:
    """Parse blok FAQ menjadi entri Topic dan Explanation."""
    lines = clean_lines(html)
    faqs = []
    current_question = None
    current_body = []

    def flush():
        if current_question and current_body:
            faqs.append({
                "Topic": current_question,
                "Explanation": " ".join(current_body).strip(),
            })

    for line in lines:
        is_reference = bool(REFERENSI_MARKER.match(line))
        looks_like_question = bool(QUESTION_PATTERN.match(line)) and not is_reference

        if looks_like_question:
            flush()
            current_question = line
            current_body = []
        elif current_question:
            current_body.append(line)

    flush()
    return [entry for entry in faqs if len(entry["Explanation"]) > 15]


def parse_pk(html: str, source_url: str) -> list[dict]:
    """Pisahkan tabel dan section halaman menjadi entri knowledge terpisah."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()

    entries = []

    for table in soup.find_all("table"):
        rows = []
        for row in table.find_all("tr"):
            cells = [
                cell.get_text(strip=True)
                for cell in row.find_all(["td", "th"])
            ]
            if cells:
                rows.append(" - ".join(cells))
        if rows:
            entries.append({
                "Topic": f"Komposisi/Kandungan ({source_url})",
                "Explanation": "; ".join(rows),
            })
        table.decompose()

    headings = soup.find_all(["h1", "h2", "h3"])
    if headings:
        for heading in headings:
            title = heading.get_text(strip=True)
            if not title:
                continue
            body_parts = []
            for sibling in heading.find_next_siblings():
                if sibling.name in ("h1", "h2", "h3"):
                    break
                text = sibling.get_text(" ", strip=True)
                if text:
                    body_parts.append(text)
            body = " ".join(body_parts).strip()
            if len(body) > 15:
                entries.append({"Topic": title, "Explanation": body})
    else:
        text = soup.get_text(" ", strip=True)
        if len(text) > 15:
            entries.append({
                "Topic": f"Info Produk ({source_url})",
                "Explanation": text,
            })

    return entries


def is_excluded(path: str) -> bool:
    path_lower = path.lower()
    return any(pattern in path_lower for pattern in EXCLUDE_PATH_PATTERNS)


def extract_internal_links(html: str, current_url: str) -> set[str]:
    """Ambil link satu host dan abaikan halaman yang tidak relevan."""
    soup = BeautifulSoup(html, "lxml")
    links = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue

        absolute_url = urljoin(current_url, href)
        absolute_url = absolute_url.split("#")[0].split("?")[0].rstrip("/")
        if not absolute_url.startswith(BASE_URL):
            continue

        path = absolute_url[len(BASE_URL):]
        if not path or is_excluded(path):
            continue
        links.add(absolute_url)
    return links


def crawl_pk_pages() -> list[dict]:
    """Crawl halaman seed dengan BFS dan parse halaman unik hingga batas."""
    visited = set()
    queue = [(url.rstrip("/"), 0) for url in PK_SEED_URLS]
    all_entries = []

    while queue and len(visited) < PK_MAX_PAGES:
        url, depth = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)

        print(f"[PK crawl] ({depth}) {url}")
        try:
            html = fetch_html(url)
        except RuntimeError as exc:
            print(f"  -> dilewati, gagal mengambil halaman: {exc}")
            continue

        all_entries.extend(parse_pk(html, url))
        if depth < PK_MAX_DEPTH:
            for link in extract_internal_links(html, url):
                if link not in visited:
                    queue.append((link, depth + 1))

        time.sleep(1)

    print(
        f"[PK crawl] selesai. {len(visited)} halaman di-crawl, "
        f"{len(all_entries)} entri terkumpul."
    )
    return all_entries


def main():
    OUTPUT_FAQ.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PK.parent.mkdir(parents=True, exist_ok=True)

    print(f"[FAQ] mengambil {FAQ_URL}")
    faq_html = fetch_html(FAQ_URL)
    faqs = parse_faq(faq_html)
    print(f"[FAQ] mendapat {len(faqs)} entri")

    with OUTPUT_FAQ.open("w", encoding="utf-8") as file:
        json.dump(faqs, file, ensure_ascii=False, indent=2)
    print(f"[FAQ] disimpan ke {OUTPUT_FAQ}")

    all_pk = crawl_pk_pages()
    with OUTPUT_PK.open("w", encoding="utf-8") as file:
        json.dump(all_pk, file, ensure_ascii=False, indent=2)
    print(f"[PK] disimpan ke {OUTPUT_PK} (total {len(all_pk)} entri)")


if __name__ == "__main__":
    main()
