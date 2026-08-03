"""Personal Telegram assistant with OpenAI, Gmail and group digests."""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import sqlite3
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Minsk"))
DB = Path("assistant.db")
openai_client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"])
EMAIL_SIGNATURE = """Best regards,

Mikhail Kuzmenkov
Founder, Swadock.com
+37544 7444040"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS emails (id INTEGER PRIMARY KEY AUTOINCREMENT, gmail_id TEXT UNIQUE,
          thread_id TEXT, sender TEXT, subject TEXT, body TEXT, received_at TEXT, seen INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS group_messages (chat_id INTEGER, chat_title TEXT, message_id INTEGER,
          author TEXT, text TEXT, created_at TEXT, PRIMARY KEY(chat_id, message_id));
        CREATE TABLE IF NOT EXISTS pending_replies (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
          gmail_id TEXT, thread_id TEXT, to_address TEXT, subject TEXT, body TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ADMIN_CHAT_ID)


def gmail_service():
    from google.oauth2.credentials import Credentials
    token = Path(os.getenv("GOOGLE_TOKEN_FILE", "token.json"))
    secret = os.getenv("GOOGLE_CLIENT_SECRET_FILE", "credentials.json")
    creds = Credentials.from_authorized_user_file(token, SCOPES) if token.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            creds = InstalledAppFlow.from_client_secrets_file(secret, SCOPES).run_local_server(
                host="127.0.0.1", port=int(os.getenv("GOOGLE_OAUTH_PORT", "8080")), open_browser=False)
        token.write_text(creds.to_json(), encoding="utf-8")
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def header(headers: list[dict[str, str]], name: str) -> str:
    return next((x["value"] for x in headers if x["name"].lower() == name.lower()), "")


def text_parts(payload: dict[str, Any]) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"] + "===").decode("utf-8", "replace")
    return "\n".join(text_parts(p) for p in payload.get("parts", []))


def fetch_email(service, gmail_id: str) -> dict[str, str]:
    raw = service.users().messages().get(userId="me", id=gmail_id, format="full").execute()
    headers = raw["payload"].get("headers", [])
    return {"gmail_id": gmail_id, "thread_id": raw["threadId"], "sender": header(headers, "From"),
            "to": header(headers, "Reply-To") or header(headers, "From"), "subject": header(headers, "Subject"),
            "body": text_parts(raw["payload"])[:20000], "received_at": header(headers, "Date")}


async def poll_gmail(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        service = await asyncio.to_thread(gmail_service)
        result = await asyncio.to_thread(lambda: service.users().messages().list(userId="me", labelIds=["INBOX"], maxResults=20).execute())
        first_sync = db().execute("SELECT value FROM app_state WHERE key='gmail_initial_sync'").fetchone() is None
        for item in reversed(result.get("messages", [])):
            exists = db().execute("SELECT id FROM emails WHERE gmail_id=?", (item["id"],)).fetchone()
            if exists:
                continue
            mail = await asyncio.to_thread(fetch_email, service, item["id"])
            with db() as c:
                c.execute("INSERT INTO emails(gmail_id,thread_id,sender,subject,body,received_at,seen) VALUES(?,?,?,?,?,?,0)",
                          (mail["gmail_id"], mail["thread_id"], mail["sender"], mail["subject"], mail["body"], mail["received_at"]))
                local_id = c.execute("SELECT id FROM emails WHERE gmail_id=?", (item["id"],)).fetchone()[0]
            if not first_sync:
                await context.bot.send_message(ADMIN_CHAT_ID, f"✉️ Новое письмо #{local_id}\nОт: {mail['sender']}\nТема: {mail['subject']}",
                  reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Показать суть", callback_data=f"email:{local_id}")]]))
        if first_sync:
            with db() as c:
                c.execute("INSERT OR REPLACE INTO app_state(key,value) VALUES('gmail_initial_sync',?)", (datetime.now(TZ).isoformat(),))
            log.info("Initial Gmail sync completed without alerts")
    except Exception:
        log.exception("Gmail polling failed")


async def ai(prompt: str, instruction: str) -> str:
    response = await openai_client.responses.create(model=os.getenv("OPENAI_CHAT_MODEL", "gpt-4.1-mini"),
        instructions=instruction, input=prompt)
    return response.output_text.strip()


async def show_email(chat_id: int, email_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    row = db().execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    if not row:
        await context.bot.send_message(chat_id, "Письмо не найдено.")
        return
    summary = await ai(f"От: {row['sender']}\nТема: {row['subject']}\nТекст:\n{row['body']}",
        "Сделай краткую русскую выжимку письма: суть, важные факты, требуемые действия. Не выдумывай.")
    await context.bot.send_message(chat_id, f"✉️ #{email_id}: {row['subject']}\n\n{summary}")


async def inbox(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update): return
    rows = db().execute("SELECT id,sender,subject FROM emails ORDER BY id DESC LIMIT 10").fetchall()
    text = "Последние письма:\n" + "\n".join(f"#{r['id']} — {r['subject']} ({r['sender']})" for r in rows) if rows else "Пока писем нет."
    await update.effective_message.reply_text(text)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_admin(update):
        await update.effective_message.reply_text("Готов. Напишите или отправьте голосовое сообщение. Gmail: /inbox, /email <ID>, /reply <ID>. Группы: /summary.")
    else:
        await update.effective_message.reply_text("Этот бот — личный ассистент владельца.")


async def email_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /email <ID>"); return
    await show_email(update.effective_chat.id, int(context.args[0]), context)


async def make_draft(chat_id: int, email_id: int, dictated: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    email = db().execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    if not email:
        await context.bot.send_message(chat_id, "Письмо не найдено."); return
    draft = await ai(f"Исходное письмо:\n{email['body']}\n\nМой черновой ответ:\n{dictated}",
        "Отредактируй ответ на русском: сохрани смысл, сделай ясным, вежливым и деловым. Верни только текст письма без темы, подписи и пояснений.")
    # Keep the signature deterministic: the model never edits or accidentally omits it.
    draft = f"{draft.rstrip()}\n\n{EMAIL_SIGNATURE}"
    with db() as c:
        c.execute("INSERT INTO pending_replies(chat_id,gmail_id,thread_id,to_address,subject,body,created_at) VALUES(?,?,?,?,?,?,?)",
          (chat_id, email["gmail_id"], email["thread_id"], email["sender"], email["subject"], draft, datetime.now(TZ).isoformat()))
        pending_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    await context.bot.send_message(chat_id, f"Черновик ответа:\n\n{draft}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Отправить письмо", callback_data=f"send:{pending_id}"), InlineKeyboardButton("Отмена", callback_data=f"cancel:{pending_id}")]]))


async def reply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /reply <ID> <текст>, либо /reply <ID> и затем голос."); return
    email_id, text = int(context.args[0]), " ".join(context.args[1:])
    if not text:
        context.user_data["reply_email_id"] = email_id
        await update.effective_message.reply_text("Продиктуйте или напишите текст ответа."); return
    await make_draft(update.effective_chat.id, email_id, text, context)


async def voice_or_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or update.effective_chat.type != ChatType.PRIVATE: return
    message = update.effective_message
    if message.voice:
        tg_file = await message.voice.get_file()
        path = Path("work") / f"voice-{message.message_id}.ogg"; path.parent.mkdir(exist_ok=True)
        await tg_file.download_to_drive(path)
        with path.open("rb") as audio:
            transcription = await openai_client.audio.transcriptions.create(model=os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe"), file=audio, language="ru")
        text = transcription.text
    else:
        text = message.text or ""
    if email_id := context.user_data.pop("reply_email_id", None):
        await make_draft(message.chat_id, email_id, text, context); return
    await message.reply_text(await ai(text, "Ты полезный личный ассистент. Отвечай по-русски кратко и по делу."))


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query; await query.answer()
    if not is_admin(update): return
    kind, ident = query.data.split(":", 1)
    if kind == "email":
        await show_email(query.message.chat_id, int(ident), context)
    elif kind == "cancel":
        with db() as c: c.execute("DELETE FROM pending_replies WHERE id=? AND chat_id=?", (ident, query.message.chat_id))
        await query.edit_message_reply_markup(None); await query.message.reply_text("Черновик отменён.")
    elif kind == "send":
        row = db().execute("SELECT * FROM pending_replies WHERE id=? AND chat_id=?", (ident, query.message.chat_id)).fetchone()
        if not row: await query.message.reply_text("Черновик уже недоступен."); return
        def send():
            service = gmail_service(); msg = MIMEText(row["body"], "plain", "utf-8")
            msg["To"], msg["Subject"], msg["In-Reply-To"], msg["References"] = row["to_address"], f"Re: {row['subject']}", row["gmail_id"], row["gmail_id"]
            return service.users().messages().send(userId="me", body={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode(), "threadId": row["thread_id"]}).execute()
        await asyncio.to_thread(send)
        with db() as c: c.execute("DELETE FROM pending_replies WHERE id=?", (ident,))
        await query.edit_message_reply_markup(None); await query.message.reply_text("✅ Письмо отправлено.")


async def capture_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    m = update.effective_message
    if not m or not m.text or m.from_user and m.from_user.is_bot: return
    with db() as c: c.execute("INSERT OR IGNORE INTO group_messages VALUES(?,?,?,?,?,?)", (m.chat_id, m.chat.title or str(m.chat_id), m.message_id, m.from_user.full_name, m.text, datetime.now(TZ).isoformat()))


async def group_summary(chat_id: int, title: str, context: ContextTypes.DEFAULT_TYPE) -> str:
    today = datetime.now(TZ).date().isoformat()
    rows = db().execute("SELECT author,text FROM group_messages WHERE chat_id=? AND created_at LIKE ? ORDER BY message_id", (chat_id, today + "%")).fetchall()
    if not rows: return f"{title}: сегодня нет доступных сообщений."
    source = "\n".join(f"{r['author']}: {r['text']}" for r in rows)[-30000:]
    result = await ai(source, "Составь очень краткую русскую сводку переписки: темы, решения, задачи и ответственные. Не раскрывай лишние личные детали.")
    return f"📌 {title}\n{result}"


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.effective_message.reply_text(await group_summary(update.effective_chat.id, update.effective_chat.title or "Группа", context)); return
    if not is_admin(update): return
    query = " ".join(context.args).lower()
    rows = db().execute("SELECT DISTINCT chat_id,chat_title FROM group_messages").fetchall()
    chosen = next((r for r in rows if query and query in r["chat_title"].lower()), None)
    await update.effective_message.reply_text(await group_summary(chosen["chat_id"], chosen["chat_title"], context) if chosen else "Укажите часть названия группы: /summary <название>.")


async def daily_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db().execute("SELECT DISTINCT chat_id,chat_title FROM group_messages").fetchall()
    if not rows: return
    digests = [await group_summary(r["chat_id"], r["chat_title"], context) for r in rows]
    await context.bot.send_message(ADMIN_CHAT_ID, "🌙 Итоги дня\n\n" + "\n\n".join(digests))


def main() -> None:
    init_db()
    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", start)); app.add_handler(CommandHandler("inbox", inbox)); app.add_handler(CommandHandler("email", email_command)); app.add_handler(CommandHandler("reply", reply_command)); app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CallbackQueryHandler(buttons)); app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, capture_group)); app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.TEXT | filters.VOICE) & ~filters.COMMAND, voice_or_text))
    app.job_queue.run_repeating(poll_gmail, interval=int(os.getenv("GMAIL_POLL_SECONDS", "60")), first=5, name="gmail")
    app.job_queue.run_daily(daily_digest, time=datetime.strptime("21:00", "%H:%M").time().replace(tzinfo=TZ), name="daily_digest")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
