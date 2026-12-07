"""
Califnco notifications.

1. RULES: automatic notifications when data changes (new order, status change,
   service update, dealer approval). Add an entry to add a new notification.
2. QUEUE: any document added to the 'notifications' collection is sent to the
   user in its 'userId' field, then marked delivered.
3. INBOX: every message is saved to users/{uid}/notifications first, so the
   in-app bell shows it even if the push or email fails.

Each message then goes to the phone (FCM push) and the email (EmailJS) when available.

Started by app.py with start_listeners(), or run directly with: py notification.py
"""

import json
import logging
import os
import time
from pathlib import Path

import firebase_admin
import requests
from dotenv import load_dotenv
from firebase_admin import credentials, firestore, messaging

BASE = Path(__file__).resolve().parent
# override=True: values in the .env file win over any old value already set in Windows.
load_dotenv(BASE / ".env", override=True)

SERVICE_ACCOUNT = BASE / "serviceAccount.json"


def env(name):
    """Reads a setting from .env and removes spaces and quotes around it."""
    return os.getenv(name, "").strip().strip('"').strip("'")


EMAILJS_SERVICE_ID = env("EMAILJS_SERVICE_ID")
EMAILJS_TEMPLATE_ID = env("EMAILJS_TEMPLATE_ID")
EMAILJS_PUBLIC_KEY = env("EMAILJS_PUBLIC_KEY")
EMAILJS_PRIVATE_KEY = env("EMAILJS_PRIVATE_KEY")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("notify")

_missing = [
    name
    for name, value in [
        ("EMAILJS_SERVICE_ID", EMAILJS_SERVICE_ID),
        ("EMAILJS_TEMPLATE_ID", EMAILJS_TEMPLATE_ID),
        ("EMAILJS_PUBLIC_KEY", EMAILJS_PUBLIC_KEY),
        ("EMAILJS_PRIVATE_KEY", EMAILJS_PRIVATE_KEY),
    ]
    if not value
]
if _missing:
    log.warning("Missing in .env: %s", ", ".join(_missing))
if EMAILJS_TEMPLATE_ID and not EMAILJS_TEMPLATE_ID.startswith("template_"):
    log.warning("EMAILJS_TEMPLATE_ID should start with 'template_'. Check your .env.")


def load_service_account():
    """Returns the Firebase key as a dictionary, from .env first, then from the file."""
    raw = env("FIREBASE_SERVICE_ACCOUNT_JSON")
    if raw:
        return json.loads(raw)
    if SERVICE_ACCOUNT.exists():
        return json.loads(SERVICE_ACCOUNT.read_text(encoding="utf-8"))
    raise RuntimeError(
        "Firebase key not found. Set FIREBASE_SERVICE_ACCOUNT_JSON in .env "
        "or put serviceAccount.json in the automation folder."
    )


# Initialize Firebase only once per process, so daily_post and notification can share it.
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(load_service_account()))
db = firestore.client()


