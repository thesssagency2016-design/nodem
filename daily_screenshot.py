"""

"""

import os
import re
import json
import time
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import pytesseract
from PIL import Image, ImageOps
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# CONFIG - edit these
# ---------------------------------------------------------------------------

# !!! PUT YOUR REAL SITE URL HERE (the script refuses to run on the placeholder) !!!
URL = "https://gardenhighschool.in/"

NUM_SHOTS = 12
INTERVAL_SECONDS = 3
PAGE_LOAD_TIMEOUT_MS = 30_000
OUTPUT_DIR = Path("screenshots")

# A "day" is a calendar day in this timezone (matches your IST view of the repo).
DAY_TIMEZONE = ZoneInfo("Asia/Kolkata")

# Set to False if you only want the images, without OCR text extraction
RUN_OCR = True

# Screenshot pixel density. 1 = normal, 2 = double resolution (much better for
# small text like captions/labels, at the cost of larger image files).
DEVICE_SCALE_FACTOR = 2

# How much to further enlarge the image just before OCR (helps small text).
OCR_UPSCALE_FACTOR = 1

# Only used if you ever call cleanup_old_screenshots() again (it is NOT called -
# screenshots are kept forever).
RETENTION_DAYS = 3

# Supabase tables
SUPABASE_TABLE = "birthday_list"   # parsed name/class entries
SUPABASE_RAW_TABLE = "scan_text"   # full raw OCR text, one row per screenshot

# ntfy.sh server (topic comes from the NTFY_TOPIC env var)
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")

MARKER_NAME = "_COMPLETE.json"
SOURCE_PREFIX = "sc-"  # page HTML is saved as sc-<date>.txt and uploaded to scan_text too
FAILURE_FLAG = Path(".ntfy_failure_sent")  # tells the workflow we already alerted

# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("daily_screenshot")


def scan_date_today() -> str:
    """Today's date in IST, read from the clock at the moment it's called.
    The site switches to the new day's content at midnight IST, so the date
    label must be taken at capture time (not earlier in the workflow)."""
    return datetime.now(DAY_TIMEZONE).strftime("%Y-%m-%d")


def notify(message: str, title: str = "Daily Screenshot", priority: str = "default", tags: str = ""):
    """Push a notification to ntfy.sh. Never raises; does nothing if NTFY_TOPIC isn't set."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        log.warning("NTFY_TOPIC not set - skipping notification.")
        return
    try:
        requests.post(
            f"{NTFY_SERVER}/{topic}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": priority, "Tags": tags},
            timeout=10,
        )
    except Exception as e:
        log.error(f"ntfy notification failed: {e}")


def with_retries(fn, what: str, attempts: int = 3, delay: float = 3.0):
    """Call fn(); on exception retry with growing delay; raise after the last attempt."""
    last = None
    for n in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            last = e
            log.warning(f"{what} failed (attempt {n}/{attempts}): {e}")
            if n < attempts:
                time.sleep(delay * n)
    raise RuntimeError(f"{what} failed after {attempts} attempts: {last}") from last


# ----------------------------- OCR / parsing -------------------------------

def extract_text(image_path: Path) -> str:
    """Run OCR (Tesseract) on the image, save the text next to it, and return it.
    Raises on failure (the caller retries)."""
    text_path = image_path.with_suffix(".txt")
    img = Image.open(image_path)

    if OCR_UPSCALE_FACTOR != 1:
        new_size = (img.width * OCR_UPSCALE_FACTOR, img.height * OCR_UPSCALE_FACTOR)
        img = img.resize(new_size, Image.LANCZOS)

    # Grayscale + auto-contrast: makes faint/small text stand out more
    img = ImageOps.grayscale(img)
    img = ImageOps.autocontrast(img)

    # psm 11 = "sparse text": better for scattered short labels/captions
    text = pytesseract.image_to_string(img, config="--psm 11")
    text_path.write_text(text, encoding="utf-8")
    log.info(f"Saved OCR text -> {text_path}")
    return text


def parse_name_class_pairs(text: str) -> list[dict]:
    """
    Generic extractor: finds lines that look like "Class - <something>"
    and treats the nearest preceding non-empty line as the person's name.
    Tune the regex below if your real site's wording differs.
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


# ------------------------------- Supabase ----------------------------------

def _supabase_cfg() -> tuple[str, str]:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL / SUPABASE_SERVICE_KEY are not set")
    return url.rstrip("/"), key


