import hashlib
import html
import json
import logging
import os
import re
import sys
import time
import urllib3
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Suppress warnings if SSL fallback is needed for BD university servers
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Configuration & Logging Setup
# ---------------------------------------------------------------------------
API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&tag_excludes=Job,Hall,Tender&search=&limit=20"
WEB_BASE_URL = "https://just.edu.bd/notices"
API_BASE_URL = "https://api.v2.just.edu.bd"
STATE_FILE = "seen_notices.json"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
FORCE_TEST = os.getenv("FORCE_TEST", "false").strip().lower() == "true" or "--test" in sys.argv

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
                "Chrome/130.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://just.edu.bd",
            "Referer": "https://just.edu.bd/",
        }
    )
    return session


# ---------------------------------------------------------------------------
# Date Parsing & Chronological Sorting (Ignores Pinned Order)
# ---------------------------------------------------------------------------
def parse_date_obj(raw_date: str) -> datetime:
    if not raw_date:
        return datetime.min
    raw_str = str(raw_date).strip()
    clean_str = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", raw_str)

    formats = [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d %b %Y",
        "%d %B %Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(clean_str[:26].rstrip("Z") + ("Z" if "Z" in fmt else ""), fmt)
        except ValueError:
            continue

    iso_match = re.search(r"(\d{4}-\d{2}-\d{2})", clean_str)
    if iso_match:
        try:
            return datetime.strptime(iso_match.group(1), "%Y-%m-%d")
        except ValueError:
            pass

    return datetime.min


def format_date(raw_date: str) -> str:
    dt = parse_date_obj(raw_date)
    if dt != datetime.min:
        return dt.strftime("%d %b %Y")
    return str(raw_date).strip() if raw_date else "Date not specified"


def get_truly_latest_notice(notices: list[dict]) -> dict:
    """Picks the chronologically newest notice, skipping older pinned notices at index 0."""
    if not notices:
        return {}
    # Find the notice with the highest actual publication date timestamp
    newest_by_date = max(notices, key=lambda n: n.get("timestamp", 0.0))
    if newest_by_date.get("timestamp", 0.0) > 0:
        return newest_by_date
    # Fallback: pick first non-pinned notice, or index 1 if index 0 is pinned
    for n in notices:
        if not n.get("is_pinned", False):
            return n
    return notices[0]


# ---------------------------------------------------------------------------
# Direct JSON API Fetcher & Google Drive Link Extractor
# ---------------------------------------------------------------------------
def find_attachment_url(obj) -> str:
    """Recursively searches the notice JSON for a Google Drive link or file URL."""
    drive_links = []
    other_links = []

    def _walk(item):
        if isinstance(item, str):
            val = item.strip()
            if "drive.google.com" in val or "docs.google.com" in val:
                drive_links.append(val)
            elif val.startswith(("http://", "https://")) and any(
                ext in val.lower()
                for ext in (".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png", "/uploads/", "/storage/", "/files/", "drive")
            ):
                other_links.append(val)
        elif isinstance(item, dict):
            for k, v in item.items():
                if k not in ("slug", "id", "_id", "title"):
                    _walk(v)
        elif isinstance(item, list):
            for sub in item:
                _walk(sub)

    _walk(obj)
    if drive_links:
        return drive_links[0]
    if other_links:
        return other_links[0]
    return ""


def extract_notice_list(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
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
    title = (
        raw.get("title")
        or raw.get("name")
        or raw.get("heading")
        or raw.get("subject")
        or "Untitled JUST Notice"
    )
    title = " ".join(str(title).split())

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
    dt_obj = parse_date_obj(raw_date)
    pub_date = format_date(raw_date)
    timestamp = dt_obj.timestamp() if dt_obj != datetime.min else 0.0

    is_pinned = bool(
        raw.get("is_pinned")
        or raw.get("isPinned")
        or raw.get("pinned")
        or raw.get("highlighted")
        or raw.get("is_highlighted")
    )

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

    download_url = find_attachment_url(raw)
    if not download_url:
        rel = raw.get("file") or raw.get("attachment") or raw.get("path") or raw.get("url") or ""
        if isinstance(rel, str) and rel.strip():
            rel_str = rel.strip()
            download_url = rel_str if rel_str.startswith("http") else urljoin(API_BASE_URL + "/", rel_str.lstrip("/"))
        else:
            download_url = WEB_BASE_URL

    slug_or_id = raw.get("slug") or raw.get("_id") or raw.get("id") or raw.get("uid") or ""
    detail_url = f"https://just.edu.bd/notices/{slug_or_id}" if slug_or_id else WEB_BASE_URL

    raw_id = str(raw.get("_id") or raw.get("id") or raw.get("uid") or raw.get("slug") or "").strip()
    if not raw_id:
        key_str = f"{pub_date}|{title}|{download_url}"
        raw_id = hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:16]

    return {
        "id": raw_id,
        "title": title,
        "date": pub_date,
        "timestamp": timestamp,
        "is_pinned": is_pinned,
        "tags": tags or "General",
        "detail_url": detail_url,
        "download_url": download_url,
    }


def fetch_notices(session: requests.Session) -> list[dict]:
    logger.info(f"Fetching notices from JSON API: {API_URL}")
    try:
        resp = session.get(API_URL, timeout=25)
    except requests.exceptions.SSLError:
        logger.warning("SSL certificate chain issue on JUST API; retrying with verify=False...")
        resp = session.get(API_URL, timeout=25, verify=False)

    logger.info(f"JUST API HTTP Status: {resp.status_code}")
    resp.raise_for_status()
    payload = resp.json()

    raw_items = extract_notice_list(payload)
    if not raw_items:
        logger.warning(f"API returned 0 items. Raw top-level keys: {list(payload.keys()) if isinstance(payload, dict) else type(payload)}")
        return []

    # Print sample keys & values of the first notice so we can inspect the exact schema in logs
    sample = raw_items[0]
    logger.info(f"API returned {len(raw_items)} raw notices. Sample keys: {list(sample.keys())}")
    logger.info(f"Sample raw item #0 preview: {json.dumps(sample, ensure_ascii=False)[:400]}")

    notices = []
    seen_ids = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        norm = normalize_notice(item)
        if norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            notices.append(norm)

    logger.info(f"Normalized {len(notices)} unique notices.")
    return notices


# ---------------------------------------------------------------------------
# Telegram Notification & Command Functions
# ---------------------------------------------------------------------------
def build_telegram_notice_html(notice: dict, header: str = "🔔 <b>New JUST Notice Published</b>") -> str:
    safe_title = html.escape(notice["title"])
    safe_date = html.escape(notice["date"])
    safe_tags = html.escape(notice["tags"])
    detail_url = html.escape(notice["detail_url"])
    download_url = html.escape(notice["download_url"])

    return (
        f"{header}\n\n"
        f"📌 <b>Title:</b> {safe_title}\n"
        f"📅 <b>Date:</b> {safe_date}\n"
        f"🏷️ <b>Tags:</b> <code>{safe_tags}</code>\n\n"
        f"🔗 <a href=\"{detail_url}\">View Notice on Website</a>\n"
        f"📥 <a href=\"{download_url}\">Download Official Attachment</a>"
    )


def send_telegram_message(session: requests.Session, chat_id: str | int, html_text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        logger.error("Cannot send Telegram message: TELEGRAM_BOT_TOKEN or chat_id is empty!")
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
        logger.info(f"Successfully delivered Telegram message to chat_id={chat_id}.")
        return True
    except Exception as exc:
        logger.error(f"Telegram HTTP request failed: {exc}")
        return False


def send_telegram_alert(
    session: requests.Session,
    notice: dict,
    chat_id: str | int | None = None,
    header: str = "🔔 <b>New JUST Notice Published</b>",
) -> bool:
    target_chat = chat_id or TELEGRAM_CHAT_ID
    msg_html = build_telegram_notice_html(notice, header=header)
    return send_telegram_message(session, target_chat, msg_html)


def handle_telegram_commands(
    session: requests.Session, state: dict, latest_notice: dict | None
) -> bool:
    """Checks for /start messages sent to the bot and replies with the latest notice."""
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
            logger.error(f"Telegram getUpdates failed: {data}")
            return False

        updates = data.get("result", [])
        logger.info(f"Checked Telegram getUpdates: found {len(updates)} pending message(s).")

        for update in updates:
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
                    "Here is the latest notice from the website:"
                )
                send_telegram_message(session, chat_id, welcome_msg)
                if latest_notice:
                    send_telegram_alert(
                        session,
                        latest_notice,
                        chat_id=chat_id,
                        header="📢 <b>Latest Published Notice</b>",
                    )
                else:
                    send_telegram_message(
                        session,
                        chat_id,
                        "⚠️ <i>The JUST API did not return notices during this check, but I will alert you as soon as a new notice appears!</i>",
                    )

        if changed:
            state["_meta"] = {"last_update_id": last_update_id}
    except Exception as exc:
        logger.error(f"Error while checking Telegram getUpdates: {exc}")

    return changed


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
    # 1. Print Startup Diagnostics so we immediately see if GitHub Secrets are loaded
    logger.info("=== Starting JUST Notice Monitor ===")
    logger.info(f"TELEGRAM_BOT_TOKEN configured: {'YES (len=' + str(len(TELEGRAM_BOT_TOKEN)) + ')' if TELEGRAM_BOT_TOKEN else 'NO - EMPTY!'}")
    logger.info(f"TELEGRAM_CHAT_ID configured: {'YES (' + TELEGRAM_CHAT_ID + ')' if TELEGRAM_CHAT_ID else 'NO - EMPTY!'}")
    logger.info(f"FORCE_TEST mode: {FORCE_TEST}")

    session = create_http_session()
    state = load_state()

    # 2. Fetch Notices from JUST API
    notices = []
    latest_notice = None
    try:
        notices = fetch_notices(session)
        if notices:
            latest_notice = get_truly_latest_notice(notices)
            logger.info(
                f"Chronologically latest notice selected: '{latest_notice['title']}' "
                f"({latest_notice['date']}) | Drive/Attachment: {latest_notice['download_url']}"
            )
    except Exception as exc:
        logger.error(f"Failed to fetch notices from JUST API: {exc}")

    # 3. Always check Telegram /start commands (even if the university API failed!)
    cmd_updated = handle_telegram_commands(session, state, latest_notice)

    # 4. If Force Test was checked in GitHub Actions (or --test passed), send a live test alert right now
    if FORCE_TEST:
        logger.info("FORCE_TEST is enabled! Sending immediate test message to Telegram...")
        if latest_notice:
            send_telegram_alert(
                session,
                latest_notice,
                header="🧪 <b>Test Alert: Latest Published Notice</b>",
            )
        else:
            send_telegram_message(
                session,
                TELEGRAM_CHAT_ID,
                "🧪 <b>JUST Notice Monitor Test:</b> Your Telegram connection is working! (However, the JUST API returned 0 notices on this run—check the GitHub Actions log).",
            )
        if cmd_updated:
            save_state(state)
        return

    if not notices:
        logger.warning("No notices available to process. Exiting.")
        if cmd_updated:
            save_state(state)
        return

    # 5. First-Run Initialization
    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0

    if is_first_run:
        logger.info("First run detected! Seeding all 20 notices and sending the latest one...")
        now_iso = datetime.now(timezone.utc).isoformat()
        latest_id = latest_notice["id"]

        for item in notices:
            if item["id"] == latest_id:
                tg_ok = send_telegram_alert(
                    session, item, header="📢 <b>Latest JUST Notice (Initial Sync)</b>"
                )
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "download_url": item["download_url"],
                    "telegram_sent": tg_ok,
                    "first_seen": now_iso,
                }
            else:
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "download_url": item["download_url"],
                    "telegram_sent": True,
                    "first_seen": now_iso,
                }
        save_state(state)
        logger.info("Initial seed complete.")
        return

    # 6. Normal Scheduled Run: Send any unseen notices
    state_changed = cmd_updated
    chronological_notices = sorted(notices, key=lambda n: n.get("timestamp", 0.0))

    for item in chronological_notices:
        nid = item["id"]
        record = state.get(nid, {})
        if record.get("telegram_sent", False):
            continue

        logger.info(f"New unseen notice detected: {item['title']} ({item['date']})")
        tg_ok = send_telegram_alert(session, item)
        time.sleep(1.5)

        state[nid] = {
            "title": item["title"],
            "date": item["date"],
            "download_url": item["download_url"],
            "telegram_sent": tg_ok,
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