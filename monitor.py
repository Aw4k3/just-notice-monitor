import html
import json
import logging
import os
import smtplib
import sys
import time
import urllib3
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Configuration & Logging Setup
# ---------------------------------------------------------------------------
# Unfiltered endpoint: Includes General, Hall, Job, and Tender notices!
API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&search=&limit=20"
WEB_BASE_URL = "https://just.edu.bd/notices"
STATE_FILE = "seen_notices.json"

# Bangladesh Standard Time (UTC+6)
BD_TZ = timezone(timedelta(hours=6))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
FORCE_TEST = os.getenv("FORCE_TEST", "false").strip().lower() == "true" or "--test" in sys.argv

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
        total=3,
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
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://just.edu.bd",
            "Referer": "https://just.edu.bd/",
        }
    )
    return session


# ---------------------------------------------------------------------------
# Exact JUST v2 JSON Parser & Chronological Sorter
# ---------------------------------------------------------------------------
def parse_show_date_to_bd(raw_date: str) -> tuple[str, float]:
    """
    Converts JUST ISO UTC date (e.g. '2026-11-10T18:00:00.000Z' or '2026-11-11T10:54:32.295Z')
    to Bangladesh Time (UTC+6 -> '11 Nov 2026') and returns (formatted_date_str, timestamp).
    """
    if not raw_date:
        return "Date not specified", 0.0
    try:
        iso_str = str(raw_date).strip().replace("Z", "+00:00")
        dt_utc = datetime.fromisoformat(iso_str)
        dt_bd = dt_utc.astimezone(BD_TZ)
        return dt_bd.strftime("%d %b %Y"), dt_bd.timestamp()
    except Exception:
        return str(raw_date).strip(), 0.0


def object_id_timestamp(oid: str) -> int:
    """Extracts the Unix second creation timestamp from the first 8 hex chars of MongoDB _id."""
    try:
        return int(str(oid)[:8], 16)
    except Exception:
        return 0


def normalize_notice(raw: dict) -> dict:
    nid = str(raw.get("_id") or "").strip()

    raw_title = raw.get("notice") or raw.get("title") or "Untitled JUST Notice"
    title = " ".join(str(raw_title).split())

    pub_date, show_ts = parse_show_date_to_bd(raw.get("show_date", ""))
    created_ts = object_id_timestamp(nid) or show_ts
    is_pinned = bool(raw.get("pin", False))

    raw_tags = raw.get("tags", [])
    if isinstance(raw_tags, list) and raw_tags:
        tags_list = [str(t).strip() for t in raw_tags if str(t).strip()]
        tags = ", ".join(tags_list)
    else:
        tags_list = ["General"]
        tags = "General"

    download_url = str(raw.get("file_src") or "").strip() or WEB_BASE_URL

    return {
        "id": nid,
        "title": title,
        "date": pub_date,
        "show_ts": show_ts,
        "created_ts": created_ts,
        "is_pinned": is_pinned,
        "tags": tags,
        "tags_lower": [t.lower() for t in tags_list],
        "detail_url": WEB_BASE_URL,
        "download_url": download_url,
    }


def fetch_notices(session: requests.Session) -> list[dict]:
    logger.info(f"Fetching all notices (General, Hall, Job, Tender) from: {API_URL}")
    try:
        resp = session.get(API_URL, timeout=25)
    except requests.exceptions.SSLError:
        logger.warning("SSL issue on JUST API; retrying with verify=False...")
        resp = session.get(API_URL, timeout=25, verify=False)

    resp.raise_for_status()
    payload = resp.json()

    raw_items = payload.get("response", []) if isinstance(payload, dict) else []
    if not raw_items:
        logger.warning("API responded, but 'response' list is empty.")
        return []

    notices = []
    seen_ids = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        norm = normalize_notice(item)
        if norm["id"] and norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            notices.append(norm)

    logger.info(f"Successfully parsed {len(notices)} notices (Total in DB: {payload.get('count', 'N/A')}).")
    return notices


def get_truly_latest_notice(notices: list[dict]) -> dict:
    """
    Returns the newest notice ignoring pinned items (`pin: true`), sorted by
    publication date (`show_date`) and exact upload timestamp (`_id`).
    """
    if not notices:
        return {}
    non_pinned = [n for n in notices if not n.get("is_pinned", False)]
    pool = non_pinned if non_pinned else notices
    return max(pool, key=lambda n: (n.get("show_ts", 0.0), n.get("created_ts", 0)))


