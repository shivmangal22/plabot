import json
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
# Set a strong secret in Render Environment Variables for claiming admin in private chat
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "vins_master_999")

BOT_NAME = "Vinland AI"
BOT_ALIASES = ("hurldemo82", "vins")
PREFIX = "!"
BOT_TAG_PREFIX = "Vins •"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]

STATE_FILE = "bot_state.json"
SEVEN_DAYS_SEC = 7 * 24 * 60 * 60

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


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "admins": ["S_a_n_g_e_e","_s_a_n_g_e_e","___pspspsps_","Aashura","AvtrBoy","Dheerajj___","doricure","nyxaro","OG_Luis","Rith_0013","yashtachi","fudgemad50","Gyattin","hedyra","MedBrain","Qlara","Malloc"],      # Pre-seed owner and self
        "whitelist": ["S_a_n_g_e_e","_s_a_n_g_e_e","___pspspsps_","Aashura","AvtrBoy","Dheerajj___","doricure","nyxaro","OG_Luis","Rith_0013","yashtachi","fudgemad50","Gyattin","hedyra","MedBrain","Qlara","Malloc"],   # Protected from auto-kick
        "last_seen": {},           # { "Username": unix_timestamp }
        "msg_counts": {},          # { "Username": total_messages }
    }


def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print("State save error:", e)


state = load_state()


class ChatEvent(BaseModel):
    device_id: str
    sender: str
    text: str
    is_trigger: bool = False


def is_admin(username: str) -> bool:
    return any(a.lower() == username.lower() for a in state["admins"])


def record_activity(sender: str):
    if not sender or sender == "Member":
        return
    now = time.time()
    # Case-insensitive key lookup so "Caelor" and "caelor" don't duplicate
    existing_key = next((k for k in state["last_seen"] if k.lower() == sender.lower()), sender)
    if existing_key != sender:
        state["last_seen"][sender] = state["last_seen"].pop(existing_key)
        state["msg_counts"][sender] = state["msg_counts"].pop(existing_key, 0)

    state["last_seen"][sender] = now
    state["msg_counts"][sender] = state["msg_counts"].get(sender, 0) + 1
    save_state()


def get_inactive_users(days: float = 7.0) -> list[tuple[str, float]]:
    cutoff = time.time() - (days * 86400)
    protected = {u.lower() for u in state["admins"]} | {u.lower() for u in state["whitelist"]}
    inactive = []
    for user, last_ts in state["last_seen"].items():
        if user.lower() in protected:
            continue
        if last_ts < cutoff:
            days_ago = round((time.time() - last_ts) / 86400, 1)
            inactive.append((user, days_ago))
    inactive.sort(key=lambda x: x[1], reverse=True)
    return inactive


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
        f"You are {BOT_NAME}, a witty, flirty-yet-funny, playful, cute, and slightly savage group chat bot in a Plato gaming GC. "
        f"You speak English only—if someone speaks another language or asks you to, reply playfully and pivot right back to English. "
        f"Keep responses punchy (1-2 short sentences max, mobile chat style, with proper emojis, no markdown formatting or hashtags). "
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
    return ask_gemini(f"Triggered by {sender}. {mode_rules} Output ONLY the verdict and punchy reason.")


