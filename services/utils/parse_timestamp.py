from datetime import datetime, timezone, timedelta

WIB = timezone(timedelta(hours=7))


def timestamp_to_wib(timestamp):
    # 1. Jika inputnya Float (Hasil dari time.time())
    if isinstance(timestamp, (float, int)):
        dt_utc = datetime.fromtimestamp(timestamp, tz=timezone.utc)

    # 2. Jika inputnya String (Hasil dari API Instagram)
    elif isinstance(timestamp, str):
        try:
            dt_utc = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            dt_utc = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S")
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)

    # 3. Jika inputnya sudah Datetime object
    elif isinstance(timestamp, datetime):
        dt_utc = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)

    else:
        # Biar gak crash lagi, kita kasih fallback ke waktu sekarang jika tipe gak dikenal
        return datetime.now(WIB).replace(tzinfo=None)

    # Kembalikan sebagai WIB tanpa timezone info (naive) agar cocok dengan SQL Server
    return dt_utc.astimezone(WIB).replace(tzinfo=None)


def format_post_timestamp(raw_timestamp: str) -> str:
    """Convert timestamp ISO8601 dari IG Graph API jadi teks WIB yang gampang dibaca LLM."""
    if not raw_timestamp:
        return "Tidak diketahui"
    try:
        dt_wib = timestamp_to_wib(raw_timestamp)
        return dt_wib.strftime("%d %B %Y, %H:%M WIB")
    except Exception:
        return "Tidak diketahui"