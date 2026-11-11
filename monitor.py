import hashlib
import html
import json
import logging
import os
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Configuration & Logging Setup
# ---------------------------------------------------------------------------
# Tip: Remove Hall from tag_excludes if you also want Hall notices!
API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&tag_excludes=Job,Tender&search=&limit=25"
WEB_BASE_URL = "https://just.edu.bd/notices"
API_BASE_URL = "https://api.v2.just.edu.bd"
STATE_FILE = "seen_notices.json"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").strip()
RECIPIENT_EMAIL = os.getenv("RECIPIENT_EMAIL", SMTP_EMAIL).strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Resilient HTTP Session
# ---------------------------------------------------------------------------
def create_http_session() -> requests.Session:
    session = requests.Session()
    retry_strategy = Retry(
        total=4,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://just.edu.bd",
            "Referer": "https://just.edu.bd/",
        }
    )
    return session


# ---------------------------------------------------------------------------
# Telegram /start Welcome Reply Handler
# ---------------------------------------------------------------------------
def handle_telegram_commands(session: requests.Session, state: dict) -> bool:
    """Checks for new /start commands sent to the bot and sends a welcome message."""
    if not TELEGRAM_BOT_TOKEN:
        return False

    meta = state.get("_meta", {})
    last_update_id = meta.get("last_update_id", 0)
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 5}
    if last_update_id:
        params["offset"] = last_update_id + 1

    changed = False
    try:
        resp = session.get(api_url, params=params, timeout=15)
        data = resp.json()
        if not data.get("ok"):
            return False

        for update in data.get("result", []):
            update_id = update.get("update_id", 0)
            if update_id > last_update_id:
                last_update_id = update_id
                changed = True

            message = update.get("message", {})
            text = message.get("text", "").strip()
            chat_id = message.get("chat", {}).get("id")

            if text.lower().startswith("/start") and chat_id:
                welcome_msg = (
                    "👋 <b>Welcome to the JUST Notice Monitor!</b> 🎓🔔\n\n"
                    "You are now connected! I automatically check the official "
                    "Jashore University of Science and Technology notice board "
                    "(<code>just.edu.bd/notices</code>) 24/7.\n\n"
                    "Whenever a new notice is published, you will receive an instant "
                    "notification here with the title, date, and direct PDF download link."
                )
                send_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
                session.post(
                    send_url,
                    json={"chat_id": chat_id, "text": welcome_msg, "parse_mode": "HTML"},
                    timeout=15,
                )
                logger.info(f"Sent /start welcome reply to chat_id {chat_id}.")

        if changed:
            state["_meta"] = {"last_update_id": last_update_id}
    except Exception as exc:
        logger.warning(f"Could not check Telegram commands: {exc}")

    return changed


# ---------------------------------------------------------------------------
# Direct JSON API Fetcher & Parser
# ---------------------------------------------------------------------------
def format_date(raw_date: str) -> str:
    """Formats ISO or raw date strings into clean DD MMM YYYY format."""
    if not raw_date:
        return "Date not specified"
    raw_str = str(raw_date).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw_str[:26].rstrip("Z") + ("Z" if "Z" in fmt else ""), fmt)
            return dt.strftime("%d %b %Y")
        except ValueError:
            continue
    return raw_str