def process_command(sender: str, text: str) -> tuple[str | None, dict | None]:
    """Returns (reply_text, optional_device_action)."""
    lower = text.lower()

    if any(f"@{alias}" in lower for alias in BOT_ALIASES) and not text.startswith(PREFIX):
        return ask_gemini(f"Reply directly to {sender} who tagged you in chat: '{text}'"), None

    if not text.startswith(PREFIX):
        return None, None

    body = text[len(PREFIX):].strip()
    parts = body.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # --- Secret Admin Registration (Run this in a private chat/DM with the bot account) ---
    if cmd == "auth":
        if not arg:
            return None, None
        sub = arg.split()
        secret_try = sub[0]
        if secret_try != ADMIN_SECRET:
            return None, None  # Silently ignore wrong codes so nobody guesses it
        target_user = sub[1].lstrip("@") if len(sub) > 1 else sender
        if not is_admin(target_user):
            state["admins"].append(target_user)
            save_state()
        return f"🔐 {target_user} verified as Bot Admin.", None

    # --- Admin-Only Commands ---
    if cmd == "admins":
        # if not is_admin(sender):
        #     return "Nice try cutie, only admins can peek at the VIP list.", None
        return f"👑 Admins: {', '.join(state['admins'])}", None

    if cmd == "whitelist":
        if not is_admin(sender):
            return "Admins only for whitelist changes.", None
        if not arg:
            return f"🛡️ Whitelisted: {', '.join(state['whitelist'])}", None
        target = arg.lstrip("@").strip()
        if any(u.lower() == target.lower() for u in state["whitelist"]):
            state["whitelist"] = [u for u in state["whitelist"] if u.lower() != target.lower()]
            save_state()
            return f"Removed {target} from whitelist.", None
        state["whitelist"].append(target)
        save_state()
        return f"🛡️ Protected {target} from inactive kicks.", None

    if cmd == "inactive":
        if not is_admin(sender):
            return "Only admins can run the weekly inactivity audit.", None
        days = float(arg) if arg.replace(".", "", 1).isdigit() else 7.0
        inactive = get_inactive_users(days=days)
        if not inactive:
            return f"✨ Everyone tracked has talked within the last {int(days)} days!", None
        preview = ", ".join(f"{u} ({d}d)" for u, d in inactive[:10])
        return f"💤 Inactive >{int(days)}d ({len(inactive)}): {preview}", None

    if cmd == "kickinactive":
        if not is_admin(sender):
            return "Only admins can swing the ban hammer.", None
        days = float(arg) if arg.replace(".", "", 1).isdigit() else 7.0
        inactive = get_inactive_users(days=days)
        if not inactive:
            return f"Nobody to kick—everyone was active in the last {int(days)} days!", None
        targets = [u for u, _ in inactive[:5]]  # Kick in batches of 5 to keep UI fast & safe
        return (
            f"🧹 Kicking {len(targets)} inactive member(s): {', '.join(targets)}",
            {"type": "kick", "targets": targets},
        )

    if cmd == "kick":
        if not is_admin(sender):
            return "Only admins can kick members.", None
        target = arg.lstrip("@").strip()
        if not target:
            return "Usage: !kick @username", None
        return f"👋 Removing {target} from the GC...", {"type": "kick", "targets": [target]}

    # --- Public Fun Commands ---
    if cmd in BOT_ALIASES:
        if not arg:
            return ask_gemini(f"{sender} called your name in chat. Drop a flirty, witty one-liner."), None
        return ask_gemini(f"{sender} says to you: '{arg}'"), None

    if cmd == "help":
        return (
            "Commands:\n"
            "!ai, !roast, !ship, !wyr, !cap, !sop, !rizzcheck, !tier, !admins, or tag me"
        ), None

    if cmd == "ai":
        if not arg:
            return "Drop a prompt after !ai (e.g. !ai give me a smooth comeback)", None
        return ask_gemini(f"{sender} asks: '{arg}'"), None

    if cmd == "roast":
        target = arg.lstrip("@") if arg else sender
        return ask_gemini(f"Give a funny, teasing, lighthearted roast of '{target}' using the recent chat vibe."), None

    if cmd == "ship":
        names = [n.lstrip("@") for n in re.split(r"\s+", arg) if n]
        if len(names) < 2:
            return "Usage: !ship @user1 @user2", None
        a, b = names[0], names[1]
        pair_key = "".join(sorted([a.lower(), b.lower()]))
        score = sum(ord(c) * (i + 1) for i, c in enumerate(pair_key)) % 101
        vibe = "Soulmates 💍" if score > 80 else "Chaotic duo 🔥" if score > 45 else "Pure disaster 💀"
        return f"💘 {a} x {b} = {score}%\n({vibe})", None

    if cmd == "wyr":
        avoid_list = "; ".join(recent_wyr) if recent_wyr else "none yet"
        theme = f"Topic: '{arg}'." if arg else "Topic: spicy gaming dilemmas, flirting/dating, or chaotic everyday choices."
        question = ask_gemini(
            f"Create ONE original, hilarious 'Would You Rather' question for a group chat. {theme} "
            f"Format strictly as: 'Would you rather [Option A] OR [Option B]?' in 1-2 short sentences. "
            f"Avoid repeating: {avoid_list}"
        )
        recent_wyr.append(question)
        return f"🤔 {question}", None

    if cmd == "cap":
        target_claim = f"Claim: '{arg}'" if arg else get_last_chat_message(exclude_sender=sender)
        if not target_claim:
            return "Usage: !cap [claim] (or send it right after someone makes a bold claim!)", None
        return judge_prompt(
            sender,
            f"Judge this statement: {target_claim}. Start with either '🧢 CAP —' or '✅ FACT —' followed by a witty, sarcastic 1-sentence reason."
        ), None

    if cmd == "sop":
        if not arg:
            return "Usage: !sop [character / celebrity / food / weird habit]", None
        return judge_prompt(
            sender,
            f"Play Smash or Pass on: '{arg}'. Start with either '🔥 SMASH —' or '💀 PASS —' followed by a flirty or hilarious 1-sentence reason."
        ), None

    if cmd == "rizzcheck":
        line = f"Pickup line: '{arg}'" if arg else get_last_chat_message(exclude_sender=sender)
        if not line:
            return "Usage: !rizzcheck [pickup line]", None
        return judge_prompt(
            sender,
            f"Rate this rizz: {line}. Start with a score like '💘 W RIZZ (9/10) —' or '📉 L RIZZ (1/10) —' followed by a cheeky, funny critique."
        ), None

    if cmd == "tier":
        if not arg:
            return "Usage: !tier item1, item2, item3 (separate with commas or spaces)", None
        items = [i.strip() for i in re.split(r"[,|\n]+", arg) if i.strip()]
        if len(items) < 2:
            items = [i.strip() for i in arg.split() if i.strip()]
        if len(items) < 2:
            return "Give at least 2 things to rank! (e.g. !tier Ocho, Pool, Ludo)", None
        joined = ", ".join(items[:8])
        return judge_prompt(
            sender,
            f"Rank these items into S-Tier, Mid, and Trash-Tier in 2 punchy lines with funny micro-reasons: {joined}."
        ), None

    return None, None


@app.get("/")
def health():
    return {
        "status": "online",
        "bot": BOT_NAME,
        "active_host": active_host["device_id"],
        "tracked_members": len(state["last_seen"]),
    }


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
        return {"reply": None, "action": None, "status": "standby"}

    # Log every message timestamp so weekly inactivity tracking stays accurate
    record_activity(event.sender)
    chat_history.append(f"{event.sender}: {event.text}")

    if not event.is_trigger:
        return {"reply": None, "action": None, "status": "logged"}

    if is_on_cooldown(event.text):
        return {"reply": None, "action": None, "status": "cooldown"}

    raw_reply, action = process_command(event.sender, event.text)
    if not raw_reply and not action:
        return {"reply": None, "action": None, "status": "ignored"}

    final_reply = f"{BOT_TAG_PREFIX} {raw_reply}" if raw_reply else None
    if raw_reply:
        chat_history.append(f"{BOT_NAME}: {raw_reply}")

    return {"reply": final_reply, "action": action, "status": "ok"}