# ---------------------------------------------------------------------------
# 1. RULES: change this list to change who gets what.
#
#  enabled     True to send, False to switch the rule off without deleting it
#  collection  Firestore collection to watch
#  on          "create" (new document) or "update" (a field changed)
#  field       the field to watch when on = "update"
#  only_if     optional filter, for example {"role": "dealer"}
#  user_field  field holding the user's id, or "doc_id" if the document is the user
#  title       notification title
#  body        either one text, or a dictionary with one message per value of
#              'field'. Use "default" as the fallback.
#              {short_id}, {status}, {total}, {title} and other fields are filled
#              from the document. A missing field shows "-".
# ---------------------------------------------------------------------------
RULES = [
    {
        "name": "order_placed",
        "enabled": True,
        "collection": "orders",
        "on": "create",
        "user_field": "userId",
        "title": "Order placed",
        "body": "We received your order #{short_id} (Rs {total}).",
    },
    {
        "name": "order_status",
        "enabled": True,
        "collection": "orders",
        "on": "update",
        "field": "status",
        "user_field": "userId",
        "title": "Order update",
        "body": {
            "placed": "Your order #{short_id} has been placed.",
            "packed": "Your order #{short_id} is packed and ready.",
            "shipped": "Your order #{short_id} is on the way.",
            "delivered": "Your order #{short_id} has been delivered. Enjoy!",
            "default": "Your order #{short_id} is now {status}.",
        },
    },
    {
        "name": "service_received",
        "enabled": True,
        "collection": "serviceTickets",
        "on": "create",
        "user_field": "userId",
        "title": "Service request received",
        "body": "We received your {title} request. Our team will contact you soon.",
    },
    {
        "name": "service_status",
        "enabled": True,
        "collection": "serviceTickets",
        "on": "update",
        "field": "status",
        "user_field": "userId",
        "title": "Service update",
        "body": {
            "new": "Your {title} request is registered.",
            "in_progress": "Our technician is working on your {title} request.",
            "done": "Your {title} service is complete. Thank you!",
            "default": "Your service request is now {status}.",
        },
    },
    {
        "name": "dealer_approval",
        "enabled": True,
        "collection": "users",
        "on": "update",
        "field": "status",
        "only_if": {"role": "dealer"},
        "user_field": "doc_id",
        "title": "Dealer account",
        "body": {
            "approved": "Your dealer account is approved. Wholesale prices are now active.",
            "rejected": "Your dealer account application was not approved.",
            "default": "Your dealer account is {status}.",
        },
    },
]


class SafeDict(dict):
    """Lets message templates use missing fields without crashing."""

    def __missing__(self, key):
        return "-"


def short(value):
    return (value or "")[:6].upper()


def matches(rule, data):
    return all(data.get(k) == v for k, v in rule.get("only_if", {}).items())


def pick_template(rule, data):
    """Returns the message text for this rule and document."""
    template = rule["body"]
    if isinstance(template, dict):
        value = str(data.get(rule.get("field"), "default"))
        template = template.get(value, template.get("default", ""))
    return template


def save_inbox(user_id, title, body, extra):
    """Keeps a copy of every message in the user's in-app notification list."""
    db.collection("users").document(user_id).collection("notifications").add(
        {
            "title": title,
            "body": body,
            "read": False,
            "extra": extra,
            "createdAt": firestore.SERVER_TIMESTAMP,
        }
    )


def send_push(token, title, body, extra):
    messaging.send(
        messaging.Message(
            token=token,
            notification=messaging.Notification(title=title, body=body),
            data={k: str(v) for k, v in extra.items()},
            android=messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    channel_id="califnco_orders",
                    notification_count=1,
                ),
            ),
        )
    )


def send_email(to_email, to_name, subject, message):
    """Sends one email through EmailJS. Returns True only if EmailJS accepted it."""
    if not (
        EMAILJS_SERVICE_ID
        and EMAILJS_TEMPLATE_ID
        and EMAILJS_PUBLIC_KEY
        and EMAILJS_PRIVATE_KEY
    ):
        log.warning("EmailJS is not configured (see 'Missing in .env' above). Skipping email.")
        return False

    r = requests.post(
        "https://api.emailjs.com/api/v1.0/email/send",
        json={
            "service_id": EMAILJS_SERVICE_ID,
            "template_id": EMAILJS_TEMPLATE_ID,
            "user_id": EMAILJS_PUBLIC_KEY,
            # The private key is required when the call comes from a script, not a browser.
            "accessToken": EMAILJS_PRIVATE_KEY,
            "template_params": {
                "to_email": to_email,
                "to_name": to_name or "Customer",
                "subject": subject,
                "message": message,
            },
        },
        timeout=30,
    )
    if not r.ok:
        # EmailJS explains the real reason in the response text.
        log.error("EmailJS said (%s): %s", r.status_code, r.text)
        return False
    return True


