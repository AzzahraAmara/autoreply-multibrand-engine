import os
import json
import logging
from datetime import datetime
import pytz

logger = logging.getLogger(__name__)

# Map nama hari ke key config
DAY_KEYS = {
    0: "monday",
    1: "tuesday",
    2: "wednesday",
    3: "thursday",
    4: "friday",
    5: "saturday",
    6: "sunday",
}

def is_agency_turn(brand_config: dict | None, timestamp: float | None = None) -> bool:
    """
    Mengecek apakah saat ini adalah waktu kerja agency berdasarkan config brand.
    Menggunakan timestamp saat event diterima oleh server untuk menghindari bias delay response.
    Jika brand tidak memiliki pengaturan agency, fungsi langsung mengembalikan False.
    """

    # Jika di config brand tidak diatur agency-nya, berarti full AI 24 jam
    if not isinstance(brand_config, dict):
        return False

    agency_cfg = brand_config.get("agency_handoff")
    if not isinstance(agency_cfg, dict):
        return False
    if not agency_cfg or not agency_cfg.get("enabled", False):
        return False

    # Set timezone ke WIB sesuai operasional
    tz  = pytz.timezone("Asia/Jakarta")
    now = datetime.fromtimestamp(timestamp, tz) if timestamp else datetime.now(tz)

    today_str        = now.strftime("%Y-%m-%d")
    current_time_str = now.strftime("%H:%M")
    day_name         = now.strftime("%A")
    day_key          = DAY_KEYS[now.weekday()]  # "monday", "saturday", dst

    working_hours = agency_cfg.get("working_hours", {})
    if not isinstance(working_hours, dict):
        logger.warning("[agency_checker] agency_handoff.working_hours harus berupa object")
        return False

    # ==========================================
    # DETEKSI FORMAT CONFIG: per-hari atau flat
    # ==========================================
    is_per_day = any(k in working_hours for k in DAY_KEYS.values())

    if is_per_day:
        # Format baru: per hari
        day_schedule = working_hours.get(day_key)

        # Hari tidak ada di config atau null → libur
        if not day_schedule:
            start_work = None
            end_work   = None
        else:
            if not isinstance(day_schedule, dict):
                return True
            start_work = str(day_schedule.get("start", "08:00")).strip()
            end_work   = str(day_schedule.get("end",   "16:30")).strip()
    else:
        # Format lama: flat start/end (berlaku Senin-Jumat saja)
        start_work = str(working_hours.get("start", "08:00")).strip()
        end_work   = str(working_hours.get("end",   "16:30")).strip()

    logger.info(
        f"[TIME_TRACKING] Comment Received At: {today_str} {current_time_str} WIB ({day_name}) | "
        f"Bot Working Hours Target: {start_work or 'CLOSED'} - {end_work or 'CLOSED'} WIB"
    )

    # 1. Cek Hari Libur Nasional
    current_dir  = os.path.dirname(os.path.abspath(__file__))
    base_dir     = os.path.dirname(os.path.dirname(current_dir))
    holiday_path = os.path.normpath(os.path.join(base_dir, "configs", "holidays.json"))

    if os.path.exists(holiday_path):
        try:
            with open(holiday_path, "r", encoding="utf-8") as f:
                holidays_data = json.load(f)
                year_key      = str(now.year)
                holiday_list  = holidays_data.get(year_key) or holidays_data.get(now.year, [])

                if today_str in holiday_list:
                    logger.info(
                        f"[AGENCY_TURN_REASON] -> SILENT ACTIVE: Today is a National Holiday "
                        f"({holiday_list[today_str] if isinstance(holiday_list, dict) else ''})"
                    )
                    return True
        except Exception as e:
            logger.warning(f"[agency_checker] Error reading holidays.json: {e}")

    # 2. Cek apakah hari ini ada jadwal
    if is_per_day:
        if not start_work or not end_work:
            logger.info(
                f"[AGENCY_TURN_REASON] -> SILENT ACTIVE: No schedule for {day_name} in config"
            )
            return True
    else:
        # Format lama: Sabtu & Minggu tetap libur
        if now.weekday() in [5, 6]:
            logger.info(
                f"[AGENCY_TURN_REASON] -> SILENT ACTIVE: Comment arrived during WEEKEND ({day_name})"
            )
            return True

    # 3. Cek Jamgit  Operasional
    if not isinstance(start_work, str) or not isinstance(end_work, str):
        logger.warning("[agency_checker] jadwal agency tidak valid untuk %s", day_name)
        return True
    if not (start_work <= current_time_str <= end_work):
        logger.info(
            f"[AGENCY_TURN_REASON] -> SILENT ACTIVE: Comment arrived OUTSIDE working hours "
            f"({current_time_str} WIB)"
        )
        return True

    logger.info(f"[AGENCY_TURN_REASON] -> BOT ACTIVE: Inside normal working hours on a weekday.")
    return False
