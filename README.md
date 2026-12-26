# Telegram Media Caption & Spoiler Bot 🎬

A high-performance, fault-tolerant Telegram bot that automatically replaces and enriches group & channel media with custom saved captions, native spoiler overlays, content protection, and ordered batch reposting.

---

## ✨ Features

- **Automated Caption Enforcement**: Appends your custom-configured caption (with rich Telegram HTML support) to photos, videos, animations, documents, audio, and voice messages posted by administrators.
- **Spoiler Overlay**: Automatically applies native Telegram spoiler overlays to visual media (`photo`, `video`, `animation`).
- **Link Buttons**: Converts caption links into inline URL buttons using the link text as the button label. Other caption text and formatting remain in place.
- **Resilient Bulk & Album Media Handling**:
  - Automatically handles bulk uploads and albums (media groups) without dropping items.
  - Automatically chunks large albums (>10 items) to comply with Telegram Bot API limits.
  - Correctly extracts captions from whichever photo/video in an album holds the caption.
  - Gracefully falls back to individual reposts if an album cannot be posted as a group.
- **Strict Chronological Sequence**: All bulk media and single messages are guaranteed to be reposted in the exact sequential order sent by the admin (`message_id` order).
- **Adaptive 3x Retry Engine**: Retries failed sends up to 3 times with adaptive recoveries (falls back to clean plain text if HTML tags are malformed; drops invalid covers or spoilers). Halts subsequent messages in the chat queue until the current item succeeds ("stopping others").
- **Flood Wait Protection**: Built-in per-chat rate limiting and automated Telegram `429 Too Many Requests` backoff and retry.
- **In-Memory Caching**: Ultra-fast sub-microsecond DB lookups with MongoDB persistence to eliminate database bottlenecks during high-volume spikes.
- **Protected Content Controls**: Toggle copy/forwarding restrictions globally or per-group via `/protection on` / `/protection off`.
- **Admin Commands**:
  - `/cc` — Reply to any reposted media to edit or reset its caption in place.
  - `/rs` — Reply to a protected media message to send a one-time forwardable copy.
  - `/cp on` / `/cp off` — Add or skip the saved caption for new media in the current group.
  - `/rich on` / `/rich off` — Choose Rich Messages or standard captions for the current group. Group admins, including anonymous admins, can set this per group.
  - `/sp` / `/sp_on` / `/sp_off` — Toggle the spoiler effect on photos, videos, and animations for the current group.
  - `/protection` / `/protection_on` / `/protection_off` — View or toggle protected content mode for the current group.
  - `/setcap` / `/deletecap` — Set or delete the global media caption in private chat.

---

## Caption link buttons

In a private chat with the bot, use `/setcap` and enter a caption such as

```html
New videos every week
<a href="https://t.me/your_contact">💬 Contact</a>
<a href="https://t.me/your_support">🚩 Report</a>
```

Rich caption mode is enabled by default. Group admins can use `/rich off` to send standard Telegram media captions with clickable inline links, or `/rich on` to use Rich Messages. The setting is stored per group and applies to new reposts. Anonymous group admins can use the same commands.

During reposts, the bot removes any full line from the incoming media caption that contains a URL, email address, or `@username`. Saved caption text is not affected.

In Rich caption mode, the media keeps caption links inline at their original positions as compact Telegram Rich Message buttons. Button labels use italic letter forms. Button colors alternate by chat on each successful post that has buttons, cycling green `success` and red `danger`. The last color is saved in MongoDB, so the sequence continues after a restart. Multiple links in one post use the same color and stay in their original order. Telegram-formatted text links and `http`, `https`, or `tg://` anchor URLs are supported. Other links remain in the caption.

---

## 🛠️ Environment Variables

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | **Yes** | Telegram bot token from [@BotFather](https://t.me/BotFather). |
| `ADMIN_USER_IDS` | **Yes** | Comma-separated list of Telegram user IDs authorized as bot admins. |
| `MONGODB_URI` | **Yes** | MongoDB connection string (e.g. MongoDB Atlas SRV URI or local MongoDB). |
| `MONGODB_DATABASE` | No | Database name (default: `caption_spoiler_bot`). |
| `CONTACT` | No | Admin contact handle displayed on unauthorized access (default: `@sxit4n`). |
| `RENDER_EXTERNAL_URL` / `PUBLIC_URL` | For Webhook | Public URL of your deployed web service (e.g. `https://my-bot.onrender.com`). |
| `PORT` | No | HTTP server port for webhook and health checks (default: `10000`). |

---

## 🚀 Deployment

### Option 1: Render (Recommended Webhook Service)
1. Fork or push this repository to GitHub.
2. In Render Dashboard, click **New Web Service** and select this repo (or use Blueprint with `render.yaml`).
3. Set **Runtime** to `Python`.
4. Set **Build Command** to:
   ```bash
   pip install -r requirements.txt
   ```
5. Set **Start Command** to:
   ```bash
   python web.py
   ```
6. Add the required environment variables (`TELEGRAM_BOT_TOKEN`, `ADMIN_USER_IDS`, `MONGODB_URI`).
7. Render will automatically set `RENDER_EXTERNAL_URL` and register the webhook with Telegram.

### Option 2: VPS / Docker / Railway
1. Clone the repository and install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Set your environment variables in `.env`.
3. To run with webhooks in production:
   ```bash
   export PUBLIC_URL="https://your-domain.com"
   python web.py
   ```
4. To run locally in polling mode (for development / debugging):
   ```bash
   python bot.py
   ```

---

## 🔒 Bot Permissions in Telegram Groups & Channels

For the bot to replace admin media seamlessly, grant the bot **Administrator** rights with the following permissions:
- **Delete messages** (required to remove the original media after sending the captioned version)
- **Post messages** (in channels)
- **Send photos / videos / media**