# ---------------------------------------------------------------------------
# Telegram Notification & /start Command Functions
# ---------------------------------------------------------------------------
def get_category_header(notice: dict, custom_header: str | None = None) -> str:
    if custom_header:
        return custom_header
    tags_lower = notice.get("tags_lower", [])
    if "hall" in tags_lower:
        return "🏢 <b>New JUST Hall Notice Published</b>"
    if "job" in tags_lower:
        return "💼 <b>New JUST Job Notice Published</b>"
    if "tender" in tags_lower:
        return "📑 <b>New JUST Tender Notice Published</b>"
    return "🔔 <b>New JUST Notice Published</b>"


def build_telegram_notice_html(notice: dict, header: str | None = None) -> str:
    top_header = get_category_header(notice, header)
    safe_title = html.escape(notice["title"])
    safe_date = html.escape(notice["date"])
    safe_tags = html.escape(notice["tags"])
    detail_url = html.escape(notice["detail_url"])
    download_url = html.escape(notice["download_url"])

    return (
        f"{top_header}\n\n"
        f"📌 <b>Title:</b> {safe_title}\n"
        f"📅 <b>Date:</b> {safe_date}\n"
        f"🏷️ <b>Tags:</b> <code>{safe_tags}</code>\n\n"
        f"📥 <a href=\"{download_url}\">Download Official Attachment (Google Drive)</a>\n"
        f"🔗 <a href=\"{detail_url}\">View Notice Board on Website</a>"
    )


def send_telegram_message(session: requests.Session, chat_id: str | int, html_text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        logger.error("Cannot send Telegram message: TELEGRAM_BOT_TOKEN or chat_id is missing.")
        return False

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        resp = session.post(api_url, json=payload, timeout=20)
        if resp.status_code != 200:
            logger.error(f"Telegram API error ({resp.status_code}): {resp.text}")
            return False
        logger.info(f"Delivered Telegram message to chat_id={chat_id}.")
        return True
    except Exception as exc:
        logger.error(f"Telegram HTTP request failed: {exc}")
        return False


def send_telegram_alert(
    session: requests.Session,
    notice: dict,
    chat_id: str | int | None = None,
    header: str | None = None,
) -> bool:
    target_chat = chat_id or TELEGRAM_CHAT_ID
    msg_html = build_telegram_notice_html(notice, header=header)
    return send_telegram_message(session, target_chat, msg_html)


def handle_telegram_commands(
    session: requests.Session, state: dict, latest_notice: dict | None
) -> bool:
    """
    Replies to /start with a welcome message + "The Last Notice" card
    (ignoring pinned notices and including the direct Google Drive link).
    """
    if not TELEGRAM_BOT_TOKEN:
        return False

    meta = state.get("_meta", {})
    last_update_id = meta.get("last_update_id", 0)
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 5}
    if last_update_id:
        params["offset"] = last_update_id + 1

    changed = False
    replied_chats = set()

    try:
        resp = session.get(api_url, params=params, timeout=15)
        data = resp.json()
        if not data.get("ok"):
            return False

        updates = data.get("result", [])
        for update in updates:
            update_id = update.get("update_id", 0)
            if update_id > last_update_id:
                last_update_id = update_id
                changed = True

            message = update.get("message", {})
            text = message.get("text", "").strip()
            chat_id = message.get("chat", {}).get("id")

            if text.lower().startswith("/start") and chat_id and chat_id not in replied_chats:
                replied_chats.add(chat_id)
                welcome_msg = (
                    "👋 <b>Welcome to the JUST Notice Monitor!</b> 🎓🔔\n\n"
                    "You are now connected! I automatically check the official "
                    "Jashore University of Science and Technology notice board "
                    "(General, Hall, Job &amp; Tender) 24/7.\n\n"
                    "Here is the last notice published on the website:"
                )
                send_telegram_message(session, chat_id, welcome_msg)
                if latest_notice:
                    send_telegram_alert(
                        session,
                        latest_notice,
                        chat_id=chat_id,
                        header="📢 <b>The Last Notice</b>",
                    )

        if changed:
            state["_meta"] = {"last_update_id": last_update_id}
            session.get(api_url, params={"offset": last_update_id + 1, "timeout": 1}, timeout=10)
    except Exception as exc:
        logger.error(f"Error checking Telegram commands: {exc}")

    return changed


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
        f"Download Official Attachment: {notice['download_url']}\n"
        f"Notice Board: {notice['detail_url']}\n"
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
            <a href="{html.escape(notice['download_url'])}"
               style="background-color: #198754; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 5px; margin-right: 10px; display: inline-block;">
               📥 Download Official Attachment (Drive)
            </a>
            <a href="{html.escape(notice['detail_url'])}"
               style="background-color: #0b5ed7; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 5px; display: inline-block;">
               🔗 View Notice Board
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
    except Exception:
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)


