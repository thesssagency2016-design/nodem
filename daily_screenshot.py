"""

===============================================


"""

import os
import random
import time
import logging
from datetime import datetime, timezone
from pathlib import Path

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
OCR_UPSCALE_FACTOR = 2

# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("daily_screenshot")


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


def take_screenshots():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day_dir = OUTPUT_DIR / today
    day_dir.mkdir(parents=True, exist_ok=True)

    log.info(f"Starting screenshot run for {URL} -> {day_dir}")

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
            return

        for i in range(1, NUM_SHOTS + 1):
            filename = day_dir / f"shot_{i:02d}.png"
            try:
                page.screenshot(path=str(filename), full_page=True)
                log.info(f"Saved {filename}")
                if RUN_OCR:
                    extract_text(filename)
            except Exception as e:
                log.error(f"Screenshot {i} failed: {e}")

            if i < NUM_SHOTS:
                time.sleep(INTERVAL_SECONDS)

        browser.close()

    log.info(f"Finished screenshot run for {today}")


def main():
    # Manual runs (workflow_dispatch) always execute, for testing.
    triggering_event = os.environ.get("GITHUB_EVENT_NAME", "")
    triggering_cron = os.environ.get("GITHUB_EVENT_SCHEDULE", "")

    if triggering_event == "workflow_dispatch":
        log.info("Manual run triggered - running immediately (ignoring random pick).")
        take_screenshots()
        return

    label, chosen_cron = pick_todays_slot()

    if triggering_cron == chosen_cron:
        log.info(f"This trigger ({triggering_cron}) matches today's chosen slot ({label}). Running.")
        take_screenshots()
    else:
        log.info(f"This trigger ({triggering_cron}) does not match today's chosen slot ({chosen_cron}). Skipping.")


if __name__ == "__main__":
    main()
