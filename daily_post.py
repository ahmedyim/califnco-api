"""
Product post with independent channels:
1. Picks products from products.csv that are not fully posted yet
2. Checks each product: required fields filled in, price is a number, ID is unique
3. Writes the caption (Groq) and the image (Pollinations), saves them to output/
4. Uploads the image to ImgBB for a public URL
5. Runs the enabled channels AT THE SAME TIME, each one on its own:
     db -> Firestore 'dailyPosts'      (FIREBASE_SYNC=1)
     wa -> WhatsApp Status via WAHA    (WHATSAPP_STATUS=1)
     ig -> Instagram via Graph API     (DRY_RUN=0)
6. A failed channel never blocks the others. Its error is saved in products.csv,
   and only that channel is retried on the next run.
7. A product is marked 'posted' only when every enabled channel is 'ok'.
8. Up to DAILY_POST_TARGET products per day, POST_GAP_MINUTES apart.
   A lock file stops two runs from working at the same time.
"""

import base64
import concurrent.futures as cf
import csv
import datetime
import logging
import os
import random
import sys
import time
import urllib.parse
from pathlib import Path

import firebase_admin
import requests
from dotenv import load_dotenv
from firebase_admin import credentials
from firebase_admin import firestore as fb_firestore

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
IMGBB_KEY = os.getenv("IMGBB_KEY", "")
IG_USER_ID = os.getenv("IG_USER_ID", "")
IG_TOKEN = os.getenv("IG_ACCESS_TOKEN", "")
DRY_RUN = os.getenv("DRY_RUN", "1") == "1"
FIREBASE_SYNC = os.getenv("FIREBASE_SYNC", "1") == "1"

WAHA_URL = os.getenv("WAHA_URL", "http://localhost:3000").rstrip("/")
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", "")
WHATSAPP_STATUS = os.getenv("WHATSAPP_STATUS", "0") == "1"

DAILY_POST_TARGET = int(os.getenv("DAILY_POST_TARGET", "5"))  # products per day
POST_GAP_MINUTES = float(os.getenv("POST_GAP_MINUTES", "1"))   # wait between products
POST_GAP_SECONDS = POST_GAP_MINUTES * 60
POST_MODE = os.getenv("POST_MODE", "next").strip().lower()

GRAPH = "https://graph.facebook.com/v21.0"
CSV_PATH = BASE / "products.csv"
OUTPUT_DIR = BASE / "output"
LOG_PATH = BASE / "post_log.txt"
SERVICE_ACCOUNT = BASE / "serviceAccount.json"
LOCK_PATH = BASE / "post.lock"
STALE_LOCK_SECONDS = 2 * 60 * 60  # a lock older than this is left over from a crash

