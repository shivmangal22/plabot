import os
import random
import re
import time
from collections import deque
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from google import genai
from google.genai import types

app = FastAPI()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# Optional shared secret so random internet traffic can't spam your Gemini key
BOT_SECRET = os.getenv("BOT_SECRET", "")

BOT_NAME = "Vinlander"
BOT_ALIASES = ("vinlander", "vins")
PREFIX = "!"
BOT_TAG_PREFIX = "AI •"

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]

ERROR_FALLBACKS = [
    "Hold up, recalibrating my circuits... try again in a few seconds.",
    "Brain cores overheating from this chat, cooling down... give me a sec.",
    "Patching a glitch in my matrix, ping me again in 10s.",
    "Signal lag from Valhalla, rebooting my sass module...",
]

chat_history = deque(maxlen=15)
recently_triggered = {}
COOLDOWN_SEC = 10.0

# Active host lock: prevents duplicate replies if two phones accidentally run at once
active_host = {"device_id": None, "last_seen": 0.0}
HOST_TIMEOUT_SEC = 12.0


class ChatEvent(BaseModel):
    device_id: str
    sender: str
    text: str
    is_trigger: bool = False


def is_on_cooldown(text: str) -> bool:
    now = time.time()
    for k in [k for k, ts in recently_triggered.items() if now - ts > COOLDOWN_SEC]:
        del recently_triggered[k]

    key = text.lower().strip()
    if key in recently_triggered:
        return True
    recently_triggered[key] = now
    return False


def ask_gemini(instruction: str) -> str:
    recent_context = "\n".join(chat_history)
    prompt = (
        f"You are {BOT_NAME}, a witty, flirty-yet-savage group chat bot in a Plato gaming GC. "
        f"You speak English only, if a user speaks other language or asks you to speak, reply them naturally and back to english. "
        f"Keep responses punchy (1-2 short sentences max, mobile chat style, no markdown or hashtags). "
        f"Recent group chat context:\n{recent_context}\n\n"
        f"Task: {instruction}"
    )

    for model_name in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(max_output_tokens=90),
            )
            if resp.text:
                return resp.text.strip()
        except Exception as e:
            print(f"Model {model_name} failed ({e}), trying fallback...")
            time.sleep(0.2)

    return random.choice(ERROR_FALLBACKS)


def process_command(sender: str, text: str) -> str | None:
    lower = text.lower()

    if any(f"@{alias}" in lower for alias in BOT_ALIASES) and not text.startswith(PREFIX):
        return ask_gemini(f"Reply directly to {sender} who tagged you: '{text}'")

    if not text.startswith(PREFIX):
        return None

    body = text[len(PREFIX):].strip()
    parts = body.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in BOT_ALIASES:
        if not arg:
            return ask_gemini(f"{sender} called your name in chat. Give a witty one-liner.")
        return ask_gemini(f"{sender} says to you: '{arg}'")

    if cmd == "help":
        return "Commands:\n!help, !ai [prompt], !roast [@user], !ship [@a] [@b], or @Vyomik"

    if cmd == "ai":
        if not arg:
            return "Ask something after !ai (e.g. !ai give me a bowling tip)"
        return ask_gemini(f"{sender} asks: '{arg}'")

    if cmd == "roast":
        target = arg.lstrip("@") if arg else sender
        return ask_gemini(f"Give a funny, lighthearted roast of '{target}' based on the chat vibe.")

    if cmd == "ship":
        names = [n.lstrip("@") for n in re.split(r"\s+", arg) if n]
        if len(names) < 2:
            return "Usage: !ship @user1 @user2"
        a, b = names[0], names[1]
        pair_key = "".join(sorted([a.lower(), b.lower()]))
        score = sum(ord(c) * (i + 1) for i, c in enumerate(pair_key)) % 101
        vibe = (
            "Soulmates 💍" if score > 80
            else "Chaotic duo 🔥" if score > 45
            else "Pure disaster 💀"
        )
        return f"💘 {a} x {b} = {score}% \n({vibe})"

    return None


@app.get("/")
def health():
    return {"status": "online", "bot": BOT_NAME, "active_host": active_host["device_id"]}


@app.post("/event")
def handle_event(event: ChatEvent, x_bot_secret: str = Header(default="")):
    if BOT_SECRET and x_bot_secret != BOT_SECRET:
        raise HTTPException(status_code=401, detail="Invalid secret")

    now = time.time()
    if (
        active_host["device_id"] is None
        or active_host["device_id"] == event.device_id
        or (now - active_host["last_seen"]) > HOST_TIMEOUT_SEC
    ):
        active_host["device_id"] = event.device_id
        active_host["last_seen"] = now
    else:
        return {"reply": None, "status": "standby"}

    chat_history.append(f"{event.sender}: {event.text}")

    if not event.is_trigger:
        return {"reply": None, "status": "logged"}

    if is_on_cooldown(event.text):
        return {"reply": None, "status": "cooldown"}

    raw_reply = process_command(event.sender, event.text)
    if not raw_reply:
        return {"reply": None, "status": "ignored"}

    final_reply = f"{BOT_TAG_PREFIX} {raw_reply}"
    chat_history.append(f"{BOT_NAME}: {raw_reply}")
    return {"reply": final_reply, "status": "ok"}
