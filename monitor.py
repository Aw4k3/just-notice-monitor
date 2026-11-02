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
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Configuration & Logging Setup
# ---------------------------------------------------------------------------
TARGET_URL = "https://just.edu.bd/notices"
BASE_URL = "https://just.edu.bd"
STATE_FILE = "seen_notices.json"

# Environment variables (loaded from GitHub Secrets)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Optional Email variables (automatically skipped if left empty)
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
# Resilient HTTP Session (Handles JUST Server Downtime & Slow Responses)
# ---------------------------------------------------------------------------
def create_http_session() -> requests.Session:
    session = requests.Session()
    retry_strategy = Retry(
        total=4,
        backoff_factor=2,  # Waits 2s, 4s, 8s, 16s between retries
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
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        }
    )
    return session


# ---------------------------------------------------------------------------
# Notice Scraper & Parser
# ---------------------------------------------------------------------------
def make_notice_id(title: str, date_str: str, download_url: str, detail_url: str) -> str:
    """Generates a deterministic unique ID for each notice."""
    raw_key = f"{date_str.strip()}|{title.strip()}|{download_url.strip() or detail_url.strip()}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def fetch_notices(session: requests.Session) -> list[dict]:
    """Fetches and parses all notices listed on Page 1 of just.edu.bd/notices."""
    logger.info(f"Fetching notices from {TARGET_URL} ...")
    response = session.get(TARGET_URL, timeout=30)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "lxml")
    notices = []
    seen_in_page = set()

    # Locate every "Download" link on the notice board and inspect its container card/row
    for a_tag in soup.find_all("a", href=True):
        link_text = " ".join(a_tag.get_text().split())
        if link_text.lower() != "download":
            continue

        download_url = urljoin(BASE_URL, a_tag["href"].strip())

        # Climb up DOM parents to find the individual notice card/row container
        container = a_tag.parent
        for _ in range(6):
            if container is None:
                break
            container_text = " ".join(container.get_text(" ", strip=True).split())
            # A valid single notice container has a date and strictly 1 Download button
            dl_count = sum(
                1
                for link in container.find_all("a")
                if " ".join(link.get_text().split()).lower() == "download"
            )
            if DATE_REGEX.search(container_text) and dl_count == 1:
                break
            container = container.parent

        if not container:
            continue

        raw_lines = [
            line.strip()
            for line in container.get_text("\n", strip=True).splitlines()
            if line.strip()
        ]

        # Extract Date
        pub_date = "Date not specified"
        for line in raw_lines:
            match = DATE_REGEX.search(line)
            if match:
                pub_date = match.group(1)
                break

        # Extract Tags
        tags = "General"
        for i, line in enumerate(raw_lines):
            if line.lower().startswith("tags:"):
                tag_val = line[5:].strip()
                if not tag_val and i + 1 < len(raw_lines):
                    tag_val = raw_lines[i + 1]
                tags = tag_val or "General"
                break

        # Extract Title and Optional Detail Link
        detail_url = TARGET_URL
        title_candidates = []
        for link in container.find_all("a", href=True):
            txt = " ".join(link.get_text().split())
            if txt.lower() != "download" and len(txt) > 5 and not txt.lower().startswith("tags"):
                title_candidates.append(txt)
                detail_url = urljoin(BASE_URL, link["href"].strip())

        if title_candidates:
            title = max(title_candidates, key=len)
        else:
            # Fallback: Filter out date, "Tags:", and "Download" lines to isolate the title
            filtered = [
                line
                for line in raw_lines
                if pub_date not in line
                and not line.lower().startswith("tags")
                and line.lower() != "download"
                and line.lower() not in {"circular", "general", "admission", "job", "noc", "tender"}
            ]
            title = max(filtered, key=len) if filtered else "Untitled JUST Notice"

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

    logger.info(f"Parsed {len(notices)} notices from the page.")
    return notices


# ---------------------------------------------------------------------------
# Notification Channels (Telegram + Optional Gmail SMTP)
# ---------------------------------------------------------------------------
def send_telegram_alert(session: requests.Session, notice: dict) -> bool:
    """Sends a rich HTML-formatted alert via the Official Telegram Bot API."""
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
    """Sends an HTML email alert via Gmail SMTP using an App Password."""
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD:
        logger.info("Email credentials not set; skipping email notification.")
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
          <hr style="margin-top: 24px; border: none; border-top: 1px solid #eee;" />
          <p style="font-size: 12px; color: #666;">Automated alert from your JUST Notice Monitor (just.edu.bd/notices).</p>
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
    is_first_run = len(state) == 0
    email_enabled = bool(SMTP_EMAIL and SMTP_APP_PASSWORD)

    try:
        notices = fetch_notices(session)
    except Exception as exc:
        logger.error(f"Website unreachable or parsing failed during this run: {exc}")
        # Exit 0 on temporary university website downtime so GitHub doesn't spam you with "Workflow Failed" emails
        sys.exit(0)

    if not notices:
        logger.warning("No notices were extracted from the page. Exiting safely.")
        sys.exit(0)

    # First-Run Initialization: Seed existing notices and send ONLY the top 1 notice as a live test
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
    state_changed = False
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
            time.sleep(1.5)  # Respect Telegram 1 msg/sec rate limit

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