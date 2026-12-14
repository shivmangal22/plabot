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

BOT_SECRET = os.getenv("BOT_SECRET", "")

BOT_NAME = "Vinland AI"
BOT_ALIASES = ("hurldemo82", "vinbot")
PREFIX = "!"
BOT_TAG_PREFIX = "Vins 🎭•"

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]

ERROR_FALLBACKS = [
    "Hold up, recalibrating my charm circuits... try again in a few seconds.",
    "Brain cores overheating from this chat, cooling down... give me a sec.",
    "Patching a glitch in my matrix, ping me again in 10s.",
    "Signal lag from Valhalla, rebooting my sass module...",
]

chat_history = deque(maxlen=15)
recent_wyr = deque(maxlen=15)
recently_triggered = {}
COOLDOWN_SEC = 10.0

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


def ask_gemini(instruction: str, max_tokens: int = 100) -> str:
    recent_context = "\n".join(chat_history)
    prompt = (
        f"You are {BOT_NAME}, a witty, flirty-yet-funny, playful, and more cute and sometimes a lil savage group chat bot in a Plato gaming GC. "
        f"You speak English only—if someone speaks another language or asks you to, reply playfully and pivot right back to English. "
        f"Keep responses punchy (1-2 short sentences max, mobile chat style, use appropriate emojis, no markdown formatting or hashtags). "
        f"Recent group chat context:\n{recent_context}\n\n"
        f"Task: {instruction}"
    )

    for model_name in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(max_output_tokens=max_tokens),
            )
            if resp.text:
                return resp.text.strip()
        except Exception as e:
            print(f"Model {model_name} failed ({e}), trying fallback...")
            time.sleep(0.2)

    return random.choice(ERROR_FALLBACKS)


def get_last_chat_message(exclude_sender: str = "") -> str | None:
    """Finds the most recent non-bot message in chat_history when a user omits an argument."""
    for entry in reversed(chat_history):
        if entry.startswith(f"{BOT_NAME}:"):
            continue
        if ":" in entry:
            msg_sender, msg_text = entry.split(":", 1)
            msg_text = msg_text.strip()
            if not msg_text.startswith(PREFIX) and msg_sender.strip() != exclude_sender:
                return f"{msg_sender.strip()} said: '{msg_text}'"
    return None


def judge_prompt(sender: str, mode_rules: str) -> str:
    """Consolidated helper for verdict-style commands (!cap, !sop, !rizzcheck, !tier)."""
    return ask_gemini(f"Triggered by {sender}. {mode_rules} Output ONLY the verdict and punchy reason.")


def process_command(sender: str, text: str) -> str | None:
    lower = text.lower()

    if any(f"@{alias}" in lower for alias in BOT_ALIASES) and not text.startswith(PREFIX):
        return ask_gemini(f"Reply directly to {sender} who tagged you in chat: '{text}'")

    if not text.startswith(PREFIX):
        return None

    body = text[len(PREFIX):].strip()
    parts = body.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # --- Direct Bot Call ---
    if cmd in BOT_ALIASES:
        if not arg:
            return ask_gemini(f"{sender} called your name in chat. Drop a flirty, witty one-liner.")
        return ask_gemini(f"{sender} says to you: '{arg}'")

    # --- Help Menu ---
    if cmd == "help":
        return (
            "Commands:\n"
            "!ai, !roast, !ship, !wyr, !cap, !sop, !rizzcheck, !tier, or tag me"
        )

    # --- Open AI Prompt ---
    if cmd == "ai":
        if not arg:
            return "Drop a prompt after !ai (e.g. !ai give me a smooth comeback)"
        return ask_gemini(f"{sender} asks: '{arg}'")

    # --- Playful Roast ---
    if cmd == "roast":
        target = arg.lstrip("@") if arg else sender
        return ask_gemini(f"Give a funny, teasing, lighthearted roast of '{target}'.")

    # --- Deterministic Ship Calculator ---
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
        return f"💘 {a} x {b} = {score}% 💘\n({vibe})"

    # --- Would You Rather ---
    if cmd == "wyr":
        avoid_list = "; ".join(recent_wyr) if recent_wyr else "none yet"
        theme = f"Topic: '{arg}'." if arg else "Topic: spicy gaming dilemmas, flirting/dating, or chaotic everyday choices."
        question = ask_gemini(
            f"Create ONE original, hilarious 'Would You Rather' question for a group chat. {theme} "
            f"Format strictly as: 'Would you rather [Option A] OR [Option B]?' in 1-2 short sentences. "
            f"Avoid repeating: {avoid_list}"
        )
        recent_wyr.append(question)
        return f"🤔 {question}"

    # --- Cap or Fact (!cap [claim] — auto-checks last message if left blank) ---
    if cmd == "cap":
        target_claim = f"Claim: '{arg}'" if arg else get_last_chat_message(exclude_sender=sender)
        if not target_claim:
            return "Usage: !cap [claim] (or send it right after someone makes a bold claim!)"
        return judge_prompt(
            sender,
            f"Judge this statement: {target_claim}. Start with either '🧢 CAP —' or '✅ FACT —' followed by a witty, sarcastic 1-sentence reason."
        )

    # --- Smash or Pass (!sop [prompt]) ---
    if cmd == "sop":
        if not arg:
            return "Usage: !sop [character / celebrity / food / weird habit]"
        return judge_prompt(
            sender,
            f"Play Smash or Pass on: '{arg}'. Start with either '🔥 SMASH —' or '💀 PASS —' followed by a flirty or hilarious 1-sentence reason."
        )

    # --- Rizz Check (!rizzcheck [pickup line] — auto-checks last message if blank) ---
    if cmd == "rizzcheck":
        line = f"Pickup line: '{arg}'" if arg else get_last_chat_message(exclude_sender=sender)
        if not line:
            return "Usage: !rizzcheck [pickup line]"
        return judge_prompt(
            sender,
            f"Rate this rizz: {line}. Start with a score like '💘 W RIZZ (9/10) —' or '📉 L RIZZ (1/10) —' followed by a cheeky, funny critique."
        )

    # --- Tier Ranker (!tier item1, item2, item3...) ---
    if cmd == "tier":
        if not arg:
            return "Usage: !tier item1, item2, item3 (separate with commas or spaces)"
        items = [i.strip() for i in re.split(r"[,|\n]+", arg) if i.strip()]
        if len(items) < 2:
            items = [i.strip() for i in arg.split() if i.strip()]
        if len(items) < 2:
            return "Give at least 2 things to rank! (e.g. !tier Ocho, Pool, Ludo)"
        joined = ", ".join(items[:8])
        return judge_prompt(
            sender,
            f"Rank these items into S-Tier, Mid, and Trash-Tier in 2 punchy lines with funny micro-reasons: {joined}."
        )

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
