"""

"""

import os
import re
import random
import time
import logging
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import pytesseract
from PIL import Image, ImageOps
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# CONFIG - edit these
# ---------------------------------------------------------------------------

URL = "https://gardenhighschool.in/"

# Each entry: ("label shown in logs", "cron string in UTC")
# These MUST exactly match the cron entries in .github/workflows/screenshot.yml
# IST times shown in comments -> converted to UTC (IST = UTC+5:30)
TIME_OPTIONS = [
    ("09:00 IST", "30 3 * * *"),   # 09:00 IST -> 03:30 UTC
    ("13:30 IST", "0 8 * * *"),    # 13:30 IST -> 08:00 UTC
    ("18:45 IST", "15 13 * * *"),  # 18:45 IST -> 13:15 UTC
    ("21:15 IST", "45 15 * * *"),  # 21:15 IST -> 15:45 UTC
]

NUM_SHOTS = 12
INTERVAL_SECONDS = 3
PAGE_LOAD_TIMEOUT_MS = 30_000
OUTPUT_DIR = Path("screenshots")

# Set to False if you only want the images, without OCR text extraction
RUN_OCR = True

# Screenshot pixel density. 1 = normal, 2 = double resolution (much better for
# small text like captions/labels, at the cost of larger image files).
DEVICE_SCALE_FACTOR = 2

# How much to further enlarge the image just before OCR (helps small text).
# Kept at 1 (off) since DEVICE_SCALE_FACTOR above already sharpens things up -
# stacking both makes OCR much slower for little extra accuracy. Bump this
# back to 2 only if text is still too small/blurry after testing.
OCR_UPSCALE_FACTOR = 1

# How many days of raw screenshots/text to keep in the repo before auto-deleting.
RETENTION_DAYS = 3

# Supabase table to upsert extracted entries into (see supabase_setup.sql)
SUPABASE_TABLE = "birthday_list"

# Supabase table to upsert full raw OCR text into, one row per screenshot,
# so the whole scan is searchable from a frontend later.
SUPABASE_RAW_TABLE = "scan_text"

# ntfy.sh topic to push start/success/failure notifications to.
# Set via the NTFY_TOPIC env var (see .github/workflows/screenshot.yml).
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")

# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("daily_screenshot")


def notify(message: str, title: str = "Daily Screenshot", priority: str = "default", tags: str = ""):
    """Push a notification to ntfy.sh. Silently does nothing if NTFY_TOPIC isn't set."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        log.warning("NTFY_TOPIC not set - skipping notification.")
        return
    try:
        requests.post(
            f"{NTFY_SERVER}/{topic}",
            data=message.encode("utf-8"),
            headers={
                "Title": title,
                "Priority": priority,
                "Tags": tags,
            },
            timeout=10,
        )
    except Exception as e:
        log.error(f"ntfy notification failed: {e}")


def pick_todays_slot() -> tuple[str, str]:
    """Deterministically pick today's slot using the date as the random seed."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rng = random.Random(today_str)  # seeded RNG, same result for everyone today
    chosen = rng.choice(TIME_OPTIONS)
    log.info(f"Today ({today_str}) the chosen slot is: {chosen[0]} (cron: {chosen[1]})")
    return chosen


def extract_text(image_path: Path) -> Path:
    """Run OCR (Tesseract) on the image and save the extracted text next to it."""
    text_path = image_path.with_suffix(".txt")
    try:
        img = Image.open(image_path)

        # Upscale further, since small text benefits a lot from more pixels
        if OCR_UPSCALE_FACTOR != 1:
            new_size = (img.width * OCR_UPSCALE_FACTOR, img.height * OCR_UPSCALE_FACTOR)
            img = img.resize(new_size, Image.LANCZOS)

        # Grayscale + auto-contrast: makes faint/small text stand out more
        img = ImageOps.grayscale(img)
        img = ImageOps.autocontrast(img)

        # psm 11 = "sparse text": better for scattered short labels/captions
        # (like names under thumbnails) than the default full-page mode.
        text = pytesseract.image_to_string(img, config="--psm 11")
        text_path.write_text(text, encoding="utf-8")
        log.info(f"Saved OCR text -> {text_path}")
    except Exception as e:
        log.error(f"OCR failed for {image_path}: {e}")
    return text_path


