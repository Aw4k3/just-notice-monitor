import base64
import html
import json
import os
import urllib3
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&search=&limit=20"
WEB_BASE_URL = "https://just.edu.bd/notices"
HIDDEN_SITE_TAGS = {"hall", "job", "tender"}
BD_TZ = timezone(timedelta(hours=6))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "Aw4k3/just-notice-monitor").strip()
STATE_FILE_PATH = "seen_notices.json"

# Fast in-memory cache backed by permanent GitHub seen_notices.json storage
SEEN_USERS_CACHE = set()


# ---------------------------------------------------------------------------
# Permanent Subscriber Storage via GitHub API (seen_notices.json)
# ---------------------------------------------------------------------------
def check_and_register_user(chat_id_str: str) -> bool:
    """
    Returns True if the user is ALREADY registered, or False if this is their FIRST time.
    Permanently saves first-time users into seen_notices.json on GitHub so both
    Vercel and the 15-minute GitHub Actions cron job share the exact same subscriber list!
    """
    if chat_id_str in SEEN_USERS_CACHE:
        return True

    if not GITHUB_TOKEN or not GITHUB_REPO:
        SEEN_USERS_CACHE.add(chat_id_str)
        return False

    gh_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{STATE_FILE_PATH}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        resp = requests.get(gh_url, headers=headers, timeout=8)
        if resp.status_code == 200:
            file_info = resp.json()
            sha = file_info.get("sha")
            raw_content = base64.b64decode(file_info.get("content", "")).decode("utf-8")
            state = json.loads(raw_content) if raw_content.strip() else {}
        else:
            sha = None
            state = {}

        meta = state.get("_meta", {})
        onboarded = set(str(c) for c in meta.get("onboarded_chats", []))

        # Warm the cache with all known users from GitHub
        SEEN_USERS_CACHE.update(onboarded)

        if chat_id_str in onboarded:
            return True

        # First-time user! Add them to onboarded_chats and commit back to GitHub
        onboarded.add(chat_id_str)
        SEEN_USERS_CACHE.add(chat_id_str)
        meta["onboarded_chats"] = sorted(onboarded)
        state["_meta"] = meta

        updated_json = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
        encoded_content = base64.b64encode(updated_json.encode("utf-8")).decode("utf-8")

        put_payload = {
            "message": f"chore: register subscriber {chat_id_str} [skip ci]",
            "content": encoded_content,
        }
        if sha:
            put_payload["sha"] = sha

        requests.put(gh_url, headers=headers, json=put_payload, timeout=8)
        return False
    except Exception as exc:
        print(f"GitHub state sync error: {exc}")
        SEEN_USERS_CACHE.add(chat_id_str)
        return False


# ---------------------------------------------------------------------------
# JUST Notice API Parser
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


def fetch_latest_unpinned_notice() -> dict | None:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://just.edu.bd",
        "Referer": "https://just.edu.bd/",
    }
    try:
        resp = requests.get(API_URL, headers=headers, timeout=10)
    except requests.exceptions.SSLError:
        resp = requests.get(API_URL, headers=headers, timeout=10, verify=False)

    resp.raise_for_status()
    payload = resp.json()
    raw_items = payload.get("response", []) if isinstance(payload, dict) else []
    if not raw_items:
        return None

    notices = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        nid = str(raw.get("_id") or "").strip()
        title = " ".join(str(raw.get("notice") or "Untitled JUST Notice").split())
        pub_date, show_ts = parse_show_date_to_bd(raw.get("show_date", ""))
        created_ts = object_id_timestamp(nid) or show_ts
        is_pinned = bool(raw.get("pin", False))

        raw_tags = raw.get("tags", [])
        tags_list = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list) and raw_tags
            else ["General"]
        )
        tags = ", ".join(tags_list)
        tags_lower = [t.lower() for t in tags_list]

        notices.append(
            {
                "id": nid,
                "title": title,
                "date": pub_date,
                "show_ts": show_ts,
                "created_ts": created_ts,
                "is_pinned": is_pinned,
                "tags": tags,
                "tags_lower": tags_lower,
                "hide_site_url": any(t in HIDDEN_SITE_TAGS for t in tags_lower),
                "detail_url": WEB_BASE_URL,
                "download_url": str(raw.get("file_src") or "").strip() or WEB_BASE_URL,
            }
        )

    non_pinned = [n for n in notices if not n["is_pinned"]]
    pool = non_pinned if non_pinned else notices
    return max(pool, key=lambda n: (n["show_ts"], n["created_ts"])) if pool else None


def build_notice_html(notice: dict) -> str:
    safe_title = html.escape(notice["title"])
    safe_date = html.escape(notice["date"])
    safe_tags = html.escape(notice["tags"])
    download_url = html.escape(notice["download_url"])

    msg = (
        f"📢 <b>The Last Notice</b>\n\n"
        f"📌 <b>Title:</b> {safe_title}\n"
        f"📅 <b>Date:</b> {safe_date}\n"
        f"🏷️ <b>Tags:</b> <code>{safe_tags}</code>\n\n"
        f"📥 <a href=\"{download_url}\">Download Official Attachment (Google Drive)</a>"
    )
    if not notice.get("hide_site_url", False):
        detail_url = html.escape(notice["detail_url"])
        msg += f"\n🔗 <a href=\"{detail_url}\">View Notice Board on Website</a>"
    return msg


def send_telegram_message(chat_id: int | str, text_html: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=10,
    )


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"JUST Notice Monitor Telegram Webhook is active 24/7!")

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length > 0 else b"{}"

        try:
            update = json.loads(body.decode("utf-8"))
            message = update.get("message", {})
            text = str(message.get("text", "")).strip()
            chat_id = message.get("chat", {}).get("id")

            if chat_id and text.lower().startswith("/start"):
                chat_key = str(chat_id)
                already_registered = check_and_register_user(chat_key)

                if already_registered:
                    already_msg = (
                        "✅ <b>The monitor is already running 24/7!</b>\n"
                        "No need to restart—you are already connected and will automatically "
                        "receive new notices here as soon as they are published."
                    )
                    send_telegram_message(chat_id, already_msg)
                else:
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
                    send_telegram_message(chat_id, welcome_msg)

                    latest = fetch_latest_unpinned_notice()
                    if latest:
                        send_telegram_message(chat_id, build_notice_html(latest))
        except Exception as exc:
            print(f"Webhook error: {exc}")

        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')