import hashlib
import html
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Configuration & Logging Setup
# ---------------------------------------------------------------------------
TARGET_URL = "https://just.edu.bd/notices"
BASE_URL = "https://just.edu.bd"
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

DATE_REGEX = re.compile(
    r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# HTTP Session for Telegram API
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
# Headless Browser Scraper (Renders JS on just.edu.bd/notices)
# ---------------------------------------------------------------------------
def make_notice_id(title: str, date_str: str, download_url: str, detail_url: str) -> str:
    raw_key = f"{date_str.strip()}|{title.strip()}|{download_url.strip() or detail_url.strip()}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def fetch_rendered_html() -> str:
    """Uses Headless Chromium to render the JavaScript notice board on just.edu.bd/notices."""
    logger.info(f"Launching headless browser to render {TARGET_URL} ...")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        # Use domcontentloaded instead of networkidle so it never hangs on background connections
        logger.info("Navigating to page...")
        page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)

        # Wait up to 12 seconds for the notice dates or 'Download' links to render
        logger.info("Waiting for notice items to render in DOM...")
        try:
            page.wait_for_function(
                """() => document.body && (
                    document.body.innerText.includes('Download') ||
                    /\\d{1,2}\\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)/i.test(document.body.innerText)
                )""",
                timeout=12000,
            )
            # Give React 1 extra second to finish rendering all 20 cards
            page.wait_for_timeout(1000)
        except Exception:
            logger.warning("Timed out waiting for 'Download' text; capturing current DOM snapshot.")

        html_content = page.content()
        browser.close()
        logger.info(f"Captured rendered HTML ({len(html_content)} bytes).")
        return html_content


def fetch_notices() -> list[dict]:
    html_content = fetch_rendered_html()
    soup = BeautifulSoup(html_content, "lxml")
    notices = []
    seen_in_page = set()

    # Strategy 1: Match every rendered notice block that has a date
    all_elements = soup.find_all(["div", "li", "tr", "article", "section"])
    for elem in all_elements:
        elem_text = " ".join(elem.get_text(" ", strip=True).split())
        date_matches = DATE_REGEX.findall(elem_text)

        # A single notice card has exactly 1 publication date inside it
        if len(date_matches) != 1:
            continue

        # Check if a smaller child element already has this exact single date (we want the tightest card container)
        child_has_same = False
        for child in elem.find_all(["div", "li", "tr", "article"], recursive=False):
            child_text = " ".join(child.get_text(" ", strip=True).split())
            if len(DATE_REGEX.findall(child_text)) == 1 and len(child_text) > 25:
                child_has_same = True
                break
        if child_has_same:
            continue

        raw_lines = [
            line.strip()
            for line in elem.get_text("\n", strip=True).splitlines()
            if line.strip()
        ]
        if len(raw_lines) < 2:
            continue

        pub_date = date_matches[0]

        # Extract Tags
        tags = "General"
        for i, line in enumerate(raw_lines):
            if line.lower().startswith("tags:"):
                tag_val = line[5:].strip()
                if not tag_val and i + 1 < len(raw_lines):
                    tag_val = raw_lines[i + 1]
                tags = tag_val or "General"
                break

        # Extract Links (Download & Detail URL)
        download_url = TARGET_URL
        detail_url = TARGET_URL
        title_candidates = []

        for a_tag in elem.find_all("a", href=True):
            href = urljoin(BASE_URL, a_tag["href"].strip())
            txt = " ".join(a_tag.get_text().split())
            if txt.lower() == "download" or href.lower().endswith((".pdf", ".doc", ".docx", ".jpg", ".png")):
                download_url = href
            elif len(txt) > 5 and not txt.lower().startswith("tags"):
                title_candidates.append(txt)
                detail_url = href

        # Extract Title
        if title_candidates:
            title = max(title_candidates, key=len)
        else:
            filtered = [
                line
                for line in raw_lines
                if pub_date not in line
                and not line.lower().startswith("tags")
                and line.lower() != "download"
                and not line.lower().startswith("circular")
                and line.lower() not in {"general", "admission", "job", "noc", "tender", "hall"}
            ]
            title = max(filtered, key=len) if filtered else ""

        if not title or len(title) < 4:
            continue

        notice_id = make_notice_id(title, pub_date, download_url, detail_url)
        if notice_id in seen_in_page:
            continue
        seen_in_page.add(notice_id)

        notices.append(
            {
                "id": notice_id,
                "title": title,
                "date": pub_date,
                "tags": tags,
                "detail_url": detail_url,
                "download_url": download_url,
            }
        )

    logger.info(f"Parsed {len(notices)} notices from the rendered page.")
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

    # Check if anyone sent /start to the Telegram bot
    cmd_updated = handle_telegram_commands(session, state)

    # Check if we have any notice entries yet (ignoring the _meta key)
    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0
    email_enabled = bool(SMTP_EMAIL and SMTP_APP_PASSWORD)

    try:
        notices = fetch_notices()
    except Exception as exc:
        logger.error(f"Website unreachable or browser rendering failed: {exc}")
        if cmd_updated:
            save_state(state)
        sys.exit(0)

    if not notices:
        logger.warning("No notices were extracted from the page. Exiting safely.")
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