def main() -> None:
    logger.info("=== Starting JUST Notice Monitor ===")
    session = create_http_session()
    state = load_state()

    notices = []
    latest_notice = None
    try:
        notices = fetch_notices(session)
        if notices:
            latest_notice = get_truly_latest_notice(notices)
            logger.info(
                f"Latest non-pinned notice: '{latest_notice['title']}' "
                f"({latest_notice['date']}) -> {latest_notice['download_url']}"
            )
    except Exception as exc:
        logger.error(f"Failed to fetch notices from JUST API: {exc}")

    # 1. Reply to any new /start commands with the welcome text + The Last Notice
    cmd_updated = handle_telegram_commands(session, state, latest_notice)
    if cmd_updated:
        save_state(state)

    if not notices:
        logger.warning("No notices available to process. Exiting.")
        return

    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0
    email_enabled = bool(SMTP_EMAIL and SMTP_APP_PASSWORD)

    # 2. First-Run Initialization: Seed all 20 notices and send only the single newest non-pinned notice
    if is_first_run:
        logger.info("First run detected! Seeding all 20 notices into seen_notices.json...")
        now_iso = datetime.now(timezone.utc).isoformat()
        latest_id = latest_notice["id"]

        for item in notices:
            if item["id"] == latest_id:
                tg_ok = send_telegram_alert(
                    session, item, header="📢 <b>The Last Notice (Initial Sync)</b>"
                )
                em_ok = send_email_alert(item) if email_enabled else True
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "tags": item["tags"],
                    "download_url": item["download_url"],
                    "telegram_sent": tg_ok,
                    "email_sent": em_ok,
                    "first_seen": now_iso,
                }
            else:
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "tags": item["tags"],
                    "download_url": item["download_url"],
                    "telegram_sent": True,
                    "email_sent": True,
                    "first_seen": now_iso,
                }
        save_state(state)
        logger.info("Initial seed complete! All 20 notices saved.")
        return

    # 3. If Force Test was checked on a manual run, send the latest notice card
    if FORCE_TEST:
        logger.info("FORCE_TEST is enabled! Sending test notice card to Telegram...")
        send_telegram_alert(
            session,
            latest_notice,
            header="🧪 <b>Test Alert: The Last Notice</b>",
        )
        return

    # 4. Normal Scheduled Run: Send any unseen notices in chronological order
    state_changed = False
    chronological_notices = sorted(
        notices, key=lambda n: (n.get("show_ts", 0.0), n.get("created_ts", 0))
    )

    for item in chronological_notices:
        nid = item["id"]
        record = state.get(nid, {})
        tg_already_sent = record.get("telegram_sent", False)
        em_already_sent = record.get("email_sent", False) if email_enabled else True

        if tg_already_sent and em_already_sent:
            continue

        logger.info(f"New unseen notice detected: {item['title']} ({item['date']})")
        tg_ok = tg_already_sent or send_telegram_alert(session, item)
        if not tg_already_sent:
            time.sleep(1.5)

        em_ok = em_already_sent or (send_email_alert(item) if email_enabled else True)

        state[nid] = {
            "title": item["title"],
            "date": item["date"],
            "tags": item["tags"],
            "download_url": item["download_url"],
            "telegram_sent": tg_ok,
            "email_sent": em_ok,
            "first_seen": record.get("first_seen", datetime.now(timezone.utc).isoformat()),
        }
        state_changed = True

    if state_changed:
        save_state(state)
        logger.info("Updated seen_notices.json.")
    else:
        logger.info("No new notices found during this check.")


if __name__ == "__main__":
    main()