def _auth_headers(key: str) -> dict:
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def upsert_rows(table: str, rows: list[dict], on_conflict: str):
    """Batch upsert with retries. on_conflict MUST name the unique columns, or
    PostgREST rejects same-day re-runs with a 409 instead of merging."""
    url, key = _supabase_cfg()

    def _do():
        resp = requests.post(
            f"{url}/rest/v1/{table}",
            params={"on_conflict": on_conflict},
            headers={
                **_auth_headers(key),
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            json=rows,
            timeout=60,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")

    with_retries(_do, f"Supabase upsert into {table}", attempts=4, delay=3)
    log.info(f"Upserted {len(rows)} row(s) into {table}.")


def stored_filenames(scan_date: str) -> set[str]:
    """Read back which screenshots of this date are in scan_text."""
    url, key = _supabase_cfg()

    def _do():
        resp = requests.get(
            f"{url}/rest/v1/{SUPABASE_RAW_TABLE}",
            params={"scan_date": f"eq.{scan_date}", "select": "shot_filename"},
            headers=_auth_headers(key),
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return {r["shot_filename"] for r in resp.json()}

    return with_retries(_do, "Supabase verification read", attempts=3, delay=2)


def build_entry_rows(entries: list[dict], scan_date: str) -> list[dict]:
    unique = {}
    for e in entries:
        unique[e["name"].lower()] = {
            "scan_date": scan_date,
            "name": e["name"],
            "class_section": e["class_section"],
        }
    return list(unique.values())


# -------------------------------- Cleanup ----------------------------------

def cleanup_old_screenshots():
    """(Unused - screenshots are kept forever.) Delete date-folders older than RETENTION_DAYS."""
    if not OUTPUT_DIR.exists():
        return
    cutoff = datetime.now(DAY_TIMEZONE).date() - timedelta(days=RETENTION_DAYS)
    for folder in OUTPUT_DIR.iterdir():
        if not folder.is_dir():
            continue
        try:
            folder_date = datetime.strptime(folder.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if folder_date < cutoff:
            shutil.rmtree(folder)
            log.info(f"Deleted old screenshot folder: {folder}")


# --------------------------------- Main run --------------------------------

def take_screenshots():
    if URL.rstrip("/") == "https://example.com":
        raise RuntimeError("URL in daily_screenshot.py is still the placeholder - set your real site URL.")

    scan_date = scan_date_today()
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"scan_date={scan_date}\n")
    day_dir = OUTPUT_DIR / scan_date
    day_dir.mkdir(parents=True, exist_ok=True)

    source_name = f"{SOURCE_PREFIX}{scan_date}.txt"
    source_path = day_dir / source_name

    # A re-run must never leave a stale "complete" marker or stale page source behind.
    (day_dir / MARKER_NAME).unlink(missing_ok=True)
    source_path.unlink(missing_ok=True)

    log.info(f"Starting screenshot run for {URL} -> {day_dir}")
    notify(f"Starting scan for {scan_date}.", title="Daily Screenshot - Started", tags="hourglass_flowing_sand")

    problems: list[str] = []
    shots: dict[str, str] = {}  # filename -> OCR text
    page_source: str | None = None  # full HTML of the page, captured before the screenshots

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                viewport={"width": 1920, "height": 1080},
                device_scale_factor=DEVICE_SCALE_FACTOR,
            )

            with_retries(
                lambda: page.goto(URL, timeout=PAGE_LOAD_TIMEOUT_MS, wait_until="load"),
                f"loading {URL}", attempts=3, delay=5,
            )

            # ---- Step 0: save the page's full HTML (rendered DOM, so slides that
            # are filled in by JavaScript are included) BEFORE any screenshots. ----
            try:
                try:
                    page.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:
                    pass  # some sites never go fully idle - carry on after 10s
                html = with_retries(lambda: page.content(), "reading page HTML", attempts=3, delay=2)
                if not html or not html.strip():
                    raise RuntimeError("page HTML was empty")
                source_path.write_text(html, encoding="utf-8")
                page_source = html
                log.info(f"Saved page source ({len(html):,} chars) -> {source_path}")
            except Exception as e:
                log.error(f"Page source capture failed: {e}")
                problems.append(f"page source: {e}")

            for i in range(1, NUM_SHOTS + 1):
                filename = day_dir / f"shot_{i:02d}.png"
                try:
                    with_retries(
                        lambda: page.screenshot(path=str(filename), full_page=True),
                        f"screenshot {i}", attempts=3, delay=2,
                    )
                    log.info(f"Saved {filename}")
                    text = ""
                    if RUN_OCR:
                        text = with_retries(lambda: extract_text(filename), f"OCR of shot {i}", attempts=2, delay=2)
                    shots[filename.name] = text
                except Exception as e:
                    log.error(f"Shot {i} failed: {e}")
                    problems.append(f"shot_{i:02d}: {e}")

                if i < NUM_SHOTS:
                    time.sleep(INTERVAL_SECONDS)
        finally:
            browser.close()

    # ---- Midnight guard: the site flips to the next day's content at 00:00 IST.
    # If that happened mid-run, these shots may not belong to scan_date, so throw
    # them away rather than file them under the wrong day. The next trigger
    # will scan the new day from scratch.
    if scan_date_today() != scan_date:
        for f in list(day_dir.glob("shot_*")) + list(day_dir.glob(f"{SOURCE_PREFIX}*")):
            f.unlink(missing_ok=True)
        raise RuntimeError(
            f"Run crossed midnight IST while capturing {scan_date}; discarded its shots and page source "
            f"instead of mislabeling them. The next trigger will scan the new day."
        )

    # ---- Upload to Supabase straight away (before the git commit) ----
    # One batch: the OCR text of every screenshot + the page HTML (as sc-<date>.txt).
    raw_rows: list[dict] = []
    if RUN_OCR:
        raw_rows += [
            {"scan_date": scan_date, "shot_filename": name, "raw_text": text}
            for name, text in shots.items()  # empty OCR text is stored too, so the count is always exact
        ]
    if page_source is not None:
        raw_rows.append({"scan_date": scan_date, "shot_filename": source_name, "raw_text": page_source})
    expected_rows = (NUM_SHOTS if RUN_OCR else 0) + 1  # OCR texts (if enabled) + the page source

    supabase_ok = 0
    if raw_rows:
        try:
            upsert_rows(SUPABASE_RAW_TABLE, raw_rows, "scan_date,shot_filename")

            missing = {r["shot_filename"] for r in raw_rows} - stored_filenames(scan_date)
            if missing:
                raise RuntimeError(f"verification failed, missing in Supabase: {sorted(missing)}")
            supabase_ok = len(raw_rows)
            log.info(f"Verified {supabase_ok} row(s) in Supabase for {scan_date}.")
        except Exception as e:
            log.error(f"Raw text upload failed: {e}")
            problems.append(f"raw text upload: {e}")

    # Parsed entries are secondary (the raw text is the source of truth and the
    # table can be rebuilt from it), so a failure here warns loudly but does not
    # block the day from completing.
    entry_count = 0
    if RUN_OCR and shots:
        try:
            all_entries = []
            for text in shots.values():
                all_entries.extend(parse_name_class_pairs(text))
            entry_rows = build_entry_rows(all_entries, scan_date)
            entry_count = len(entry_rows)
            if entry_rows:
                upsert_rows(SUPABASE_TABLE, entry_rows, "scan_date,name")
            else:
                log.info("No name/class entries found today - nothing to push to birthday_list.")
        except Exception as e:
            log.error(f"birthday_list upload failed: {e}")
            notify(
                f"{scan_date}: parsed entries failed to upload to {SUPABASE_TABLE} ({e}). "
                f"Raw OCR text is safe in {SUPABASE_RAW_TABLE}.",
                title="Daily Screenshot - Warning", priority="high", tags="warning",
            )

    # ---- Decide: complete or not ----
    if len(shots) != NUM_SHOTS:
        problems.append(f"only {len(shots)}/{NUM_SHOTS} screenshots captured")
    if supabase_ok != expected_rows:
        problems.append(f"only {supabase_ok}/{expected_rows} rows (OCR texts + page source) verified in Supabase")

    if problems:
        raise RuntimeError(f"{scan_date} scan incomplete: " + " | ".join(problems))

    # Written LAST - the workflow commits it with the screenshots, and later
    # triggers use its presence to know today is done.
    (day_dir / MARKER_NAME).write_text(
        json.dumps(
            {
                "scan_date": scan_date,
                "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "screenshots": len(shots),
                "page_source_file": source_name,
                "supabase_scan_text_rows_verified": supabase_ok,
                "parsed_entries": entry_count,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    log.info(f"Finished screenshot run for {scan_date} - marked complete.")


def run_with_failure_notification():
    """Run the scan; on ANY failure send one specific ntfy alert and exit non-zero
    so the Action goes red and the next fallback trigger retries the day."""
    try:
        take_screenshots()
    except Exception as e:
        log.error(f"Run failed: {e}")
        notify(
            f"{e}\n\nThe next scheduled trigger will retry today automatically.",
            title="Daily Screenshot - FAILED",
            priority="urgent",
            tags="x",
        )
        try:
            FAILURE_FLAG.write_text(str(e), encoding="utf-8")
        except Exception:
            pass
        raise


def main():
    run_with_failure_notification()


if __name__ == "__main__":
    main()