def extract_notice_list(payload) -> list[dict]:
    """Finds the list of notice objects inside the API JSON response."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        # Check common pagination wrapper keys
        for key in ("data", "notices", "docs", "items", "results", "rows", "content"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
            if isinstance(val, dict):
                for subkey in ("data", "notices", "docs", "items", "results", "rows"):
                    if isinstance(val.get(subkey), list):
                        return val[subkey]
    return []


def normalize_notice(raw: dict) -> dict:
    """Maps a raw JSON notice object from api.v2.just.edu.bd into standard fields."""
    # 1. Title
    title = (
        raw.get("title")
        or raw.get("name")
        or raw.get("heading")
        or raw.get("subject")
        or "Untitled JUST Notice"
    )
    title = " ".join(str(title).split())

    # 2. Date
    raw_date = (
        raw.get("publish_date")
        or raw.get("published_at")
        or raw.get("publishedAt")
        or raw.get("date")
        or raw.get("notice_date")
        or raw.get("created_at")
        or raw.get("createdAt")
        or ""
    )
    pub_date = format_date(raw_date)

    # 3. Tags / Category
    raw_tags = raw.get("tags") or raw.get("tag") or raw.get("category") or raw.get("type") or "General"
    if isinstance(raw_tags, list):
        tags = ", ".join(
            str(t.get("name") or t.get("title") or t) if isinstance(t, dict) else str(t)
            for t in raw_tags
        )
    elif isinstance(raw_tags, dict):
        tags = str(raw_tags.get("name") or raw_tags.get("title") or "General")
    else:
        tags = str(raw_tags)

    # 4. Attachment / Download Link
    raw_file = (
        raw.get("attachment")
        or raw.get("file")
        or raw.get("file_url")
        or raw.get("fileUrl")
        or raw.get("pdf")
        or raw.get("document")
        or raw.get("path")
        or raw.get("url")
        or ""
    )
    if isinstance(raw_file, list) and raw_file:
        raw_file = raw_file[0]
    if isinstance(raw_file, dict):
        raw_file = raw_file.get("url") or raw_file.get("path") or raw_file.get("src") or ""

    raw_file_str = str(raw_file).strip()
    if raw_file_str.startswith("http"):
        download_url = raw_file_str
    elif raw_file_str:
        download_url = urljoin(API_BASE_URL + "/", raw_file_str.lstrip("/"))
    else:
        download_url = WEB_BASE_URL

    # 5. Detail URL on just.edu.bd
    slug_or_id = raw.get("slug") or raw.get("_id") or raw.get("id") or raw.get("uid") or ""
    if slug_or_id:
        detail_url = f"https://just.edu.bd/notices/{slug_or_id}"
    else:
        detail_url = WEB_BASE_URL

    # 6. Unique Deterministic ID
    raw_id = str(raw.get("_id") or raw.get("id") or raw.get("uid") or raw.get("slug") or "").strip()
    if not raw_id:
        key_str = f"{pub_date}|{title}|{download_url}"
        raw_id = hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:16]

    return {
        "id": raw_id,
        "title": title,
        "date": pub_date,
        "tags": tags or "General",
        "detail_url": detail_url,
        "download_url": download_url,
    }


def fetch_notices(session: requests.Session) -> list[dict]:
    logger.info(f"Fetching notices from JSON API: {API_URL}")
    resp = session.get(API_URL, timeout=25)
    resp.raise_for_status()
    payload = resp.json()

    raw_items = extract_notice_list(payload)
    if not raw_items:
        logger.warning(f"API responded, but no notice list found. Top-level keys: {list(payload.keys()) if isinstance(payload, dict) else type(payload)}")
        return []

    logger.info(f"API returned {len(raw_items)} raw notice items. Sample keys: {list(raw_items[0].keys())}")

    notices = []
    seen_ids = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        norm = normalize_notice(item)
        if norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            notices.append(norm)

    logger.info(f"Successfully normalized {len(notices)} notices.")
    return notices


# ---------------------------------------------------------------------------
# Notification Channels (Telegram + Optional Gmail SMTP)
# ---------------------------------------------------------------------------
def send_telegram_alert(session: requests.Session, notice: dict) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram credentials not configured. Skipping Telegram.")
        return False

    safe_title = html.escape(notice["title"])
    safe_date = html.escape(notice["date"])
    safe_tags = html.escape(notice["tags"])
    detail_url = html.escape(notice["detail_url"])
    download_url = html.escape(notice["download_url"])

    message_html = (
        f"🔔 <b>New JUST Notice Published</b>\n\n"
        f"📌 <b>Title:</b> {safe_title}\n"
        f"📅 <b>Date:</b> {safe_date}\n"
        f"🏷️ <b>Tags:</b> <code>{safe_tags}</code>\n\n"
        f"🔗 <a href=\"{detail_url}\">View Notice on Website</a>\n"
        f"📥 <a href=\"{download_url}\">Download Official Attachment</a>"
    )

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    try:
        resp = session.post(api_url, json=payload, timeout=20)
        resp.raise_for_status()
        logger.info(f"Telegram notification sent for notice [{notice['id']}].")
        return True
    except Exception as exc:
        logger.error(f"Telegram notification failed for [{notice['id']}]: {exc}")
        return False


def send_email_alert(notice: dict) -> bool:
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD:
        return False

    msg = MIMEMultipart("alternative")
    short_title = notice["title"][:75] + ("..." if len(notice["title"]) > 75 else "")
    msg["Subject"] = f"[JUST Notice] {short_title}"
    msg["From"] = f"JUST Notice Monitor <{SMTP_EMAIL}>"
    msg["To"] = RECIPIENT_EMAIL

    plain_text = (
        f"New JUST Notice Published\n\n"
        f"Title: {notice['title']}\n"
        f"Date: {notice['date']}\n"
        f"Tags: {notice['tags']}\n\n"
        f"Notice Link: {notice['detail_url']}\n"
        f"Download Attachment: {notice['download_url']}\n"
    )

    html_body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; color: #222; line-height: 1.6;">
        <div style="max-width: 600px; margin: 0 auto; border: 1px solid #e0e0e0; border-radius: 8px; padding: 20px;">
          <h2 style="color: #0b5ed7; margin-top: 0;">🔔 New JUST Notice Published</h2>
          <p style="font-size: 16px; font-weight: bold; margin-bottom: 12px;">{html.escape(notice['title'])}</p>
          <p style="margin: 4px 0;"><strong>📅 Publication Date:</strong> {html.escape(notice['date'])}</p>
          <p style="margin: 4px 0;"><strong>🏷️ Category Tags:</strong> {html.escape(notice['tags'])}</p>
          <div style="margin-top: 20px;">
            <a href="{html.escape(notice['detail_url'])}"
               style="background-color: #0b5ed7; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 5px; margin-right: 10px; display: inline-block;">
               🔗 View on Website
            </a>
            <a href="{html.escape(notice['download_url'])}"
               style="background-color: #198754; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 5px; display: inline-block;">
               📥 Download PDF / Attachment
            </a>
          </div>
        </div>
      </body>
    </html>
    """

    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=25) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
            server.sendmail(SMTP_EMAIL, [RECIPIENT_EMAIL], msg.as_string())
        logger.info(f"Email notification sent for notice [{notice['id']}].")
        return True
    except Exception as exc:
        logger.error(f"Email notification failed for [{notice['id']}]: {exc}")
        return False


