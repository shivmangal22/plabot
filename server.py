import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from pymongo import MongoClient, UpdateOne
from google import genai
from google.genai import types

app = FastAPI()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

BOT_SECRET = os.getenv("BOT_SECRET", "")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "")
MONGO_URI = os.getenv("MONGO_URI", "")

BOT_NAME = "Vinland AI"
BOT_ALIASES = ("vinlandbot", "vinland ai", "vins")
PREFIX = "!"
BOT_TAG_PREFIX = "VinAI •"
GEMINI_MODELS = ["gemini-2.5-flash-lite", "gemini-2.5-flash"]

# Plato UI limits per message bubble
MAX_MSG_CHARS = 245
MAX_LINE_BREAKS = 3
MAX_PAGINATED_PARTS = 6

IST = timezone(timedelta(hours=5, minutes=30))
FLUSH_INTERVAL_SEC = 60.0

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

# --- MongoDB Setup ---
mongo_client = MongoClient(MONGO_URI) if MONGO_URI else None
db = mongo_client["vinland_bot"] if mongo_client is not None else None
config_col = db["config"] if db is not None else None
members_col = db["members"] if db is not None else None

DEFAULT_ADMINS = ["S_a_n_g_e_e", "Malloc", "VinlandBot"]

# --- In-Memory Write Buffer ---
buffer_lock = threading.Lock()
pending_updates: dict[str, dict] = {}
last_flush_ts = time.time()
last_sync_request_ts = 0.0


def paginate_reply(raw_text: str) -> list[str]:
    """
    Splits any reply into chunks so each bubble strictly obeys:
    - Total length (including 'VinAI • ' prefix and ' (n/total)' tag) <= 200 chars
    - At most 3 line breaks ('\\n') per bubble
    """
    if not raw_text:
        return []

    prefix = f"{BOT_TAG_PREFIX} "
    # Reserve space for prefix + worst-case suffix like " (6/6)" (6 chars)
    single_limit = MAX_MSG_CHARS - len(prefix)
    multi_limit = MAX_MSG_CHARS - len(prefix) - 7

    cleaned = raw_text.strip()
    if len(cleaned) <= single_limit and cleaned.count("\n") <= MAX_LINE_BREAKS:
        return [f"{prefix}{cleaned}"]

    # Tokenize into lines, then split overly long lines at comma/space boundaries
    units: list[tuple[str, bool]] = []  # (text_piece, had_newline_before)
    lines = cleaned.split("\n")
    for line_idx, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        first_in_line = line_idx > 0
        while len(line) > multi_limit:
            cut = line.rfind(", ", 0, multi_limit)
            if cut != -1:
                cut += 1  # Keep comma with left chunk
            else:
                cut = line.rfind(" ", 0, multi_limit)
            if cut <= 0:
                cut = multi_limit
            units.append((line[:cut].strip(), first_in_line))
            line = line[cut:].strip()
            first_in_line = False
        if line:
            units.append((line, first_in_line))

    chunks: list[str] = []
    cur_text = ""
    cur_breaks = 0

    for piece, needs_nl in units:
        if not cur_text:
            cur_text = piece
            cur_breaks = 0
            continue

        sep = "\n" if needs_nl else " "
        added_breaks = 1 if needs_nl else 0

        if (
            len(cur_text) + len(sep) + len(piece) <= multi_limit
            and (cur_breaks + added_breaks) <= MAX_LINE_BREAKS
        ):
            cur_text += sep + piece
            cur_breaks += added_breaks
        else:
            chunks.append(cur_text)
            cur_text = piece
            cur_breaks = 0
            if len(chunks) >= MAX_PAGINATED_PARTS:
                break

    if cur_text and len(chunks) < MAX_PAGINATED_PARTS:
        chunks.append(cur_text)

    if len(chunks) == 1:
        return [f"{prefix}{chunks[0]}"]

    total = len(chunks)
    return [f"{prefix}{chunk} ({idx}/{total})" for idx, chunk in enumerate(chunks, start=1)]


def get_latest_tuesday_5pm_ist() -> float:
    now_ist = datetime.now(IST)
    days_since_tuesday = (now_ist.weekday() - 1) % 7
    target = (now_ist - timedelta(days=days_since_tuesday)).replace(
        hour=17, minute=0, second=0, microsecond=0
    )
    if now_ist < target:
        target -= timedelta(days=7)
    return target.timestamp()