def parse_name_class_pairs(text: str) -> list[dict]:
    """
    Generic extractor: finds lines that look like "Class - <something>"
    and treats the nearest preceding non-empty line as the person's name.
    Works for any list styled like "NAME" / "Class - X-Y", such as the
    birthday carousel. Tune the regex below if your real site's wording
    differs (e.g. "Grade" instead of "Class").
    """
    lines = [l.strip() for l in text.splitlines()]
    class_pattern = re.compile(r"class\s*-\s*([A-Za-z0-9\-]+)", re.IGNORECASE)

    results = []
    for i, line in enumerate(lines):
        match = class_pattern.search(line)
        if not match:
            continue
        class_section = match.group(1).strip()

        # walk backwards to find the nearest non-empty line = the name
        name = None
        for j in range(i - 1, max(i - 4, -1), -1):
            candidate = lines[j].strip(" '\"‘’“”")
            if candidate:
                name = candidate
                break

        if name and len(name) > 1:
            results.append({"name": name, "class_section": class_section})

    return results


def push_to_supabase(entries: list[dict], scan_date: str):
    """Upsert extracted entries into Supabase, skipping duplicates for the same date+name."""
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")

    if not url or not key:
        log.warning("SUPABASE_URL or SUPABASE_SERVICE_KEY not set - skipping Supabase upload.")
        return

    # de-duplicate within today's batch itself (same name may appear on several shots)
    unique = {}
    for e in entries:
        unique[(scan_date, e["name"].lower())] = {
            "scan_date": scan_date,
            "name": e["name"],
            "class_section": e["class_section"],
        }
    rows = list(unique.values())

    if not rows:
        log.info("No name/class entries found today - nothing to push to Supabase.")
        return

    endpoint = f"{url}/rest/v1/{SUPABASE_TABLE}"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",  # upsert on the unique(scan_date, name) constraint
    }

    try:
        resp = requests.post(endpoint, headers=headers, json=rows, timeout=30)
        if resp.status_code in (200, 201):
            log.info(f"Pushed {len(rows)} entries to Supabase.")
        else:
            log.error(f"Supabase push failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        log.error(f"Supabase push error: {e}")


def push_raw_text(shot_filename: str, raw_text: str, scan_date: str):
    """Upsert the full raw OCR text for one screenshot into Supabase, for later full-text search."""
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")

    if not url or not key:
        log.warning("SUPABASE_URL or SUPABASE_SERVICE_KEY not set - skipping raw text upload.")
        return

    if not raw_text.strip():
        log.info(f"No OCR text for {shot_filename} - skipping raw text upload.")
        return

    endpoint = f"{url}/rest/v1/{SUPABASE_RAW_TABLE}"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",  # upsert on unique(scan_date, shot_filename)
    }
    row = {
        "scan_date": scan_date,
        "shot_filename": shot_filename,
        "raw_text": raw_text,
    }

    try:
        resp = requests.post(endpoint, headers=headers, json=[row], timeout=30)
        if resp.status_code in (200, 201):
            log.info(f"Pushed raw text for {shot_filename} to Supabase.")
        else:
            log.error(f"Supabase raw text push failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        log.error(f"Supabase raw text push error: {e}")


def cleanup_old_screenshots():
    """Delete date-folders under OUTPUT_DIR older than RETENTION_DAYS."""
    if not OUTPUT_DIR.exists():
        return

    cutoff = datetime.now(timezone.utc).date() - timedelta(days=RETENTION_DAYS)

    for folder in OUTPUT_DIR.iterdir():
        if not folder.is_dir():
            continue
        try:
            folder_date = datetime.strptime(folder.name, "%Y-%m-%d").date()
        except ValueError:
            continue  # not a date-named folder, skip

        if folder_date < cutoff:
            shutil.rmtree(folder)
            log.info(f"Deleted old screenshot folder: {folder}")


def take_screenshots():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day_dir = OUTPUT_DIR / today
    day_dir.mkdir(parents=True, exist_ok=True)

    log.info(f"Starting screenshot run for {URL} -> {day_dir}")
    notify(f"Starting today's scan for {today}.", title="Daily Screenshot - Started", tags="hourglass_flowing_sand")

    all_entries = []
    failures = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 1920, "height": 1080},
            device_scale_factor=DEVICE_SCALE_FACTOR,
        )

        try:
            page.goto(URL, timeout=PAGE_LOAD_TIMEOUT_MS, wait_until="load")
        except Exception as e:
            log.error(f"Failed to load {URL}: {e}")
            browser.close()
            notify(
                f"Could not load {URL} for {today}'s scan: {e}",
                title="Daily Screenshot - FAILED",
                priority="urgent",
                tags="x",
            )
            raise RuntimeError(f"Failed to load {URL}: {e}") from e

        for i in range(1, NUM_SHOTS + 1):
            filename = day_dir / f"shot_{i:02d}.png"
            try:
                page.screenshot(path=str(filename), full_page=True)
                log.info(f"Saved {filename}")
                if RUN_OCR:
                    text_path = extract_text(filename)
                    if text_path.exists():
                        shot_text = text_path.read_text(encoding="utf-8")
                        all_entries.extend(parse_name_class_pairs(shot_text))
                        push_raw_text(filename.name, shot_text, today)
            except Exception as e:
                log.error(f"Screenshot {i} failed: {e}")
                failures.append(f"shot_{i:02d}: {e}")

            if i < NUM_SHOTS:
                time.sleep(INTERVAL_SECONDS)

        browser.close()

    if RUN_OCR:
        push_to_supabase(all_entries, today)

    # Auto-deletion of old screenshot folders is disabled — screenshots
    # are kept forever. Call cleanup_old_screenshots() here again if you
    # ever want retention limits back.

    log.info(f"Finished screenshot run for {today}")

    if failures:
        notify(
            f"{today}'s scan finished with {len(failures)}/{NUM_SHOTS} screenshot(s) failed:\n"
            + "\n".join(failures),
            title="Daily Screenshot - Completed with errors",
            priority="high",
            tags="warning",
        )
    else:
        notify(
            f"{today}'s scan completed successfully. {NUM_SHOTS} screenshots taken and uploaded to Supabase.",
            title="Daily Screenshot - Success",
            priority="default",
            tags="white_check_mark",
        )


