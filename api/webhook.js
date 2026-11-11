const API_URL = "https://api.v2.just.edu.bd/api/notices?page=null&ref=null&search=&limit=20";
const WEB_BASE_URL = "https://just.edu.bd/notices";
const HIDDEN_SITE_TAGS = new Set(["hall", "job", "tender"]);

// In-memory set to track users who already pressed /start
const seenUsers = new Set();

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatBdDate(isoStr) {
  if (!isoStr) return { formatted: "Date not specified", ts: 0 };
  try {
    const dt = new Date(isoStr);
    // Add 6 hours for Bangladesh Standard Time (UTC+6)
    const bdTime = new Date(dt.getTime() + 6 * 3600 * 1000);
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const day = String(bdTime.getUTCDate()).padStart(2, "0");
    const month = months[bdTime.getUTCMonth()];
    const year = bdTime.getUTCFullYear();
    return { formatted: `${day} ${month} ${year}`, ts: dt.getTime() };
  } catch {
    return { formatted: String(isoStr), ts: 0 };
  }
}

function getObjectIdTimestamp(oid) {
  try {
    return parseInt(String(oid).slice(0, 8), 16) || 0;
  } catch {
    return 0;
  }
}

async function fetchLatestUnpinnedNotice() {
  const resp = await fetch(API_URL, {
    headers: {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*",
      "Origin": "https://just.edu.bd",
      "Referer": "https://just.edu.bd/",
    },
  });
  if (!resp.ok) return null;
  const payload = await resp.json();
  const rawItems = Array.isArray(payload?.response) ? payload.response : [];
  if (!rawItems.length) return null;

  const notices = rawItems.map((raw) => {
    const id = String(raw._id || "").trim();
    const title = String(raw.notice || raw.title || "Untitled JUST Notice").replace(/\s+/g, " ").trim();
    const { formatted: date, ts: showTs } = formatBdDate(raw.show_date);
    const createdTs = getObjectIdTimestamp(id);
    const isPinned = Boolean(raw.pin);
    const tagsList = Array.isArray(raw.tags) && raw.tags.length ? raw.tags.map((t) => String(t).trim()) : ["General"];
    const tagsLower = tagsList.map((t) => t.toLowerCase());
    const hideSiteUrl = tagsLower.some((t) => HIDDEN_SITE_TAGS.has(t));
    const downloadUrl = String(raw.file_src || "").trim() || WEB_BASE_URL;

    return {
      id,
      title,
      date,
      showTs,
      createdTs,
      isPinned,
      tags: tagsList.join(", "),
      hideSiteUrl,
      detailUrl: WEB_BASE_URL,
      downloadUrl,
    };
  });

  const nonPinned = notices.filter((n) => !n.isPinned);
  const pool = nonPinned.length ? nonPinned : notices;
  pool.sort((a, b) => (b.showTs - a.showTs) || (b.createdTs - a.createdTs));
  return pool[0] || null;
}

function buildNoticeHtml(notice) {
  let msg =
    `📢 <b>The Last Notice</b>\n\n` +
    `📌 <b>Title:</b> ${escapeHtml(notice.title)}\n` +
    `📅 <b>Date:</b> ${escapeHtml(notice.date)}\n` +
    `🏷️ <b>Tags:</b> <code>${escapeHtml(notice.tags)}</code>\n\n` +
    `📥 <a href="${escapeHtml(notice.downloadUrl)}">Download Official Attachment (Google Drive)</a>`;

  if (!notice.hideSiteUrl) {
    msg += `\n🔗 <a href="${escapeHtml(notice.detailUrl)}">View Notice Board on Website</a>`;
  }
  return msg;
}

async function sendTelegramMessage(token, chatId, textHtml) {
  await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text: textHtml,
      parse_mode: "HTML",
      disable_web_page_preview: false,
    }),
  });
}

export default async function handler(req, res) {
  if (req.method === "GET") {
    return res.status(200).send("JUST Notice Monitor Telegram Webhook is live 24/7!");
  }

  if (req.method === "POST") {
    const token = (process.env.TELEGRAM_BOT_TOKEN || "").trim();
    try {
      const update = typeof req.body === "string" ? JSON.parse(req.body) : req.body || {};
      const message = update.message || {};
      const text = String(message.text || "").trim();
      const chatId = message.chat?.id;

      if (token && chatId && text.toLowerCase().startsWith("/start")) {
        const chatKey = String(chatId);

        if (seenUsers.has(chatKey)) {
          const alreadyMsg =
            "✅ <b>The monitor is already running 24/7!</b>\n" +
            "No need to restart—you are already connected and will automatically " +
            "receive new notices here as soon as they are published.";
          await sendTelegramMessage(token, chatId, alreadyMsg);
        } else {
          seenUsers.add(chatKey);
          const welcomeMsg =
            "👋 <b>Welcome to the JUST Notice Monitor!</b> 🎓🔔\n\n" +
            "You are now connected! I automatically check the official " +
            "Jashore University of Science and Technology notice board " +
            "(<code>just.edu.bd/notices</code>) 24/7.\n\n" +
            "ℹ️ <b>Note:</b> Notices for <b>Tender, Jobs, and Hall</b> are not visible " +
            "on the default website notice board, so I track them directly from the " +
            "server and send their official Google Drive files straight to you.\n\n" +
            "Here is the last notice:";
          await sendTelegramMessage(token, chatId, welcomeMsg);

          const latest = await fetchLatestUnpinnedNotice();
          if (latest) {
            await sendTelegramMessage(token, chatId, buildNoticeHtml(latest));
          }
        }
      }
    } catch (err) {
      console.error("Webhook error:", err);
    }
    return res.status(200).json({ ok: true });
  }

  return res.status(405).send("Method Not Allowed");
}