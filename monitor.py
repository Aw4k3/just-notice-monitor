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

HIDDEN_SITE_TAGS = {"hall", "job", "tender"}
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
        resp = session.get(API_URL, timeout=25, verify=False)

    resp.raise_for_status()
    payload = resp.json()
    raw_items = payload.get("response", []) if isinstance(payload, dict) else []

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
    if not notices:
        return {}
    non_pinned = [n for n in notices if not n.get("is_pinned", False)]
    pool = non_pinned if non_pinned else notices
    return max(pool, key=lambda n: (n.get("show_ts", 0.0), n.get("created_ts", 0)))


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

    if not notice.get("hide_site_url", False):
        detail_url = html.escape(notice["detail_url"])
        msg += f"\n🔗 <a href=\"{detail_url}\">View Notice Board on Website</a>"

    return msg


def send_telegram_message(session: requests.Session, chat_id: str | int, html_text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        logger.error("Cannot send Telegram message: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing.")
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
    any_ok = False
    for target in targets:
        if send_telegram_message(session, target, msg_html):
            any_ok = True
    return any_ok


def handle_telegram_commands(
    session: requests.Session, state: dict, latest_notice: dict | None
) -> bool:
    """
    Polls getUpdates if no external webhook is active.
    If a Vercel webhook IS active, Telegram returns 409 Conflict here, which we safely ignore.
    """
    if not TELEGRAM_BOT_TOKEN:
        return False

    meta = state.get("_meta", {})
    last_update_id = meta.get("last_update_id", 0)
    onboarded_chats = set(str(c) for c in meta.get("onboarded_chats", []))

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 2}
    if last_update_id:
        params["offset"] = last_update_id + 1

    changed = False
    replied_this_run = set()

    try:
        resp = session.get(api_url, params=params, timeout=10)
        if resp.status_code == 409:
            logger.info("Webhook is active for instant /start replies; skipping getUpdates polling.")
            return False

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

            if not chat_id or not text.lower().startswith("/start"):
                continue

            chat_id_str = str(chat_id)
            if chat_id_str in replied_this_run:
                continue
            replied_this_run.add(chat_id_str)

            if chat_id_str not in onboarded_chats:
                welcome_msg = (
                    "👋 <b>Welcome to the JUST Notice Monitor!</b> 🎓🔔\n\n"
                    "You are now connected! I automatically check the official "
                    "Jashore University of Science and Technology notice board "
                    "(<code>just.edu.bd/notices</code>) 24/7.\n\n"
                    "ℹ️ <b>Note:</b> Notices for <b>Tender, Jobs, and Hall</b> are not visible "
                    "on the default website notice board, so I track them directly from the "
                    "server and send their official Google Drive files straight to you.\n\n"
                    "Here is the last notice:"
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
                    "No need to restart—you will automatically receive new notices here as soon as they are published."
                )
                send_telegram_message(session, chat_id, already_running_msg)

        if changed:
            state["_meta"] = {
                "last_update_id": last_update_id,
                "onboarded_chats": sorted(onboarded_chats),
            }
            session.get(api_url, params={"offset": last_update_id + 1, "timeout": 1}, timeout=10)
    except Exception as exc:
        logger.warning(f"Telegram command check note: {exc}")

    return changed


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
            logger.info(f"Latest non-pinned notice: '{latest_notice['title']}' ({latest_notice['date']})")
    except Exception as exc:
        logger.error(f"Failed to fetch notices from JUST API: {exc}")

    cmd_updated = handle_telegram_commands(session, state, latest_notice)
    if cmd_updated:
        save_state(state)

    if not notices:
        logger.warning("No notices available to process. Exiting.")
        return

    notice_keys = [k for k in state.keys() if k != "_meta"]
    is_first_run = len(notice_keys) == 0

    if is_first_run:
        logger.info("First run detected! Seeding all 20 notices and sending the latest notice...")
        now_iso = datetime.now(timezone.utc).isoformat()
        latest_id = latest_notice["id"]

        for item in notices:
            if item["id"] == latest_id:
                tg_ok = send_telegram_alert(
                    session, item, state=state, header="📢 <b>The Last Notice</b>"
                )
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "tags": item["tags"],
                    "download_url": item["download_url"],
                    "telegram_sent": tg_ok,
                    "first_seen": now_iso,
                }
            else:
                state[item["id"]] = {
                    "title": item["title"],
                    "date": item["date"],
                    "tags": item["tags"],
                    "download_url": item["download_url"],
                    "telegram_sent": True,
                    "first_seen": now_iso,
                }
        save_state(state)
        logger.info("Initial seed complete!")
        return

    state_changed = False
    chronological_notices = sorted(
        notices, key=lambda n: (n.get("show_ts", 0.0), n.get("created_ts", 0))
    )

    for item in chronological_notices:
        nid = item["id"]
        record = state.get(nid, {})
        if record.get("telegram_sent", False):
            continue

        logger.info(f"New unseen notice detected: {item['title']} ({item['date']})")
        tg_ok = send_telegram_alert(session, item, state=state)
        time.sleep(1.5)

        state[nid] = {
            "title": item["title"],
            "date": item["date"],
            "tags": item["tags"],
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