"""
Califnco automation service.

One process that:
- starts the order and service notification listeners (notification.py)
- runs the product post on a schedule set in automation/.env (daily_post.py)
- tracks the last daily post run
- exposes /health, /status and /run-now for checking and testing

Schedule settings (automation/.env):
    SCHEDULE_MODE=daily | interval | cron
    SCHEDULE_TZ=Africa/Nairobi           (time zone for all schedule times)

    SCHEDULE_TIME=09:00                  (daily)
    SCHEDULE_EVERY_MINUTES=1             (interval, pick one of the three)
    SCHEDULE_EVERY_HOURS=
    SCHEDULE_EVERY_DAYS=
    SCHEDULE_CRON=0 9 * * 1-5            (cron)

    RUN_TOKEN=...                        (secret; required to call /run-now)

Run from the automation folder (do not use --reload, it starts two copies):
    uvicorn app:app --port 8000
"""

import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# Load .env before the other modules read their settings from it.
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

from apscheduler.schedulers.background import BackgroundScheduler  # noqa: E402
from apscheduler.triggers.cron import CronTrigger  # noqa: E402
from apscheduler.triggers.interval import IntervalTrigger  # noqa: E402
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException  # noqa: E402

import daily_post  # noqa: E402
import notification  # noqa: E402

log = logging.getLogger("app")

POST_JOB_ID = "daily_post"
SCHEDULE_MODE = os.getenv("SCHEDULE_MODE", "daily").strip().lower()
SCHEDULE_TZ = os.getenv("SCHEDULE_TZ", "Africa/Nairobi").strip()
RUN_TOKEN = os.getenv("RUN_TOKEN", "").strip()

scheduler = BackgroundScheduler(timezone=SCHEDULE_TZ)

listeners = []

# Stops two daily posts from running at the same time (scheduler and /run-now).
post_lock = threading.Lock()

last_run = {
    "source": None,
    "started": None,
    "finished": None,
    "status": "never",  # never | running | ok | skipped | failed
    "error": None,
}


def build_post_trigger():
    """Reads the schedule from automation/.env and returns the matching trigger."""
    if SCHEDULE_MODE == "interval":
        minutes = os.getenv("SCHEDULE_EVERY_MINUTES", "").strip()
        hours = os.getenv("SCHEDULE_EVERY_HOURS", "").strip()
        days = os.getenv("SCHEDULE_EVERY_DAYS", "").strip()
        if minutes:
            return IntervalTrigger(minutes=int(minutes))
        if hours:
            return IntervalTrigger(hours=int(hours))
        if days:
            return IntervalTrigger(days=int(days))
        raise SystemExit(
            "SCHEDULE_MODE=interval needs SCHEDULE_EVERY_MINUTES, _HOURS or _DAYS"
        )

    if SCHEDULE_MODE == "cron":
        expr = os.getenv("SCHEDULE_CRON", "").strip()
        if not expr:
            raise SystemExit("SCHEDULE_MODE=cron needs SCHEDULE_CRON")

        return CronTrigger.from_crontab(expr, timezone=SCHEDULE_TZ)

    # daily (default)
    hh, mm = os.getenv("SCHEDULE_TIME", "09:00").strip().split(":")
    return CronTrigger(hour=int(hh), minute=int(mm), timezone=SCHEDULE_TZ)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def run_post_job(source):
    """Runs the product post once. Returns True if it ran, False if skipped or busy."""
    if not post_lock.acquire(blocking=False):
        log.warning("Post already running. Request from %s ignored.", source)
        return False

    last_run.update(
        source=source, started=_now(), finished=None, status="running", error=None
    )
    try:
        daily_post.run_daily_post()
        last_run["status"] = "ok"
        return True
    except SystemExit as e:
        last_run.update(status="skipped", error=str(e))
        log.error("Post skipped: %s", e)
    except Exception as e:
        last_run.update(status="failed", error=str(e))
        log.exception("Post failed (%s)", source)
    finally:
        last_run["finished"] = _now()
        post_lock.release()
    return False


def scheduled_post():
    """Called by the scheduler, on whatever schedule .env sets."""
    run_post_job("scheduler")


def next_post_time():
    job = scheduler.get_job(POST_JOB_ID)
    if job is None or job.next_run_time is None:
        return None
    return job.next_run_time.isoformat(timespec="seconds")


@asynccontextmanager
async def lifespan(app: FastAPI):
    listeners.extend(notification.start_listeners())

    scheduler.add_job(
        scheduled_post,
        build_post_trigger(),
        id=POST_JOB_ID,
        replace_existing=True,
        max_instances=1,          # never two copies of the job at once
        coalesce=True,            # missed runs (server asleep) run once, not many times
        misfire_grace_time=3600,  # still run if the service is up within 1 hour late
    )
    scheduler.start()
    log.info(
        "Automation started: %d listeners, schedule=%s, next run=%s",
        len(listeners), SCHEDULE_MODE, next_post_time(),
    )
    yield
    scheduler.shutdown(wait=False)
    log.info("Automation stopped")


app = FastAPI(title="Califnco automation", lifespan=lifespan)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "listeners": len(listeners),
        "scheduler_running": scheduler.running,
        "next_post": next_post_time(),
    }


@app.get("/status")
def status():
    """Shows the schedule, the last run and the current settings (no secrets)."""
    return {
        "schedule_mode": SCHEDULE_MODE,
        "schedule_tz": SCHEDULE_TZ,
        "listeners": len(listeners),
        "next_post": next_post_time(),
        "post_busy": post_lock.locked(),
        "dry_run": daily_post.DRY_RUN,
        "daily_post_target": daily_post.DAILY_POST_TARGET,
        "post_gap_minutes": daily_post.POST_GAP_MINUTES,
        "post_mode": daily_post.POST_MODE,
        "whatsapp_enabled": daily_post.WHATSAPP_STATUS,
        "last_run": last_run,
    }


@app.post("/run-now", status_code=202)
def run_now(
    background: BackgroundTasks,
    x_run_token: Optional[str] = Header(default=None),
):
    """Starts the product post in the background and replies right away.

    The post takes several minutes (1-minute gaps between products), so the
    request does not wait for it. Check progress with GET /status.
    Send the RUN_TOKEN value in the X-Run-Token header.
    Keep DRY_RUN=1 while testing.
    """
    if not RUN_TOKEN:
        raise HTTPException(status_code=503, detail="RUN_TOKEN is not set on the server.")
    if x_run_token != RUN_TOKEN:
        raise HTTPException(status_code=401, detail="Wrong or missing token.")
    if post_lock.locked():
        raise HTTPException(status_code=409, detail="A post is already running.")

    background.add_task(run_post_job, "manual")
    return {
        "status": "started",
        "dry_run": daily_post.DRY_RUN,
        "check_progress": "/status",
    }
