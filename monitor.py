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
API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&search=&limit=20"
WEB_BASE_URL = "https://just.edu.bd/notices"
STATE_FILE = "seen_notices.json"

# Tags that are NOT visible on the default just.edu.bd/notices page
HIDDEN_SITE_TAGS = {"hall", "job", "tender"}

# Bangladesh Standard Time (UTC+6)
BD_TZ = timezone(timedelta(hours=6))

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
# JUST v2 JSON Parser & Chronological Sorter
# ---------------------------------------------------------------------------
def parse_show_date_to_bd(raw_date: str) -> tuple[str, float]:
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

    tags_lower = [t.lower() for t in tags_list]
    is_hidden_on_default_site = any(t in HIDDEN_SITE_TAGS for t in tags_lower)

    download_url = str(raw.get("file_src") or "").strip() or WEB_BASE_URL

    return {
        "id": nid,
        "title": title,
        "date": pub_date,
        "show_ts": show_ts,
        "created_ts": created_ts,
        "is_pinned": is_pinned,
        "tags": tags,
        "tags_lower": tags_lower,
        "hide_site_url": is_hidden_on_default_site,
        "detail_url": WEB_BASE_URL,
        "download_url": download_url,
    }


def fetch_notices(session: requests.Session) -> list[dict]:
    logger.info(f"Fetching notices from: {API_URL}")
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

    logger.info(f"Parsed {len(notices)} notices.")
    return notices


def get_truly_latest_notice(notices: list[dict]) -> dict:
    """Returns the newest notice ignoring pinned items (`pin: true`)."""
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
    download_url = html.escape(notice["download_url"])

    msg = (
        f"{top_header}\n\n"
        f"📌 <b>Title:</b> {safe_title}\n"
        f"📅 <b>Date:</b> {safe_date}\n"
        f"🏷️ <b>Tags:</b> <code>{safe_tags}</code>\n\n"
        f"📥 <a href=\"{download_url}\">Download Official Attachment (Google Drive)</a>"
    )

    # Only add "View Notice Board on Website" if it is NOT a Hall, Job, or Tender notice
    if not notice.get("hide_site_url", False):
        detail_url = html.escape(notice["detail_url"])
        msg += f"\n🔗 <a href=\"{detail_url}\">View Notice Board on Website</a>"

    return msg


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


def get_target_chats(state: dict) -> list[str]:
    """Returns all subscribed chat IDs (owner + anyone who pressed /start)."""
    chats = set()
    if TELEGRAM_CHAT_ID:
        chats.add(str(TELEGRAM_CHAT_ID))
    meta = state.get("_meta", {})
    for cid in meta.get("onboarded_chats", []):
        if cid:
            chats.add(str(cid))
    return sorted(chats)


def send_telegram_alert(
    session: requests.Session,
    notice: dict,
    state: dict | None = None,
    chat_id: str | int | None = None,
    header: str | None = None,
) -> bool:
    msg_html = build_telegram_notice_html(notice, header=header)

    if chat_id is not None:
        return send_telegram_message(session, chat_id, msg_html)

    targets = get_target_chats(state or {})
    if not targets:
        logger.warning("No target Telegram chat_ids configured.")
        return False

    any_ok = False
    for target in targets:
        if send_telegram_message(session, target, msg_html):
            any_ok = True
    return any_ok


def handle_telegram_commands(
    session: requests.Session, state: dict, latest_notice: dict | None
) -> bool:
    """
    Handles /start commands:
    - 1st time for a user: Sends full welcome + note about Tender/Job/Hall notices + The Last Notice.
    - 2nd+ time for the same user: Replies that the bot is already running and no restart is needed.
    """
    if not TELEGRAM_BOT_TOKEN:
        return False

    meta = state.get("_meta", {})
    last_update_id = meta.get("last_update_id", 0)
    onboarded_chats = set(str(c) for c in meta.get("onboarded_chats", []))

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 5}
    if last_update_id:
        params["offset"] = last_update_id + 1

    changed = False
    replied_this_run = set()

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

            if not chat_id or not text.lower().startswith("/start"):
                continue

            chat_id_str = str(chat_id)
            if chat_id_str in replied_this_run:
                continue
            replied_this_run.add(chat_id_str)

            # Check if this user has already used /start before
            if chat_id_str not in onboarded_chats:
                welcome_msg = (
                    "👋 <b>Welcome to the JUST Notice Monitor!</b> 🎓🔔\n\n"
                    "You are now connected! I automatically check the official "
                    "Jashore University of Science and Technology notice board "
                    "(<code>just.edu.bd/notices</code>) 24/7.\n\n"
                    "ℹ️ <b>Note:</b> Notices for <b>Tender, Jobs, and Hall</b> are hidden "
                    "by default on the main website notice board, so I track them directly "
                    "from the university server and deliver their official Google Drive "
                    "attachments straight to you here.\n\n"
                    "Here is the last notice published:"
                )
                if send_telegram_message(session, chat_id, welcome_msg):
                    onboarded_chats.add(chat_id_str)
                    changed = True

                if latest_notice:
                    send_telegram_alert(
                        session,
                        latest_notice,
                        chat_id=chat_id,
                        header="📢 <b>The Last Notice</b>",
                    )
            else:
                already_running_msg = (
                    "✅ <b>The monitor is already running 24/7!</b>\n"
                    "No need to restart—you are already connected and will automatically "
                    "receive new notices here as soon as they are published."
                )
                send_telegram_message(session, chat_id, already_running_msg)

        if changed:
            state["_meta"] = {
                "last_update_id": last_update_id,
                "onboarded_chats": sorted(onboarded_chats),
            }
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
    )
    if not notice.get("hide_site_url", False):
        plain_text += f"Notice Board: {notice['detail_url']}\n"

    site_btn_html = ""
    if not notice.get("hide_site_url", False):
        site_btn_html = f"""
            <a href="{html.escape(notice['detail_url'])}"
               style="background-color: #0b5ed7; color: #ffffff; padding: 10px 16px; text-decoration: none; border-radius: 5px; display: inline-block;">
               🔗 View Notice Board
            </a>
        """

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
            {site_btn_html}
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
                f"Latest non-pinned notice: '{latest_notice['title']}' ({latest_notice['date']})"
            )
    except Exception as exc:
        logger.error(f"Failed to fetch notices from JUST API: {exc}")

    # 1. Process /start commands (1st time vs 2nd+ time)
    cmd_updated = handle_telegram_commands(session, state, latest_notice)
    if cmd_updated:
        save_state(state)

    if not notices:
        logger.warning("No notices available to process. Exiting.")
        return

    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0
    email_enabled = bool(SMTP_EMAIL and SMTP_APP_PASSWORD)

    # 2. First-Run Initialization (Only runs if seen_notices.json is empty)
    if is_first_run:
        logger.info("First run detected! Seeding all 20 notices into seen_notices.json...")
        now_iso = datetime.now(timezone.utc).isoformat()
        latest_id = latest_notice["id"]

        for item in notices:
            if item["id"] == latest_id:
                tg_ok = send_telegram_alert(
                    session, item, state=state, header="📢 <b>The Last Notice</b>"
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
        logger.info("Initial seed complete!")
        return

    # 3. Normal Scheduled Run: Send any unseen notices in chronological order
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
        tg_ok = tg_already_sent or send_telegram_alert(session, item, state=state)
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