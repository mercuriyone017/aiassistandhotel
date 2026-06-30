import os
import json
import time
import sqlite3
import logging
from contextlib import contextmanager
from datetime import datetime

import httpx
from fastapi import FastAPI, Request, Response
from openai import OpenAI

from system_prompt import SYSTEM_PROMPT

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tojmahal-bot")

app = FastAPI()

# ===== ENVIRONMENT VARIABLES (Railway'da sozlanadi) =====
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "tojmahal_verify_2026")
PAGE_ACCESS_TOKEN = os.environ.get("PAGE_ACCESS_TOKEN")  # Instagram/Page access token
IG_BUSINESS_ACCOUNT_ID = os.environ.get("IG_BUSINESS_ACCOUNT_ID")  # Instagram Business Account ID
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
IG_API_VERSION = "v21.0"

openai_client = OpenAI(api_key=OPENAI_API_KEY)

DB_PATH = "conversations.db"


# ===== DATABASE =====
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                first_seen TEXT NOT NULL,
                last_message_at TEXT NOT NULL,
                follow_up_sent INTEGER DEFAULT 0
            )
        """)


def save_message(user_id: str, role: str, content: str):
    with get_db() as db:
        db.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, datetime.utcnow().isoformat())
        )
        db.execute("""
            INSERT INTO users (user_id, first_seen, last_message_at, follow_up_sent)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                last_message_at = excluded.last_message_at,
                follow_up_sent = CASE WHEN ? = 'user' THEN 0 ELSE follow_up_sent END
        """, (user_id, datetime.utcnow().isoformat(), datetime.utcnow().isoformat(), role))


def get_conversation_history(user_id: str, limit: int = 20):
    with get_db() as db:
        rows = db.execute(
            "SELECT role, content FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit)
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


# ===== OPENAI =====
def generate_ai_response(user_id: str, user_message: str) -> str:
    history = get_conversation_history(user_id)

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    response = openai_client.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0.7,
        max_tokens=400,
    )
    return response.choices[0].message.content.strip()


# ===== INSTAGRAM SEND =====
async def send_instagram_message(recipient_id: str, message_text: str):
    # 'me' o'rniga aniq Instagram Business Account ID ishlatamiz
    sender_object_id = IG_BUSINESS_ACCOUNT_ID if IG_BUSINESS_ACCOUNT_ID else "me"

    url = f"https://graph.facebook.com/{IG_API_VERSION}/{sender_object_id}/messages"
    params = {"access_token": PAGE_ACCESS_TOKEN}
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": message_text},
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(url, params=params, json=payload, timeout=15)
        if resp.status_code != 200:
            logger.error(f"Instagram send error: {resp.status_code} {resp.text}")
        else:
            logger.info(f"Message sent to {recipient_id}")
        return resp


# ===== WEBHOOK VERIFICATION (Meta talab qiladi) =====
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        logger.info("Webhook verified successfully")
        return Response(content=challenge, media_type="text/plain")
    return Response(content="Verification failed", status_code=403)


# ===== WEBHOOK MESSAGE HANDLER =====
@app.post("/webhook")
async def receive_webhook(request: Request):
    body = await request.json()
    logger.info(f"Incoming webhook: {json.dumps(body)}")

    if body.get("object") != "instagram":
        return Response(status_code=200)

    for entry in body.get("entry", []):
        for messaging_event in entry.get("messaging", []):
            sender_id = messaging_event.get("sender", {}).get("id")
            message = messaging_event.get("message", {})

            # Bot o'zi yuborgan xabarlarga javob bermasligi uchun (echo) filter
            if message.get("is_echo"):
                continue

            text = message.get("text")
            if not sender_id or not text:
                continue

            try:
                save_message(sender_id, "user", text)
                ai_reply = generate_ai_response(sender_id, text)
                save_message(sender_id, "assistant", ai_reply)
                await send_instagram_message(sender_id, ai_reply)
            except Exception as e:
                logger.exception(f"Error processing message from {sender_id}: {e}")

    return Response(status_code=200)


@app.get("/")
async def health_check():
    return {"status": "ok", "service": "Tojmahal AI Assistant"}


@app.on_event("startup")
async def startup_event():
    init_db()
    logger.info("Database initialized, bot started")