def deliver(user_id, title, body, extra=None):
    """Saves to the inbox first, then sends push and email where available."""
    extra = extra or {}
    profile = db.collection("users").document(user_id).get().to_dict() or {}

    try:
        save_inbox(user_id, title, body, extra)
        log.info("Inbox -> %s: %s", user_id, title)
    except Exception as e:
        log.error("Inbox save failed for %s: %s", user_id, e)

    token = profile.get("fcmToken")
    if token:
        try:
            send_push(token, title, body, extra)
            log.info("Push -> %s: %s", user_id, title)
        except Exception as e:
            log.error("Push failed for %s: %s", user_id, e)
    else:
        log.warning("No fcmToken for %s. Log in on the phone once.", user_id)

    if profile.get("email"):
        try:
            if send_email(profile["email"], profile.get("name"), title, body):
                log.info("Email -> %s: %s", profile["email"], title)
        except Exception as e:
            log.error("Email failed for %s: %s", user_id, e)


class RuleWatcher:
    """Watches one collection and sends notifications for one rule."""

    def __init__(self, rule):
        self.rule = rule
        self.previous = {}
        self.ready = False

    def on_snapshot(self, docs, changes, read_time):
        rule = self.rule
        field = rule.get("field")

        # First load: remember current values, send nothing.
        if not self.ready:
            for d in docs:
                self.previous[d.id] = (d.to_dict() or {}).get(field)
            self.ready = True
            log.info("[%s] watching %d documents", rule["name"], len(docs))
            return

        for change in changes:
            doc_id = change.document.id
            data = change.document.to_dict() or {}
            new_value = data.get(field)
            old_value = self.previous.get(doc_id)

            if rule.get("enabled", True) and matches(rule, data):
                try:
                    if rule["on"] == "create" and change.type.name == "ADDED":
                        self.notify(doc_id, data)
                    elif (
                        rule["on"] == "update"
                        and change.type.name == "MODIFIED"
                        and old_value is not None
                        and old_value != new_value
                    ):
                        self.notify(doc_id, data)
                except Exception as e:
                    log.error("[%s] failed for %s: %s", rule["name"], doc_id, e)

            self.previous[doc_id] = new_value

    def notify(self, doc_id, data):
        rule = self.rule
        if rule["user_field"] == "doc_id":
            user_id = doc_id
        else:
            user_id = data.get(rule["user_field"])
        if not user_id:
            log.warning("[%s] %s has no user id. Skipped.", rule["name"], doc_id)
            return

        fields = SafeDict({**data, "id": doc_id, "short_id": short(doc_id)})
        title = rule["title"]
        body = pick_template(rule, data).format_map(fields)
        log.info("[%s] %s -> %s", rule["name"], doc_id, body)
        deliver(user_id, title, body, {"rule": rule["name"], "docId": doc_id})


def on_queue(docs, changes, read_time):
    """Sends anything added to the 'notifications' collection by hand or by the app."""
    for change in changes:
        if change.type.name != "ADDED":
            continue
        ref = change.document.reference
        data = change.document.to_dict() or {}
        if data.get("delivered"):
            continue
        user_id = data.get("userId")
        if not user_id:
            ref.update({"delivered": True, "error": "missing userId"})
            log.warning("Queued notification %s has no userId.", change.document.id)
            continue
        try:
            deliver(user_id, data.get("title", "Califnco"), data.get("body", ""))
            ref.update({"delivered": True, "deliveredAt": firestore.SERVER_TIMESTAMP})
            log.info("Queued notification sent to %s", user_id)
        except Exception as e:
            log.error("Queued notification failed: %s", e)


def start_listeners():
    """Starts all Firestore listeners. Returns their handles, which must stay referenced."""
    handles = []
    for rule in RULES:
        watcher = RuleWatcher(rule)
        handles.append(db.collection(rule["collection"]).on_snapshot(watcher.on_snapshot))
    handles.append(db.collection("notifications").on_snapshot(on_queue))
    log.info("Notifications running with %d rules.", len(RULES))
    return handles


if __name__ == "__main__":
    # Standalone mode: keep the listeners alive in their own window.
    _handles = start_listeners()
    while True:
        time.sleep(60)