def ensure_db_initialized_and_check_reset():
    if config_col is None or members_col is None:
        return

    latest_reset_boundary = get_latest_tuesday_5pm_ist()
    cfg = config_col.find_one({"_id": "bot_config"})

    if not cfg:
        config_col.insert_one({
            "_id": "bot_config",
            "admins": DEFAULT_ADMINS,
            "whitelist": DEFAULT_ADMINS.copy(),
            "last_reset_ts": latest_reset_boundary,
            "last_member_sync_date": "",
        })
        return

    if cfg.get("last_reset_ts", 0) < latest_reset_boundary:
        members_col.update_many({}, {"$set": {"weekly_msgs": 0}})
        config_col.update_one(
            {"_id": "bot_config"},
            {"$set": {"last_reset_ts": latest_reset_boundary}},
        )
        print("Weekly message counters reset for Tuesday 5:00 PM IST!")


def flush_activity_buffer(force: bool = False):
    global last_flush_ts
    if members_col is None:
        return

    with buffer_lock:
        if not pending_updates:
            return
        if not force and (time.time() - last_flush_ts) < FLUSH_INTERVAL_SEC:
            return
        batch = dict(pending_updates)
        pending_updates.clear()
        last_flush_ts = time.time()

    try:
        ensure_db_initialized_and_check_reset()
        ops = [
            UpdateOne(
                {"_id": key},
                {
                    "$set": {"username": data["username"], "last_seen": data["last_seen"]},
                    "$inc": {"weekly_msgs": data["count"], "total_msgs": data["count"]},
                },
                upsert=True,
            )
            for key, data in batch.items()
        ]
        if ops:
            members_col.bulk_write(ops, ordered=False)
    except Exception as e:
        print("MongoDB bulk flush error:", e)
        with buffer_lock:
            for key, data in batch.items():
                existing = pending_updates.get(key)
                if existing:
                    existing["count"] += data["count"]
                    existing["last_seen"] = max(existing["last_seen"], data["last_seen"])
                else:
                    pending_updates[key] = data


def buffer_activity(sender: str):
    if not sender or sender == "Member" or members_col is None:
        return
    now = time.time()
    key = sender.lower()

    with buffer_lock:
        if key in pending_updates:
            pending_updates[key]["username"] = sender
            pending_updates[key]["last_seen"] = now
            pending_updates[key]["count"] += 1
        else:
            pending_updates[key] = {"username": sender, "last_seen": now, "count": 1}

    flush_activity_buffer(force=False)


def should_trigger_daily_member_sync() -> bool:
    global last_sync_request_ts
    if config_col is None:
        return False

    now_ist = datetime.now(IST)
    if now_ist.hour != 4:
        return False

    if (time.time() - last_sync_request_ts) < 300:
        return False

    today_str = now_ist.strftime("%Y-%m-%d")
    cfg = config_col.find_one({"_id": "bot_config"}) or {}
    if cfg.get("last_member_sync_date") == today_str:
        return False

    last_sync_request_ts = time.time()
    return True


def get_config() -> dict:
    if config_col is None:
        return {"admins": DEFAULT_ADMINS, "whitelist": DEFAULT_ADMINS}
    ensure_db_initialized_and_check_reset()
    return config_col.find_one({"_id": "bot_config"}) or {
        "admins": DEFAULT_ADMINS,
        "whitelist": DEFAULT_ADMINS,
    }


def is_admin(username: str) -> bool:
    cfg = get_config()
    return any(a.lower() == username.lower() for a in cfg.get("admins", []))


def get_inactive_users(min_msgs: int = 1) -> list[tuple[str, int, float]]:
    if members_col is None:
        return []
    flush_activity_buffer(force=True)
    cfg = get_config()
    protected = {u.lower() for u in cfg.get("admins", [])} | {
        u.lower() for u in cfg.get("whitelist", [])
    }

    now = time.time()
    inactive = []
    for doc in members_col.find({"weekly_msgs": {"$lt": min_msgs}}):
        uname = doc.get("username", doc["_id"])
        if uname.lower() in protected:
            continue
        last_seen = doc.get("last_seen", 0)
        days_ago = round((now - last_seen) / 86400, 1) if last_seen else 999.0
        inactive.append((uname, doc.get("weekly_msgs", 0), days_ago))

    inactive.sort(key=lambda x: (x[1], -x[2]))
    return inactive


class ChatEvent(BaseModel):
    device_id: str
    sender: str
    text: str
    is_trigger: bool = False


class MemberSyncPayload(BaseModel):
    device_id: str
    members: list[str]