def run_with_failure_notification():
    """Run take_screenshots(), guaranteeing a failure notification (and a
    non-zero exit so the GitHub Action shows red) for anything that slips
    past the per-screenshot error handling inside take_screenshots()."""
    try:
        take_screenshots()
    except Exception as e:
        log.error(f"Unhandled error during screenshot run: {e}")
        notify(
            f"Today's scan crashed with an unexpected error: {e}",
            title="Daily Screenshot - FAILED",
            priority="urgent",
            tags="x",
        )
        raise


def main():
    # Manual runs (workflow_dispatch) always execute, for testing.
    triggering_event = os.environ.get("GITHUB_EVENT_NAME", "")
    triggering_cron = os.environ.get("GITHUB_EVENT_SCHEDULE", "")

    if triggering_event == "workflow_dispatch":
        log.info("Manual run triggered - running immediately (ignoring random pick).")
        run_with_failure_notification()
        return

    label, chosen_cron = pick_todays_slot()

    if triggering_cron == chosen_cron:
        log.info(f"This trigger ({triggering_cron}) matches today's chosen slot ({label}). Running.")
        run_with_failure_notification()
    else:
        log.info(f"This trigger ({triggering_cron}) does not match today's chosen slot ({chosen_cron}). Skipping.")


if __name__ == "__main__":
    main()