CHANNEL_NAMES = {"db": "Firestore", "wa": "WhatsApp", "ig": "Instagram"}
STATUS_COLUMNS = ["posted", "db_status", "wa_status", "ig_status"]
REQUIRED_FIELDS = ["id", "name", "category", "capacity", "price"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("daily_post")

<<<<<<< HEAD
=======

# ---------------------------------------------------------------- helpers

def describe(e):
    """Short, readable error text, including the API's own message when there is one."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    return f"{type(e).__name__}: {e}"

>>>>>>> final-project

def get_db():
    """Returns the shared Firestore client. Firebase starts only once per process."""
    if not firebase_admin._apps:
        if not SERVICE_ACCOUNT.exists():
            raise SystemExit("Missing automation/serviceAccount.json")
        firebase_admin.initialize_app(credentials.Certificate(str(SERVICE_ACCOUNT)))
    return fb_firestore.client()
<<<<<<< HEAD
=======

>>>>>>> final-project

def enabled_channels():
    chans = []
    if FIREBASE_SYNC:
        chans.append("db")
    if WHATSAPP_STATUS:
        chans.append("wa")
    if not DRY_RUN:
        chans.append("ig")
    return chans


def is_complete(product):
    chans = enabled_channels()
    return bool(chans) and all(product.get(f"{c}_status") == "ok" for c in chans)


def ensure_columns(fieldnames):
    fields = list(fieldnames or [])
    for col in STATUS_COLUMNS:
        if col not in fields:
            fields.append(col)
    return fields


def acquire_lock():
    """Only one post run may work at a time. Returns False if another run holds the lock."""
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        age = time.time() - LOCK_PATH.stat().st_mtime
        if age > STALE_LOCK_SECONDS:
            log.warning("Removing stale lock (%.0f min old).", age / 60)
            LOCK_PATH.unlink(missing_ok=True)
            return acquire_lock()
        return False


def release_lock():
    LOCK_PATH.unlink(missing_ok=True)


# ---------------------------------------------------------------- products

def load_products():
    with CSV_PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f, restval="")
        return list(reader), ensure_columns(reader.fieldnames)


def save_products(rows, fieldnames):
    with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def problem(product, rows):
    """Returns why a product must not be posted, or None if it is fine."""
    missing = [f for f in REQUIRED_FIELDS if not (product.get(f) or "").strip()]
    if missing:
        return f"missing {', '.join(missing)}"
    try:
        int(float(product["price"]))
    except ValueError:
        return f"price is not a number: {product['price']!r}"
    if sum(1 for r in rows if (r.get("id") or "").strip() == product["id"].strip()) > 1:
        return "duplicate product id"
    return None


def pick_products(rows, count):
    """Returns up to `count` products that are not fully posted yet and pass the checks."""
    pending = [r for r in rows if not (r.get("posted") or "").strip()]
    if POST_MODE == "random":
        random.shuffle(pending)

    chosen = []
    for r in pending:
        if len(chosen) >= count:
            break
        reason = problem(r, rows)
        if reason:
            log.warning("Skipping %s (%s): %s", r.get("id"), r.get("name"), reason)
            continue
        chosen.append(r)
    return chosen


# ---------------------------------------------------------------- content

def make_caption(p):
    prompt = (
        "Write one friendly Instagram caption for this water product.\n"
        f"Name: {p['name']}\nCategory: {p['category']}\n"
        f"Capacity: {p['capacity']}\nPrice: Rs {p['price']}\n"
        "Keep it under 120 words. End with 8 relevant hashtags on one line. "
        "Return only the caption text."
    )
    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        json={
            "model": GROQ_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.7,
        },
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def make_image(p):
    prompt = (
        f"Realistic professional product photo of a {p['name']}, "
        f"a {p['category'].lower()} product for drinking water ({p['capacity']}), "
        "white background, soft studio lighting, no text, no logos"
    )
    url = (
        "https://image.pollinations.ai/prompt/"
        + urllib.parse.quote(prompt)
        + "?width=1080&height=1080&nologo=true"
    )
    # The free image service is often busy (HTTP 503 or 429). Wait and try again.
    last_error = None
    for attempt, wait in enumerate([0, 15, 30, 60], start=1):
        if wait:
            log.info("Image service busy, retry %d in %d s", attempt - 1, wait)
            time.sleep(wait)
        try:
            r = requests.get(url, timeout=180)
            if r.status_code in (429, 503):
                last_error = requests.HTTPError(f"{r.status_code} busy", response=r)
                continue
            r.raise_for_status()
            return r.content
        except requests.Timeout as e:
            last_error = e
    raise last_error


def upload_imgbb(image_bytes):
    r = requests.post(
        "https://api.imgbb.com/1/upload",
        params={"key": IMGBB_KEY},
        data={"image": base64.b64encode(image_bytes).decode("ascii")},
        timeout=90,
    )
    r.raise_for_status()
    return r.json()["data"]["url"]


# ---------------------------------------------------------------- channels

def save_daily_post(product, caption, image_url):
    """Channel 'db': one document per product per day in Firestore 'dailyPosts'."""
    today = datetime.date.today().isoformat()
    doc_id = f"{today}_{product['id']}"
    get_db().collection("dailyPosts").document(doc_id).set(
        {
            "productId": product["id"],
            "name": product["name"],
            "category": product["category"],
            "price": int(float(product["price"])),
            "caption": caption,
            "imageUrl": image_url,
            "date": today,
            "createdAt": fb_firestore.SERVER_TIMESTAMP,
        }
    )
    return doc_id


def post_whatsapp_status(image_url, caption):
    """Channel 'wa': image and caption to WhatsApp Status through WAHA."""
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY

    r = requests.post(
        f"{WAHA_URL}/api/{WAHA_SESSION}/status/image",
        headers=headers,
        json={
            "session": WAHA_SESSION,
            "file": {"url": image_url, "mimetype": "image/png", "filename": "product.png"},
            "caption": caption,
        },
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def post_instagram(image_url, caption):
    """Channel 'ig': two-step Graph API publish (create container, then publish)."""
    c = requests.post(
        f"{GRAPH}/{IG_USER_ID}/media",
        data={"image_url": image_url, "caption": caption, "access_token": IG_TOKEN},
        timeout=60,
    )
    c.raise_for_status()
    creation_id = c.json()["id"]

    time.sleep(10)  # Instagram needs a moment to process the container

    p = requests.post(
        f"{GRAPH}/{IG_USER_ID}/media_publish",
        data={"creation_id": creation_id, "access_token": IG_TOKEN},
        timeout=60,
    )
    p.raise_for_status()
    return p.json()["id"]


def run_channels_concurrently(product, caption, image_url, pending):
    """Runs every pending channel at the same time. One failure does not stop the others."""
    table = {
        "db": lambda: save_daily_post(product, caption, image_url),
        "wa": lambda: post_whatsapp_status(image_url, caption),
        "ig": lambda: post_instagram(image_url, caption),
    }
    with cf.ThreadPoolExecutor(max_workers=len(pending)) as pool:
        futures = {pool.submit(table[c]): c for c in pending}
        for fut in cf.as_completed(futures):
            c = futures[fut]
            name = CHANNEL_NAMES[c]
            try:
                fut.result()
                product[f"{c}_status"] = "ok"
                log.info("%s: ok", name)
            except Exception as e:
                product[f"{c}_status"] = f"error: {describe(e)}"[:300]
                log.error("%s failed for %s: %s", name, product["id"], describe(e))


def mark_channels_failed(product, pending, stage, error):
    """When a shared step (content or hosting) fails, every pending channel records it."""
    for c in pending:
        product[f"{c}_status"] = f"error: {stage}: {describe(error)}"[:300]


# ---------------------------------------------------------------- orchestration

def check_config():
    missing = [
        name
        for name, value in {"GROQ_API_KEY": GROQ_API_KEY, "IMGBB_KEY": IMGBB_KEY}.items()
        if not value
    ]
    if not DRY_RUN:
        missing += [
            name
            for name, value in {"IG_USER_ID": IG_USER_ID, "IG_ACCESS_TOKEN": IG_TOKEN}.items()
            if not value
        ]
    if WHATSAPP_STATUS and not WAHA_URL:
        missing.append("WAHA_URL")
    if missing:
        raise SystemExit(f"Missing values in automation/.env: {', '.join(missing)}")


def publish_product(product, rows, fieldnames):
    """Publishes one product. Only channels that are not 'ok' yet are attempted."""
    today = datetime.date.today().isoformat()
    pid = product["id"]

    pending = [c for c in enabled_channels() if product.get(f"{c}_status") != "ok"]
    if not pending:
        log.info("%s already complete on all channels.", pid)
        product["posted"] = today
        save_products(rows, fieldnames)


        return

    # Safety check. pick_products already skips these, so this only guards direct calls.
    reason = problem(product, rows)
    if reason:
        for c in pending:
            product[f"{c}_status"] = f"error: invalid product: {reason}"[:300]
        log.error("%s not posted: %s", pid, reason)
        save_products(rows, fieldnames)
        return

    log.info("Posting %s (%s) to: %s", product["name"], pid, ", ".join(pending))

    # Shared step 1: caption and image. If this fails, no channel can run.
    try:
        caption = make_caption(product)
        image = make_image(product)
        OUTPUT_DIR.mkdir(exist_ok=True)
        (OUTPUT_DIR / f"{pid}.png").write_bytes(image)
        (OUTPUT_DIR / f"{pid}.txt").write_text(caption, encoding="utf-8")
        log.info("Caption and image ready")
    except Exception as e:
        mark_channels_failed(product, pending, "content", e)
        log.error("Content failed for %s: %s", pid, describe(e))
        save_products(rows, fieldnames)
        return

    # Shared step 2: public image URL, needed by all three channels.
    try:
        image_url = upload_imgbb(image)
        log.info("Image hosted at: %s", image_url)
    except Exception as e:
        mark_channels_failed(product, pending, "hosting", e)
        log.error("Hosting failed for %s: %s", pid, describe(e))
        save_products(rows, fieldnames)
        return

    # Channels: all pending ones run at the same time.
    run_channels_concurrently(product, caption, image_url, pending)

    if is_complete(product):
        product["posted"] = today
        log.info("%s fully posted.", pid)
    else:
        failed = [CHANNEL_NAMES[c] for c in enabled_channels()
                  if product.get(f"{c}_status") != "ok"]
        log.warning("%s partly posted. Will retry: %s", pid, ", ".join(failed))

    # Always save, so successful channels are remembered and failed ones are retried.
    save_products(rows, fieldnames)


def run_daily_post():
    """Entry point for app.py and for manual runs.

    Only one run works at a time: a run that starts while another is still
    posting is skipped, so runs never stack or pick the same product twice.
    """
    if not acquire_lock():
        log.info("Previous post run is still in progress. Skipping this run.")
        return
    try:
        _run_daily_post()
    finally:
        release_lock()


def _run_daily_post():
    check_config()
    rows, fieldnames = load_products()

    today = datetime.date.today().isoformat()
    posted_today = sum(1 for r in rows if (r.get("posted") or "") == today)
    remaining = DAILY_POST_TARGET - posted_today
    if remaining <= 0:
        log.info("Daily target reached (%d posted today). Skipping.", posted_today)
        return

    batch = pick_products(rows, remaining)
    if not batch:
        log.info("No products left to post. Check products.csv for unposted or invalid rows.")
        return

    log.info("Running %d product(s), mode=%s, gap=%s min",
             len(batch), POST_MODE, POST_GAP_MINUTES)
    for i, product in enumerate(batch):
        if i > 0:
            log.info("Waiting %s minute(s) before the next product...", POST_GAP_MINUTES)
            time.sleep(POST_GAP_SECONDS)
        # Each product has its own guard, so one bad product never stops the batch.
        try:
            publish_product(product, rows, fieldnames)

        except Exception as e:
            log.exception("Unexpected error for %s: %s", product.get("id"), e)



if __name__ == "__main__":
    try:
        run_daily_post()
    except Exception:
        log.exception("Daily post failed")
        sys.exit(1)