def is_on_cooldown(text: str) -> bool:
    now = time.time()
    for k in [k for k, ts in recently_triggered.items() if now - ts > COOLDOWN_SEC]:
        del recently_triggered[k]
    key = text.lower().strip()
    if key in recently_triggered:
        return True
    recently_triggered[key] = now
    return False


def ask_gemini(instruction: str, max_tokens: int = 110) -> str:
    recent_context = "\n".join(chat_history)
    prompt = (
        f"You are {BOT_NAME}, a witty, flirty-yet-funny, playful, cute, and mannered group chat bot in a Plato gaming GC. Never be rude to anyone. "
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
    lower = text.lower()

    if any(f"@{alias}" in lower for alias in BOT_ALIASES) and not text.startswith(PREFIX):
        return ask_gemini(f"Reply directly to {sender} who tagged you in chat: '{text}'"), None

    if not text.startswith(PREFIX):
        return None, None

    body = text[len(PREFIX):].strip()
    parts = body.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # --- Secret Admin Registration ---
    if cmd == "auth":
        if not arg or config_col is None or not ADMIN_SECRET:
            return None, None
        sub = arg.split()
        if sub[0] != ADMIN_SECRET:
            return None, None
        target_user = sub[1].lstrip("@") if len(sub) > 1 else sender
        if not is_admin(target_user):
            config_col.update_one(
                {"_id": "bot_config"},
                {"$addToSet": {"admins": target_user, "whitelist": target_user}},
                upsert=True,
            )
        return f"🔐 {target_user} verified as Bot Admin.", None

    # --- Weekly Activity Stats & Leaderboard ---
    if cmd in ("stats", "top"):
        if members_col is None:
            return "MongoDB not connected yet.", None
        flush_activity_buffer(force=True)
        if arg:
            target = arg.lstrip("@").strip()
            doc = members_col.find_one({"_id": target.lower()})
            if not doc:
                return f"No record for {target} yet.", None
            return f"📊 {doc['username']}: {doc.get('weekly_msgs', 0)} msgs this week ({doc.get('total_msgs', 0)} all-time).", None

        top_docs = list(members_col.find().sort("weekly_msgs", -1).limit(10))
        if not top_docs:
            return "No weekly messages tracked yet!", None
        board = ", ".join(f"{i}. {d['username']} ({d.get('weekly_msgs', 0)})" for i, d in enumerate(top_docs, 1))
        return f"🏆 Weekly Top:\n{board}", None

    # --- Admin-Only Commands ---
    if cmd == "admins":
        cfg = get_config()
        return f"👑 Admins: {', '.join(cfg.get('admins', []))}", None

    if cmd == "syncmembers":
        if not is_admin(sender):
            return "Only admins can trigger a full GC member sync.", None
        return "🔄 Scanning Group Details to sync new members into DB...", {"type": "sync_members"}

    if cmd == "whitelist":
        if not is_admin(sender):
            return "Admins only for whitelist changes.", None
        cfg = get_config()
        if not arg:
            return f"🛡️ Whitelisted:\n{', '.join(cfg.get('whitelist', []))}", None
        target = arg.lstrip("@").strip()
        existing = next((u for u in cfg.get("whitelist", []) if u.lower() == target.lower()), None)
        if existing:
            config_col.update_one({"_id": "bot_config"}, {"$pull": {"whitelist": existing}})
            return f"Removed {existing} from whitelist.", None
        config_col.update_one({"_id": "bot_config"}, {"$addToSet": {"whitelist": target}})
        return f"🛡️ Protected {target} from inactive kicks.", None

    if cmd == "inactive":
        if not is_admin(sender):
            return "Only admins can run the weekly inactivity audit.", None
        min_msgs = int(arg) if arg.isdigit() else 1
        inactive = get_inactive_users(min_msgs=min_msgs)
        if not inactive:
            return f"✨ Everyone has >= {min_msgs} msg(s) since Tue 5PM!", None
        # Auto-paginates cleanly across 200-char / 3-newline bubbles as (1/N), (2/N)...
        entries = ", ".join(f"{u} ({m})" for u, m, _ in inactive[:40])
        suffix = f" +{len(inactive) - 40} more" if len(inactive) > 40 else ""
        return f"💤 <{min_msgs} msg ({len(inactive)}):\n{entries}{suffix}", None

    if cmd == "kickinactive":
        if not is_admin(sender):
            return "Only admins can swing the ban hammer.", None
        min_msgs = int(arg) if arg.isdigit() else 1
        inactive = get_inactive_users(min_msgs=min_msgs)
        if not inactive:
            return f"Nobody to kick—everyone sent >= {min_msgs} msg(s) this week!", None
        targets = [u for u, _, _ in inactive[:5]]
        return (
            f"🧹 Kicking {len(targets)} inactive:\n{', '.join(targets)}",
            {"type": "kick", "targets": targets},
        )

    # --- Multi-Target Kick (!kick @user1 @user2 @user3) ---
    if cmd == "kick":
        if not is_admin(sender):
            return "Only admins can kick members.", None
        raw_targets = [t.lstrip("@").strip() for t in re.split(r"\s+", arg) if t.strip()]
        seen = set()
        targets = []
        for t in raw_targets:
            if t and t.lower() not in seen:
                seen.add(t.lower())
                targets.append(t)
        if not targets:
            return "Usage: !kick @user1 @user2 ...", None
        return (
            f"👋 Removing {len(targets)}:\n{', '.join(targets)}",
            {"type": "kick", "targets": targets},
        )

    # --- Public Fun Commands ---
    if cmd in BOT_ALIASES:
        if not arg:
            return ask_gemini(f"{sender} called your name in chat. Drop a flirty, witty one-liner."), None
        return ask_gemini(f"{sender} says to you: '{arg}'"), None

    if cmd == "help":
        return (
            "Commands:\n"
            "!ai, !roast, !ship, !wyr, !cap, !sop, !rizzcheck, !tier, !top, !stats, !admins, or tag me"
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
    tracked = members_col.count_documents({}) if members_col is not None else 0
    return {
        "status": "online",
        "bot": BOT_NAME,
        "mongo_connected": members_col is not None,
        "tracked_members": tracked,
        "buffered_users": len(pending_updates),
    }


@app.get("/event")
def event_status():
    tracked = members_col.count_documents({}) if members_col is not None else 0
    return {
        "endpoint": "/event",
        "method_for_bot": "POST",
        "status": "ready",
        "bot": BOT_NAME,
        "active_host": active_host["device_id"],
        "mongo_connected": members_col is not None,
        "tracked_members": tracked,
        "buffered_updates": len(pending_updates),
    }


@app.post("/sync_members")
def sync_members(payload: MemberSyncPayload, x_bot_secret: str = Header(default="")):
    if BOT_SECRET and x_bot_secret != BOT_SECRET:
        raise HTTPException(status_code=401, detail="Invalid secret")
    if members_col is None or config_col is None:
        return {"status": "no_db"}

    ensure_db_initialized_and_check_reset()
    ops = []
    for raw_name in payload.members:
        name = raw_name.strip()
        if not name or name == "Member":
            continue
        ops.append(
            UpdateOne(
                {"_id": name.lower()},
                {
                    "$setOnInsert": {
                        "username": name,
                        "weekly_msgs": 0,
                        "total_msgs": 0,
                        "last_seen": 0.0,
                    }
                },
                upsert=True,
            )
        )

    inserted = 0
    if ops:
        res = members_col.bulk_write(ops, ordered=False)
        inserted = res.upserted_count

    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    config_col.update_one(
        {"_id": "bot_config"},
        {"$set": {"last_member_sync_date": today_str}},
        upsert=True,
    )
    print(f"Member sync complete: {len(ops)} scanned, {inserted} new added.")
    return {"status": "ok", "scanned": len(ops), "added": inserted}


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
        return {"reply": None, "replies": [], "action": None, "status": "standby"}

    buffer_activity(event.sender)
    chat_history.append(f"{event.sender}: {event.text}")

    daily_sync_action = {"type": "sync_members"} if should_trigger_daily_member_sync() else None

    if not event.is_trigger:
        return {"reply": None, "replies": [], "action": daily_sync_action, "status": "logged"}

    if is_on_cooldown(event.text):
        return {"reply": None, "replies": [], "action": daily_sync_action, "status": "cooldown"}

    raw_reply, action = process_command(event.sender, event.text)
    final_action = action or daily_sync_action

    if not raw_reply and not final_action:
        return {"reply": None, "replies": [], "action": None, "status": "ignored"}

    paginated = paginate_reply(raw_reply) if raw_reply else []
    if raw_reply:
        chat_history.append(f"{BOT_NAME}: {raw_reply}")

    return {
        "reply": paginated[0] if paginated else None,
        "replies": paginated,
        "action": final_action,
        "status": "ok",
    }
