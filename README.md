# Telegram assistant: ChatGPT + Gmail

Telegram bot that understands text and voice messages, answers with OpenAI, reports new Gmail messages, drafts and sends Gmail replies after confirmation, and creates daily summaries for Telegram groups it can read.

## Before first run

1. Create a bot in Telegram through **@BotFather** and copy its token.
2. Get your numeric Telegram ID (for example from **@userinfobot**). It is the only account authorised to access Gmail and receive group digests.
3. In [Google Cloud Console](https://console.cloud.google.com/): create a project, enable **Gmail API**, configure the OAuth consent screen, create an **OAuth client ID → Desktop app**, then download it as `credentials.json` into this folder.
4. Copy `.env.example` to `.env` and fill in the three values.
5. Create and activate a virtual environment, install dependencies, then run the bot:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python bot.py
```

Before starting the bot, authorise Gmail once with `python authorize_gmail.py`. It creates `token.json`. Do not send this file, `credentials.json`, or `.env` to anyone.

### Headless Unix host

The recommended approach is to authorise on your trusted desktop computer first, using the **same** `credentials.json`, then copy only the generated token to the host over SSH:

```bash
# on your desktop, in the project directory
python authorize_gmail.py

# copy it to the service account directory on the host, with restricted permissions
scp token.json botuser@your-host:/opt/telegram-assistant/token.json
ssh botuser@your-host 'chmod 600 /opt/telegram-assistant/token.json'
```

Alternatively, create an SSH tunnel before authorisation and run it on the host. In terminal A on your desktop:

```bash
ssh -L 8080:127.0.0.1:8080 botuser@your-host
```

In terminal B (inside that SSH session), run `python authorize_gmail.py`; it prints a Google URL. Open that URL in your **desktop** browser. The `localhost:8080` callback passes through the SSH tunnel to the server, which writes `token.json`. Keep the tunnel and server command open until the browser says the authorisation succeeded.

Do not use the obsolete copy-paste/OOB OAuth flow. A desktop OAuth client and loopback callback are required here.

## Usage

In a private chat:

- Send text or a voice message — it is transcribed and handled by ChatGPT.
- `/inbox` — last 10 inbox messages, each with a stable ID.
- `/email <ID>` — concise summary of a message, e.g. `/email 18`.
- `/reply <ID> <text>` — create a polished reply draft. You can also run `/reply <ID>` and send the reply as a voice message. Press **Send email** only after checking the draft.
- `/summary <group name>` — summary of today’s messages in a known group (partial title is accepted).

In a group:

- `/summary` — summary of today’s visible messages in that group.
- The bot sends the day’s summaries to `ADMIN_CHAT_ID` at 21:00 in `TIMEZONE`.

## Telegram group setup

Add the bot to a group. To summarise ordinary group messages, disable **Privacy Mode** for it in BotFather (`/setprivacy`) or make it an administrator. Telegram otherwise sends it only commands and mentions. The bot never publishes the group summary back into a group unless asked with `/summary`.

## Gmail delivery mode

The included implementation polls Gmail every minute, so it works on a laptop or a basic VPS. Gmail’s server push mode uses Google Cloud Pub/Sub and a public endpoint; add it later if near-real-time delivery and lower polling are needed. Gmail watches must be renewed at least every seven days according to Google’s documentation.

## Privacy and security

- Only `ADMIN_CHAT_ID` can access Gmail, approve email sends, or get private digests.
- Group messages and email metadata/body cache live in local `assistant.db`; encrypt the disk and back it up only if appropriate.
- Email is sent only after the inline confirmation button is pressed. Buttons expire after use.
- This is a personal assistant; ensure all group participants are informed that messages may be summarised and processed by OpenAI.