# ---------------------------------------------------------------------------
# State Persistence & Main Orchestration
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning(f"Could not read {STATE_FILE}, starting fresh: {exc}")
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)


def main() -> None:
    session = create_http_session()
    state = load_state()

    cmd_updated = handle_telegram_commands(session, state)

    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0
    email_enabled = bool(SMTP_EMAIL and SMTP_APP_PASSWORD)

    try:
        notices = fetch_notices(session)
    except Exception as exc:
        logger.error(f"API unreachable or parsing failed: {exc}")
        if cmd_updated:
            save_state(state)
        sys.exit(0)

    if not notices:
        logger.warning("No notices were returned by the API. Exiting safely.")
        if cmd_updated:
            save_state(state)
        sys.exit(0)

    # First-Run Initialization: Seed existing notices and send the top 1 notice as a live test
    if is_first_run:
        logger.info("First run detected! Seeding existing notices into state...")
        now_iso = datetime.now(timezone.utc).isoformat()
        for idx, item in enumerate(notices):
            if idx == 0:
                logger.info(f"Sending test notification for latest notice: {item['title']}")
                tg_ok = send_telegram_alert(session, item)
                em_ok = send_email_alert(item) if email_enabled else True
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "telegram_sent": tg_ok,
                    "email_sent": em_ok,
                    "first_seen": now_iso,
                }
            else:
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "telegram_sent": True,
                    "email_sent": True,
                    "first_seen": now_iso,
                }
        save_state(state)
        logger.info("Initial seed complete. Future runs will alert only on brand-new notices.")
        return

    # Normal Run: Process from bottom to top (chronological order)
    state_changed = cmd_updated
    for item in reversed(notices):
        nid = item["id"]
        record = state.get(nid, {})

        tg_already_sent = record.get("telegram_sent", False)
        em_already_sent = record.get("email_sent", False) if email_enabled else True

        if tg_already_sent and em_already_sent:
            continue

        logger.info(f"Processing new notice: {item['title']} ({item['date']})")

        tg_ok = tg_already_sent or send_telegram_alert(session, item)
        if not tg_already_sent:
            time.sleep(1.5)

        em_ok = em_already_sent or (send_email_alert(item) if email_enabled else True)

        state[nid] = {
            "title": item["title"],
            "date": item["date"],
            "telegram_sent": tg_ok,
            "email_sent": em_ok,
            "first_seen": record.get("first_seen", datetime.now(timezone.utc).isoformat()),
        }
        state_changed = True

    if state_changed:
        save_state(state)
        logger.info("Updated seen_notices.json with newly processed notices.")
    else:
        logger.info("No new notices found during this check.")


if __name__ == "__main__":
    main()