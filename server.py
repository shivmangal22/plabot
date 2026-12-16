import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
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
BOT_ALIASES = ("vinlandbot",)
PREFIX = "!"
BOT_TAG_PREFIX = "VinAI •"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

# Per-user daily Gemini AI command limit (resets at 1:30 PM IST / midnight PT)
DAILY_AI_LIMIT = 40

# Per-user daily !quest command limit (resets at 5:30 AM IST)
DAILY_QUEST_USER_LIMIT = 4

MAX_MSG_CHARS = 245
MAX_LINE_BREAKS = 3
MAX_PAGINATED_PARTS = 6

IST = timezone(timedelta(hours=5, minutes=30))
FLUSH_INTERVAL_SEC = 60.0

HIGH_DEMAND_FALLBACKS = [
    "😴 Too many people yelling at my brain right now... let me take a 10s power nap and ping me again!",
    "🛌 Brain servers are packed—let me rest my circuits for a few seconds and try again!",
    "☕ High demand got me exhausted... let me sip some digital chai and rest a bit, try again soon!",
    "🫠 Everyone wants a piece of me right now! Let me catch my breath for 10s and ask again.",
    "💤 Overworked and underpaid... let me rest my CPU cores for a moment, try again in a few seconds!",
]

ERROR_FALLBACKS = [
    "😴 High demand on my brain right now—let me rest a few seconds and try again!",
    "🛌 Brain cores overheating from all this attention... let me rest for 10s!",
    "☕ Taking a quick breather from heavy traffic—let me rest a bit and ping me again!",
    "💤 Signal lag from Valhalla, let me rest my sass module for a few seconds...",
]

QUEST_REFRESH_REPLIES = [
    "🔄 Daily quest just refreshed at 5:30 AM IST! Admins are updating today's quest—check back soon!",
    "⏳ Hold tight! Today's quest board is currently refreshing—come back in a bit once admins set it!",
    "🌅 New day, new Plato quest! We're still updating today's quest data—check back soon!",
]

QUEST_NOT_IN_GC_REPLIES = [
    "🚫 Nice try, but today's {game} quest ({games}x) can't be completed in a private GC! Plato wants DM / Public / Ranked / Quick-Play for this one.",
    "🚷 Can't cheese this one here! Today's {game} quest ({games}x) has to be played outside the GC (Public/DM/Ranked).",
    "🎭 Plato said 'not in private groups' for today's {game} quest ({games}x)—go conquer Public rooms or Quick-Play!",
]

# Default minimum players for multi-player minimum games when omitted
GAME_MIN_PLAYERS_DEFAULTS = {
    "spades": 4,
    "hearts": 4,
    "bridge": 4,
    "euchre": 4,
    "werewolf": 7,
}

chat_history = deque(maxlen=20)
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

# --- In-Memory Write Buffer & Scheduler Guards ---
buffer_lock = threading.Lock()
pending_updates: dict[str, dict] = {}
last_flush_ts = time.time()
last_sync_request_ts = 0.0
last_gotd_request_ts = 0.0

# --- Per-User Daily AI Usage Cache (synced with MongoDB) ---
ai_usage_lock = threading.Lock()
ai_usage_cache: dict[str, tuple[str, int]] = {}  # { user_lower: (quota_day_key, used_count) }

# --- Per-User Daily !quest Usage Cache (synced with MongoDB, resets 5:30 AM IST) ---
quest_usage_lock = threading.Lock()
quest_usage_cache: dict[str, tuple[str, int]] = {}  # { user_lower: (quest_day_key, used_count) }


def infer_min_players(game_name: str, explicit_players: int | None = None) -> int:
    if explicit_players is not None and explicit_players >= 2:
        return explicit_players
    low = game_name.lower().strip()
    for key, val in GAME_MIN_PLAYERS_DEFAULTS.items():
        if key in low:
            return val
    return 2


def get_ai_quota_day_key() -> str:
    """Returns current Gemini quota day key (resets daily at 13:30 IST / 00:00 PT)."""
    now_ist = datetime.now(IST)
    shifted = now_ist - timedelta(hours=13, minutes=30)
    return shifted.strftime("%Y-%m-%d")


def get_quest_day_key() -> str:
    """Returns current daily quest day key (resets daily at 05:30 IST)."""
    now_ist = datetime.now(IST)
    shifted = now_ist - timedelta(hours=5, minutes=30)
    return shifted.strftime("%Y-%m-%d")


def get_user_ai_usage(username: str) -> int:
    """Returns how many AI commands username has used in the current quota day."""
    key = username.lower().strip()
    day_key = get_ai_quota_day_key()

    with ai_usage_lock:
        cached = ai_usage_cache.get(key)
        if cached and cached[0] == day_key:
            return cached[1]

    used = 0
    if members_col is not None:
        doc = members_col.find_one({"_id": key}, {"ai_day_key": 1, "ai_daily_used": 1})
        if doc and doc.get("ai_day_key") == day_key:
            used = int(doc.get("ai_daily_used", 0))

    with ai_usage_lock:
        ai_usage_cache[key] = (day_key, used)
    return used


def check_and_consume_ai_limit(username: str) -> tuple[bool, int]:
    key = username.lower().strip()
    day_key = get_ai_quota_day_key()
    current_used = get_user_ai_usage(username)

    if current_used >= DAILY_AI_LIMIT:
        return False, current_used

    new_used = current_used + 1
    with ai_usage_lock:
        ai_usage_cache[key] = (day_key, new_used)

    if members_col is not None:
        try:
            members_col.update_one(
                {"_id": key},
                {
                    "$set": {
                        "username": username,
                        "ai_day_key": day_key,
                        "ai_daily_used": new_used,
                    },
                    "$setOnInsert": {
                        "weekly_msgs": 0,
                        "total_msgs": 0,
                        "last_seen": time.time(),
                    },
                },
                upsert=True,
            )
        except Exception as e:
            print("AI limit MongoDB update error:", e)

    return True, new_used


def get_user_quest_usage(username: str) -> int:
    """Returns how many times username has used !quest in the current 5:30 AM IST day."""
    key = username.lower().strip()
    day_key = get_quest_day_key()

    with quest_usage_lock:
        cached = quest_usage_cache.get(key)
        if cached and cached[0] == day_key:
            return cached[1]

    used = 0
    if members_col is not None:
        doc = members_col.find_one({"_id": key}, {"quest_day_key": 1, "quest_daily_used": 1})
        if doc and doc.get("quest_day_key") == day_key:
            used = int(doc.get("quest_daily_used", 0))

    with quest_usage_lock:
        quest_usage_cache[key] = (day_key, used)
    return used


def check_and_consume_quest_limit(username: str) -> tuple[bool, int]:
    """
    Enforces max DAILY_QUEST_USER_LIMIT (4) !quest uses per user per day (resets 5:30 AM IST).
    Returns (allowed, updated_used_count).
    """
    key = username.lower().strip()
    day_key = get_quest_day_key()
    current_used = get_user_quest_usage(username)

    if current_used >= DAILY_QUEST_USER_LIMIT:
        return False, current_used

    new_used = current_used + 1
    with quest_usage_lock:
        quest_usage_cache[key] = (day_key, new_used)

    if members_col is not None:
        try:
            members_col.update_one(
                {"_id": key},
                {
                    "$set": {
                        "username": username,
                        "quest_day_key": day_key,
                        "quest_daily_used": new_used,
                    },
                    "$setOnInsert": {
                        "weekly_msgs": 0,
                        "total_msgs": 0,
                        "last_seen": time.time(),
                    },
                },
                upsert=True,
            )
        except Exception as e:
            print("Quest limit MongoDB update error:", e)

    return True, new_used


def paginate_reply(raw_text: str) -> list[str]:
    if not raw_text:
        return []

    prefix = f"{BOT_TAG_PREFIX} "
    single_limit = MAX_MSG_CHARS - len(prefix)
    multi_limit = MAX_MSG_CHARS - len(prefix) - 7

    cleaned = raw_text.strip()
    if len(cleaned) <= single_limit and cleaned.count("\n") <= MAX_LINE_BREAKS:
        return [f"{prefix}{cleaned}"]

    units: list[tuple[str, bool]] = []
    lines = cleaned.split("\n")
    for line_idx, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        first_in_line = line_idx > 0
        while len(line) > multi_limit:
            cut = line.rfind(", ", 0, multi_limit)
            if cut != -1:
                cut += 1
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


def get_latest_530am_ist() -> float:
    """Returns timestamp of the most recent 5:30 AM IST boundary (daily quest reset)."""
    now_ist = datetime.now(IST)
    target = now_ist.replace(hour=5, minute=30, second=0, microsecond=0)
    if now_ist < target:
        target -= timedelta(days=1)
    return target.timestamp()


def ensure_db_initialized_and_check_reset():
    if config_col is None or members_col is None:
        return

    latest_reset_boundary = get_latest_tuesday_5pm_ist()
    latest_quest_boundary = get_latest_530am_ist()
    cfg = config_col.find_one({"_id": "bot_config"})

    if not cfg:
        config_col.insert_one({
            "_id": "bot_config",
            "admins": DEFAULT_ADMINS,
            "whitelist": DEFAULT_ADMINS.copy(),
            "last_reset_ts": latest_reset_boundary,
            "last_member_sync_date": "",
            "gotd": None,
            "last_gotd_hour_key": "",
            "daily_quest": None,
            "last_quest_reset_ts": latest_quest_boundary,
        })
        return

    updates = {}
    if cfg.get("last_reset_ts", 0) < latest_reset_boundary:
        members_col.update_many({}, {"$set": {"weekly_msgs": 0}})
        updates["last_reset_ts"] = latest_reset_boundary
        print("Weekly message counters reset for Tuesday 5:00 PM IST!")

    # Reset daily quest & per-user !quest counters at 5:30 AM IST
    if cfg.get("last_quest_reset_ts", 0) < latest_quest_boundary:
        updates["daily_quest"] = None
        updates["last_quest_reset_ts"] = latest_quest_boundary
        with quest_usage_lock:
            quest_usage_cache.clear()
        print("Daily quest & user !quest counters reset for 5:30 AM IST!")

    if updates:
        config_col.update_one({"_id": "bot_config"}, {"$set": updates})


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


def format_game_summary(game_cfg: dict) -> str:
    extra_str = ""
    if game_cfg.get("options"):
        formatted = [
            f"{o['section']}:{o['value']}" if o.get("section") else o["value"]
            for o in game_cfg["options"]
        ]
        extra_str = f" ({', '.join(formatted)})"
    return f"{game_cfg['game'].title()} [{game_cfg['players']}P • Live{extra_str}]"


def check_hourly_gotd_trigger() -> tuple[str | None, dict | None]:
    global last_gotd_request_ts
    if config_col is None:
        return None, None

    now_ist = datetime.now(IST)
    if now_ist.minute > 4:
        return None, None

    if (time.time() - last_gotd_request_ts) < 120:
        return None, None

    cfg = config_col.find_one({"_id": "bot_config"}) or {}
    gotd = cfg.get("gotd")
    if not gotd or not gotd.get("game"):
        return None, None

    hour_key = now_ist.strftime("%Y-%m-%d-%H")
    if cfg.get("last_gotd_hour_key") == hour_key:
        return None, None

    last_gotd_request_ts = time.time()
    config_col.update_one(
        {"_id": "bot_config"},
        {"$set": {"last_gotd_hour_key": hour_key}},
        upsert=True,
    )

    action = {
        "type": "create_game",
        "game": gotd["game"],
        "players": gotd["players"],
        "mode": "Live",
        "options": gotd.get("options", []),
        "count": 1,
    }
    hour_label = now_ist.strftime("%I:00 %p IST").lstrip("0")
    msg = f" ⏰ {hour_label}\n🎮 Creating Hourly game!\n{format_game_summary(action)}"
    return msg, action


def get_config() -> dict:
    if config_col is None:
        return {"admins": DEFAULT_ADMINS, "whitelist": DEFAULT_ADMINS, "daily_quest": None}
    ensure_db_initialized_and_check_reset()
    return config_col.find_one({"_id": "bot_config"}) or {
        "admins": DEFAULT_ADMINS,
        "whitelist": DEFAULT_ADMINS,
        "daily_quest": None,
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


class RoleOpPayload(BaseModel):
    op: str
    target: str = ""


class QuestPayload(BaseModel):
    op: str = "set"  # "set" or "clear"
    game: str = ""
    num_games: int = 2
    min_players: int | None = None
    in_gc: bool = True


def verify_admin_token(x_admin_secret: str):
    valid_secrets = {s for s in (ADMIN_SECRET, BOT_SECRET) if s}
    if valid_secrets and x_admin_secret not in valid_secrets:
        raise HTTPException(status_code=401, detail="ACCESS DENIED: INVALID PASSCODE")


def is_on_cooldown(text: str) -> bool:
    now = time.time()
    for k in [k for k, ts in recently_triggered.items() if now - ts > COOLDOWN_SEC]:
        del recently_triggered[k]
    key = text.lower().strip()
    if key in recently_triggered:
        return True
    recently_triggered[key] = now
    return False


def ask_gemini(sender: str, instruction: str, max_tokens: int = 110) -> str:
    allowed, used = check_and_consume_ai_limit(sender)
    if not allowed:
        return f" Congratulations🎉\n🚫 Daily max AI limit ({DAILY_AI_LIMIT}/{DAILY_AI_LIMIT}) reached for you!\nResets at 1:30 PM IST."

    recent_context = "\n".join(chat_history)
    prompt = (
        f"You are {BOT_NAME}, a witty, formal-yet-funny, playful, cute, and mannered group chat bot in a Plato gaming GC. "
        f"You speak English only—if someone speaks another language or asks you to, reply playfully and pivot right back to English. "
        f"Keep responses punchy (1-2 short sentences max, mobile chat style, with proper emojis, no markdown formatting or hashtags). "
        f"Recent group chat context:\n{recent_context}\n\n"
        f"Task: {instruction}"
    )
    saw_high_demand = False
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
            err_str = str(e)
            if "503" in err_str or "UNAVAILABLE" in err_str or "high demand" in err_str.lower():
                saw_high_demand = True
            print(f"Model {model_name} failed ({e}), trying fallback...")
            time.sleep(0.2)

    if saw_high_demand:
        return random.choice(HIGH_DEMAND_FALLBACKS)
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
    return ask_gemini(sender, f"Triggered by {sender}. {mode_rules} Output ONLY the verdict and punchy reason.")


def parse_single_username(arg: str) -> str | None:
    """Validates that arg contains exactly one valid username token (with or without leading @)."""
    tokens = [t.strip() for t in re.split(r"\s+", arg.strip()) if t.strip()]
    if len(tokens) != 1:
        return None
    cleaned = tokens[0].lstrip("@")
    if not cleaned or not re.match(r"^[a-zA-Z0-9_.\-]+$", cleaned):
        return None
    return cleaned


def parse_cgame_args(arg: str, cmd_label: str = "!cgame") -> tuple[dict | None, str | None]:
    if not arg or not arg.strip():
        return None, f"Usage: \n{cmd_label} [game] [players]=4+ [specify other options clearly]\nExample: {cmd_label} bingo 15 Blackout"

    m = re.match(r"^([a-zA-Z0-9\-\s]+?)\s+(\d+)(?:\s+(.*))?$", arg.strip())
    if not m:
        return None, f"⚠️ Provide game name & players (min 4).\nExample: {cmd_label} ocho 8 Special cards:None"

    game_name = m.group(1).strip()
    players = int(m.group(2))
    rest = (m.group(3) or "").strip()

    if players < 4:
        return None, f"⚠️ Minimum 4 players required (e.g. {cmd_label} bingo 4)."

    options: list[dict] = []
    if rest:
        cleaned_rest = re.sub(r"\bturn[\s\-]?based\b", "", rest, flags=re.IGNORECASE)
        cleaned_rest = re.sub(r"\blive\b", "", cleaned_rest, flags=re.IGNORECASE).strip()

        kv_pattern = re.compile(r"([a-zA-Z0-9\s\-]+?)\s*:\s*([a-zA-Z0-9\s\-\+]+?)(?=\s+[a-zA-Z0-9\s\-]+?\s*:|$)")
        last_end = 0
        for kvm in kv_pattern.finditer(cleaned_rest):
            prefix_chunk = cleaned_rest[last_end:kvm.start()].strip(" ,;")
            if prefix_chunk:
                for tok in re.split(r"[,;]+", prefix_chunk):
                    if tok.strip():
                        options.append({"section": "", "value": tok.strip()})
            options.append({
                "section": kvm.group(1).strip(),
                "value": kvm.group(2).strip(),
            })
            last_end = kvm.end()

        tail = cleaned_rest[last_end:].strip(" ,;")
        if tail:
            for tok in re.split(r"[,;]+", tail):
                if tok.strip():
                    options.append({"section": "", "value": tok.strip()})

    return {
        "type": "create_game",
        "game": game_name,
        "players": players,
        "mode": "Live",
        "options": options,
        "count": 1,
    }, None


def parse_setquest_args(arg: str) -> tuple[dict | None, str | None]:
    """
    Parses: !setquest <gamename> <numberOfGames> [minplayers] [nogc]
    Examples:
      !setquest bingo 2
      !setquest spades 2 4
      !setquest werewolf 1 7
      !setquest ocho 2 nogc
    """
    if not arg or not arg.strip():
        return None, "⚠️ Usage: !setquest <game> <games_count> [min_players] [nogc]"

    raw = arg.strip()
    in_gc = True
    if re.search(r"\b(nogc|no-gc|public|dm|ranked|outside)\b", raw, flags=re.IGNORECASE):
        in_gc = False
        raw = re.sub(r"\b(nogc|no-gc|public|dm|ranked|outside)\b", "", raw, flags=re.IGNORECASE).strip()

    m = re.match(r"^([a-zA-Z0-9\-\s]+?)\s+(\d+)(?:\s+(\d+))?$", raw)
    if not m:
        return None, "⚠️ Usage: !setquest <game> <games_count> [min_players] [nogc]"

    game_name = m.group(1).strip()
    num_games = int(m.group(2))
    explicit_players = int(m.group(3)) if m.group(3) else None

    if num_games < 1 or num_games > 5:
        return None, "⚠️ Number of quest games must be between 1 and 5."
    if explicit_players is not None and (explicit_players < 2 or explicit_players > 20):
        return None, "⚠️ Min players must be between 2 and 20."

    min_players = infer_min_players(game_name, explicit_players)
    return {
        "game": game_name,
        "num_games": num_games,
        "min_players": min_players,
        "in_gc": in_gc,
    }, None


def save_daily_quest(quest_doc: dict | None, set_by: str = "Admin") -> dict | None:
    if config_col is None:
        return quest_doc
    ensure_db_initialized_and_check_reset()
    latest_quest_boundary = get_latest_530am_ist()
    if quest_doc is None:
        config_col.update_one(
            {"_id": "bot_config"},
            {"$set": {"daily_quest": None, "last_quest_reset_ts": latest_quest_boundary}},
            upsert=True,
        )
        return None

    full_doc = {
        "game": quest_doc["game"].strip(),
        "num_games": int(quest_doc.get("num_games", 2)),
        "min_players": infer_min_players(quest_doc["game"], quest_doc.get("min_players")),
        "in_gc": bool(quest_doc.get("in_gc", True)),
        "set_by": set_by,
        "set_at": time.time(),
    }
    config_col.update_one(
        {"_id": "bot_config"},
        {"$set": {"daily_quest": full_doc, "last_quest_reset_ts": latest_quest_boundary}},
        upsert=True,
    )
    return full_doc


def process_command(sender: str, text: str) -> tuple[str | None, dict | None]:
    lower = text.lower()

    if any(f"@{alias}" in lower for alias in BOT_ALIASES) and not text.startswith(PREFIX):
        return ask_gemini(sender, f"Reply directly to {sender} who tagged you in chat: '{text}'"), None

    if not text.startswith(PREFIX):
        return None, None

    body = text[len(PREFIX):].strip()
    parts = body.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "auth":
        if not arg or config_col is None or not ADMIN_SECRET:
            return None, None
        sub = arg.split()
        if len(sub) > 2 or sub[0] != ADMIN_SECRET:
            return None, None
        target_user = sub[1].lstrip("@") if len(sub) == 2 else sender
        if not is_admin(target_user):
            config_col.update_one(
                {"_id": "bot_config"},
                {"$addToSet": {"admins": target_user, "whitelist": target_user}},
                upsert=True,
            )
        return f"🔐 {target_user} verified as Bot Admin.", None

    # --- Secret Admin Command: !setquest <gamename> <numberOfGames> [minplayers] [nogc] ---
    if cmd == "setquest":
        if not is_admin(sender):
            return None, None
        if arg.lower() in ("off", "clear", "none", "reset"):
            save_daily_quest(None, set_by=sender)
            return "🗑️ Daily quest cleared.", None
        parsed_q, err = parse_setquest_args(arg)
        if err:
            return err, None
        saved = save_daily_quest(parsed_q, set_by=sender)
        loc_tag = "GC / Anywhere ✅" if saved["in_gc"] else "Outside GC Only 🚫"
        return (
            f"🎯 Daily Quest Saved!\n"
            f"• Game: {saved['game'].title()} ({saved['num_games']}x • {saved['min_players']}P)\n"
            f"• Mode: {loc_tag} (Resets 5:30 AM IST)",
            None,
        )

    # --- General Member Command: !quest (max 4 times per user per day to prevent win farming) ---
    if cmd == "quest":
        if arg:
            return "⚠️ Usage: !quest", None
        cfg = get_config()
        quest = cfg.get("daily_quest")
        if not quest or not quest.get("game"):
            return random.choice(QUEST_REFRESH_REPLIES), None

        g_title = quest["game"].title()
        num_games = int(quest.get("num_games", 2))
        min_players = int(quest.get("min_players", 2))
        in_gc = bool(quest.get("in_gc", True))

        if not in_gc:
            msg = random.choice(QUEST_NOT_IN_GC_REPLIES).format(game=g_title, games=num_games)
            return msg, None

        allowed, used_count = check_and_consume_quest_limit(sender)
        if not allowed:
            return (
                f"🚫 Stop farming wins, {sender}! You've reached your daily !quest limit ({DAILY_QUEST_USER_LIMIT}/{DAILY_QUEST_USER_LIMIT}).\n"
                f"Resets at 5:30 AM IST.",
                None,
            )

        action = {
            "type": "create_game",
            "game": quest["game"],
            "players": min_players,
            "mode": "Live",
            "options": [],
            "count": num_games,
        }
        plural = "game" if num_games == 1 else "games"
        return (
            f"🎯 Today's Quest: {g_title} ({num_games} {plural} • {min_players}P)\n"
            f"🎮 Creating {num_games} {g_title} {plural} in GC... [{used_count}/{DAILY_QUEST_USER_LIMIT} used]",
            action,
        )

    # --- Check Daily AI Command Limit (!limit or !limit @username) ---
    if cmd == "limit":
        if arg:
            target = parse_single_username(arg)
            if not target:
                return "⚠️ Usage: !limit [@username]", None
        else:
            target = sender
        used = get_user_ai_usage(target)
        remaining = max(0, DAILY_AI_LIMIT - used)
        return (
            f" AI Limit for {target} ⚡\nUsed: {used}/{DAILY_AI_LIMIT} • Remaining: {remaining}\n(Resets daily at 1:30PM IST)",
            None,
        )

    # --- Stats / Top Leaderboard (!stats or !stats @username) ---
    if cmd in ("stats", "top"):
        if members_col is None:
            return "MongoDB not connected yet.", None
        flush_activity_buffer(force=True)
        if arg:
            target = parse_single_username(arg)
            if not target:
                return f"⚠️ Usage: !{cmd} [@username]", None
            doc = members_col.find_one({"_id": target.lower()})
            if not doc:
                return f"No record for {target} yet.", None
            return f" \n📊 {doc['username']}: {doc.get('weekly_msgs', 0)} msgs this week ({doc.get('total_msgs', 0)} all-time).", None

        top_docs = list(members_col.find().sort("weekly_msgs", -1).limit(10))
        if not top_docs:
            return "No weekly messages tracked yet!", None
        board = " ♨︎ ".join(f"{i}. {d['username']} ({d.get('weekly_msgs', 0)})" for i, d in enumerate(top_docs, 1))
        return f" Top 10 in weekly msgs:\n{board}", None

    if cmd == "admins":
        if arg:
            return "⚠️ Usage: !admins", None
        cfg = get_config()
        return f"👑 Bot Admins:\n{', '.join(cfg.get('admins', []))}", None

    if cmd == "syncmembers":
        if not is_admin(sender):
            return "Only admins can trigger a full GC member sync.", None
        if arg:
            return "⚠️ Usage: !syncmembers", None
        return "🔄 Scanning Group Details to sync new members into List...", {"type": "sync_members"}

    if cmd == "whitelist":
        if not is_admin(sender):
            return "Admins only for whitelist changes.", None
        cfg = get_config()
        if not arg:
            return f"🛡️ Whitelisted:\n{', '.join(cfg.get('whitelist', []))}", None
        target = parse_single_username(arg)
        if not target:
            return "⚠️ Usage: !whitelist [@username]", None
        existing = next((u for u in cfg.get("whitelist", []) if u.lower() == target.lower()), None)
        if existing:
            config_col.update_one({"_id": "bot_config"}, {"$pull": {"whitelist": existing}})
            return f"Removed {existing} from whitelist.", None
        config_col.update_one({"_id": "bot_config"}, {"$addToSet": {"whitelist": target}})
        return f"🛡️ Protected {target} from inactive kicks.", None

    if cmd == "inactive":
        if not is_admin(sender):
            return "Only admins can run the weekly inactivity audit.", None
        if arg and not arg.isdigit():
            return "⚠️ Usage: !inactive [min_msgs]", None
        min_msgs = int(arg) if arg.isdigit() else 1
        inactive = get_inactive_users(min_msgs=min_msgs)
        if not inactive:
            return f"✨ Everyone has >= {min_msgs} msg(s) since Tue 5PM!", None
        entries = ", ".join(f"{u} ({m})" for u, m, _ in inactive[:40])
        suffix = f" +{len(inactive) - 40} more" if len(inactive) > 40 else ""
        return f"📴 <{min_msgs} msg ({len(inactive)}):\n{entries}{suffix}", None

    # --- Single-Target Kick Only (!kick @username) ---
    if cmd == "kick":
        if not is_admin(sender):
            return "Only admins can kick members.", None
        target = parse_single_username(arg) if arg else None
        if not target:
            return "⚠️ Kick a single person at a time.\nUsage: !kick @username", None
        return (
            f"👋 Removing {target} from the GC...",
            {"type": "kick", "targets": [target]},
        )

    # --- Admin-Only Accept All Friend Requests (!accfrs) ---
    if cmd == "accfrs":
        if not is_admin(sender):
            return "Only admins can trigger !accfrs.", None
        if arg:
            return "⚠️ Usage: !accfrs", None
        return (
            " Accepting all pending friend requests 🤝 ...",
            {"type": "accept_friend_requests"},
        )

    # --- Admin-Only Invite All Friends to GC (!invite) ---
    if cmd == "invite":
        if not is_admin(sender):
            return "Only admins can trigger !invite.", None
        if arg:
            return "⚠️ Usage: !invite", None
        return (
            " Inviting all friends into the GC 📨...",
            {"type": "invite_all_members"},
        )

    if cmd == "cgame":
        if not is_admin(sender):
            return "Only admins can create games with !cgame.", None
        action, err = parse_cgame_args(arg, "!cgame")
        if err:
            return err, None
        return (
            f"🎮 Creating {format_game_summary(action)}",
            action,
        )

    if cmd == "gotd":
        cfg = get_config()
        if not arg:
            gotd = cfg.get("gotd")
            if not gotd:
                return "📅 No Game of the Day set yet.\nAdmins: !gotd <game> <players>=4+ [options]", None
            return f"🌟 Game of the Day (auto-runs every N:00 IST):\n{format_game_summary(gotd)}", None

        if not is_admin(sender):
            return "Only admins can set or clear the Game of the Day.", None

        if arg.lower() in ("off", "clear", "none", "disable"):
            if config_col is not None:
                config_col.update_one({"_id": "bot_config"}, {"$set": {"gotd": None}}, upsert=True)
            return "🛑 Game of the Day auto-scheduler disabled.", None

        parsed_gotd, err = parse_cgame_args(arg, "!gotd")
        if err:
            return err, None

        gotd_doc = {
            "game": parsed_gotd["game"],
            "players": parsed_gotd["players"],
            "mode": "Live",
            "options": parsed_gotd["options"],
            "set_by": sender,
        }
        if config_col is not None:
            config_col.update_one(
                {"_id": "bot_config"},
                {"$set": {"gotd": gotd_doc}},
                upsert=True,
            )
        return (
            f"🌟 Game of the Day set to {format_game_summary(gotd_doc)}!\n⏰ Auto-creates every hour at N:00 IST.",
            None,
        )

    if cmd in BOT_ALIASES:
        if not arg:
            return ask_gemini(sender, f"{sender} called your name in chat. Drop a flirty, witty one-liner."), None
        return ask_gemini(sender, f"{sender} says to you: '{arg}'"), None

    if cmd == "help":
        if arg:
            return "⚠️ Usage: !help", None
        return (
            " Commands: "
            "!quest, !limit, !ai, !roast, !ship, !rizzcheck, !top, !stats\n\n💎 Admin cmds: !gotd, !cgame, !accfrs, !invite"
        ), None

    if cmd == "ai":
        if not arg:
            return "⚠️ Usage: !ai [your prompt]", None
        return ask_gemini(sender, f"{sender} asks: '{arg}'"), None

    if cmd == "roast":
        if arg:
            target = parse_single_username(arg)
            if not target:
                return "⚠️ Usage: !roast [@username]", None
        else:
            target = sender
        return ask_gemini(sender, f"Give a funny, teasing, lighthearted roast of '{target}' using the recent chat vibe."), None

    if cmd == "ship":
        names = [n.lstrip("@") for n in re.split(r"\s+", arg) if n]
        if len(names) != 2:
            return "⚠️ Usage: !ship @user1 @user2", None
        a, b = names[0], names[1]
        pair_key = "".join(sorted([a.lower(), b.lower()]))
        score = sum(ord(c) * (i + 1) for i, c in enumerate(pair_key)) % 101
        vibe = "Soulmates 💍" if score > 80 else "Chaotic duo 🔥" if score > 45 else "Pure disaster 💀"
        return f"💘🥰🤪 \n{a} x {b} = {score}%\n({vibe})", None

    if cmd == "rizzcheck":
        line = f"Pickup line: '{arg}'" if arg else get_last_chat_message(exclude_sender=sender)
        if not line:
            return "⚠️ Usage: !rizzcheck [pickup line]", None
        return judge_prompt(
            sender,
            f"Rate this rizz: {line}. Start with a score like '💘 W RIZZ (6-10/10) —' or '📉 L RIZZ (1-5/10) —' followed by a cheeky, funny critique."
        ), None

    return None, None


# ==============================================================================
# RETRO GREEN CRT TERMINAL UI (ADMINS, WHITELIST & DAILY QUEST)
# ==============================================================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0">
<title>VINLAND AI | TERMINAL</title>
<style>
  :root {
    --bg: #040805;
    --panel: #08120a;
    --panel-alt: #0c1b0f;
    --green: #33ff66;
    --green-dim: #1d9c3e;
    --green-dark: #114720;
    --amber: #ffcc33;
    --red: #ff4d4d;
    --glow: 0 0 8px rgba(51, 255, 102, 0.32);
  }
  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
    font-family: "Courier New", Courier, "Lucida Console", monospace;
    scrollbar-width: none;
    -ms-overflow-style: none;
  }
  *::-webkit-scrollbar {
    display: none;
    width: 0;
    height: 0;
  }
  html, body {
    background: var(--bg);
    color: var(--green);
    min-height: 100vh;
    overflow-x: hidden;
    font-size: 14px;
    line-height: 1.4;
  }
  body::before {
    content: "";
    position: fixed;
    inset: 0;
    background: repeating-linear-gradient(
      to bottom,
      rgba(0, 0, 0, 0) 0px,
      rgba(0, 0, 0, 0) 2px,
      rgba(0, 18, 4, 0.28) 3px,
      rgba(0, 18, 4, 0.28) 4px
    );
    pointer-events: none;
    z-index: 999;
  }
  .wrap {
    max-width: 960px;
    margin: 0 auto;
    padding: 12px;
  }
  .term-box {
    background: var(--panel);
    border: 1px solid var(--green-dim);
    box-shadow: inset 0 0 18px rgba(51, 255, 102, 0.05);
    padding: 12px;
    margin-bottom: 12px;
  }
  .header-top {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    border-bottom: 1px dashed var(--green-dark);
    padding-bottom: 10px;
    margin-bottom: 10px;
  }
  .title {
    font-size: 1.05rem;
    font-weight: bold;
    text-shadow: var(--glow);
    letter-spacing: 0.04em;
  }
  .cursor {
    display: inline-block;
    width: 8px;
    height: 14px;
    background: var(--green);
    vertical-align: middle;
    animation: blink 1s step-end infinite;
  }
  @keyframes blink { 50% { opacity: 0; } }
  .status-line {
    font-size: 0.78rem;
    color: var(--green-dim);
  }
  .status-line.online { color: var(--green); text-shadow: var(--glow); }
  .auth-row {
    display: flex;
    gap: 6px;
    width: 100%;
  }
  .auth-row input { flex: 1; min-width: 0; }
  input, select {
    background: var(--bg);
    border: 1px solid var(--green-dim);
    color: var(--green);
    padding: 9px 10px;
    font-size: 0.88rem;
    outline: none;
    border-radius: 0;
  }
  input::placeholder { color: var(--green-dark); }
  input:focus, select:focus {
    border-color: var(--green);
    box-shadow: var(--glow);
  }
  button {
    background: var(--panel-alt);
    border: 1px solid var(--green);
    color: var(--green);
    padding: 9px 12px;
    font-size: 0.84rem;
    font-weight: bold;
    cursor: pointer;
    text-transform: uppercase;
    border-radius: 0;
    white-space: nowrap;
    touch-action: manipulation;
  }
  button:active {
    background: var(--green);
    color: var(--bg);
  }
  button.danger {
    border-color: var(--red);
    color: var(--red);
  }
  button.danger:active {
    background: var(--red);
    color: var(--bg);
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
    margin-bottom: 12px;
  }
  @media (min-width: 640px) {
    .kpi-grid { grid-template-columns: repeat(4, 1fr); }
    .auth-row { width: auto; }
  }
  .kpi {
    background: var(--panel);
    border: 1px solid var(--green-dark);
    padding: 10px;
  }
  .kpi-lbl {
    font-size: 0.72rem;
    color: var(--green-dim);
    text-transform: uppercase;
  }
  .kpi-val {
    font-size: 1.25rem;
    font-weight: bold;
    margin-top: 2px;
    text-shadow: var(--glow);
  }
  .sec-title {
    font-size: 0.85rem;
    font-weight: bold;
    color: var(--green);
    margin-bottom: 8px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }
  .quest-banner {
    background: var(--bg);
    border: 1px dashed var(--green-dim);
    padding: 8px 10px;
    margin-bottom: 10px;
    font-size: 0.82rem;
    color: var(--amber);
  }
  .quest-banner.active {
    color: var(--green);
    border-style: solid;
  }
  .quest-grid {
    display: grid;
    grid-template-columns: 1fr;
    gap: 8px;
  }
  @media (min-width: 640px) {
    .quest-grid {
      grid-template-columns: 2fr 1.6fr 0.9fr 1fr auto auto;
    }
  }
  .role-form {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-bottom: 12px;
  }
  .role-btns {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
  }
  @media (min-width: 640px) {
    .role-form { flex-direction: row; }
    .role-form input { flex: 1; }
    .role-btns { display: flex; }
  }
  .chip-group-lbl {
    font-size: 0.74rem;
    color: var(--green-dim);
    margin: 8px 0 5px;
    text-transform: uppercase;
  }
  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    background: var(--bg);
    border: 1px solid var(--green-dim);
    padding: 5px 9px;
    font-size: 0.82rem;
  }
  .chip .del {
    color: var(--red);
    font-weight: bold;
    cursor: pointer;
    padding: 0 3px;
  }
  .controls {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-bottom: 10px;
  }
  .controls-row {
    display: flex;
    gap: 8px;
  }
  .controls-row select { flex: 1; }
  @media (min-width: 640px) {
    .controls { flex-direction: row; }
    .controls input { flex: 2; }
    .controls-row { flex: 1.5; }
  }
  .table-scroll {
    width: 100%;
    overflow-x: auto;
    overflow-y: auto;
    max-height: 62vh;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior: contain;
    border: 1px solid var(--green-dark);
  }
  table {
    width: 100%;
    min-width: 480px;
    border-collapse: collapse;
    font-size: 0.83rem;
  }
  th, td {
    padding: 9px 10px;
    text-align: left;
    border-bottom: 1px solid var(--green-dark);
    white-space: nowrap;
  }
  th {
    background: var(--panel-alt);
    color: var(--green);
    position: sticky;
    top: 0;
    z-index: 2;
    border-bottom: 1px solid var(--green-dim);
    text-transform: uppercase;
    font-size: 0.75rem;
  }
  td.sticky-col, th.sticky-col {
    position: sticky;
    left: 0;
    background: var(--panel);
    z-index: 1;
    border-right: 1px solid var(--green-dark);
  }
  th.sticky-col {
    background: var(--panel-alt);
    z-index: 3;
  }
  tr:active td { background: var(--panel-alt); }
  .badge {
    font-size: 0.72rem;
    padding: 2px 6px;
    border: 1px solid var(--green-dim);
  }
  .badge.adm { border-color: var(--amber); color: var(--amber); }
  .badge.wl { border-color: var(--green); color: var(--green); }
  .badge.idle { border-color: var(--green-dark); color: var(--green-dim); }
  #toast {
    position: fixed;
    bottom: 14px;
    left: 12px;
    right: 12px;
    max-width: 480px;
    margin: 0 auto;
    background: var(--bg);
    border: 1px solid var(--green);
    box-shadow: var(--glow);
    color: var(--green);
    padding: 10px 12px;
    font-size: 0.82rem;
    display: none;
    z-index: 1000;
    text-align: center;
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="term-box">
    <div class="header-top">
      <div>
        <div class="title">&gt; VINLAND AI | SYS_CTRL <span class="cursor"></span></div>
        <div id="hostLine" class="status-line">[LINK: CHECKING BRIDGE...]</div>
      </div>
      <div class="auth-row">
        <input type="password" id="secretInput" placeholder="PASSCODE">
        <button onclick="saveSecret()">[AUTH]</button>
      </div>
    </div>

    <div class="kpi-grid" style="margin-bottom:0;">
      <div class="kpi">
        <div class="kpi-lbl">MEMBERS</div>
        <div class="kpi-val" id="kTotal">--</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">ACTIVE (7D)</div>
        <div class="kpi-val" id="kActive">--</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">0-MSG LURKERS</div>
        <div class="kpi-val" id="kZero">--</div>
      </div>
      <div class="kpi">
        <div class="kpi-lbl">RAM BUFFER</div>
        <div class="kpi-val" id="kBuf">--</div>
      </div>
    </div>
  </div>

  <div class="term-box">
    <div class="sec-title">&gt; DAILY_QUEST | RESETS 05:30 IST (MAX 4/USER)</div>
    <div id="questStatus" class="quest-banner">[STATUS: NO QUEST SET FOR TODAY]</div>
    <div class="quest-grid">
      <input type="text" id="qGame" placeholder="GAME NAME (e.g. Bingo)">
      <select id="qWhere">
        <option value="gc">IN GC / ANYWHERE</option>
        <option value="nogc">DM / PUBLIC / RANKED</option>
      </select>
      <input type="number" id="qCount" min="1" max="5" value="2" placeholder="GAMES">
      <input type="number" id="qPlayers" min="2" max="20" placeholder="MIN P (AUTO)">
      <button onclick="saveQuest()">[SET QUEST]</button>
      <button class="danger" onclick="clearQuest()">[CLEAR]</button>
    </div>
  </div>

  <div class="term-box">
    <div class="sec-title">&gt; ACCESS_CONTROL | ADMINS &amp; WHITELIST</div>
    <div class="role-form">
      <input type="text" id="roleInput" placeholder="ENTER PLATO USERNAME...">
      <div class="role-btns">
        <button onclick="modifyRole('add_admin')">+ ADD ADMIN</button>
        <button onclick="modifyRole('add_whitelist')">+ WHITELIST</button>
      </div>
    </div>

    <div class="chip-group-lbl">[ADMINS LIST]</div>
    <div class="chips" id="adminChips"></div>

    <div class="chip-group-lbl">[WHITELISTED / PROTECTED]</div>
    <div class="chips" id="wlChips"></div>
  </div>

  <div class="term-box">
    <div class="sec-title">&gt; MEMBER_LOG | RESETS TUE 17:00 IST</div>
    <div class="controls">
      <input type="text" id="searchBox" placeholder="FILTER USERNAME..." oninput="renderTable()">
      <div class="controls-row">
        <select id="filterSelect" onchange="renderTable()">
          <option value="all">ALL USERS</option>
          <option value="active">ACTIVE</option>
          <option value="inactive">INACTIVE</option>
          <option value="protected">ADMIN(WL)</option>
        </select>
        <button onclick="loadData()">[REFRESH]</button>
      </div>
    </div>

    <div class="table-scroll">
      <table>
        <thead>
          <tr>
            <th class="sticky-col"># &nbsp;USERNAME</th>
            <th>ROLE</th>
            <th>WEEK</th>
            <th>TOTAL</th>
            <th>LAST SEEN</th>
          </tr>
        </thead>
        <tbody id="memberRows"></tbody>
      </table>
    </div>
  </div>
</div>

<div id="toast"></div>

<script>
  let stateData = { members: [], admins: [], whitelist: [], daily_quest: null };
  document.getElementById('secretInput').value = localStorage.getItem('vins_secret') || '';

  function toast(msg) {
    const el = document.getElementById('toast');
    el.textContent = '> ' + msg;
    el.style.display = 'block';
    clearTimeout(window._tt);
    window._tt = setTimeout(() => el.style.display = 'none', 3000);
  }

  function saveSecret() {
    localStorage.setItem('vins_secret', document.getElementById('secretInput').value.trim());
    toast('PASSCODE STORED IN LOCAL TERMINAL');
    loadData();
  }

  function getHeaders() {
    return {
      'Content-Type': 'application/json',
      'X-Admin-Secret': localStorage.getItem('vins_secret') || ''
    };
  }

  function timeAgo(ts) {
    if (!ts) return 'NEVER';
    const diff = Math.floor(Date.now() / 1000 - ts);
    if (diff < 60) return diff + 'S AGO';
    if (diff < 3600) return Math.floor(diff / 60) + 'M AGO';
    if (diff < 86400) return Math.floor(diff / 3600) + 'H AGO';
    return Math.floor(diff / 86400) + 'D AGO';
  }

  async function loadData() {
    try {
      const res = await fetch('/api/dashboard');
      const data = await res.json();
      stateData = data;

      document.getElementById('kTotal').textContent = data.members.length;
      document.getElementById('kActive').textContent = data.members.filter(m => m.weekly_msgs > 0).length;
      document.getElementById('kZero').textContent = data.members.filter(m => m.weekly_msgs === 0).length;
      document.getElementById('kBuf').textContent = data.buffered_updates;

      const hl = document.getElementById('hostLine');
      if (data.host_online) {
        hl.className = 'status-line online';
        hl.textContent = `[LINK: ONLINE | HOST=${data.active_host}]`;
      } else {
        hl.className = 'status-line';
        hl.textContent = data.active_host
          ? `[LINK: IDLE | LAST_HOST=${data.active_host}]`
          : '[LINK: STANDBY | AWAITING PHONE]';
      }

      const qs = document.getElementById('questStatus');
      if (data.daily_quest && data.daily_quest.game) {
        const q = data.daily_quest;
        const modeLabel = q.in_gc ? 'COMPLETABLE IN GC' : 'OUTSIDE GC ONLY (DM/PUBLIC/RANKED)';
        qs.className = 'quest-banner active';
        qs.textContent = `[ACTIVE QUEST: ${q.game.toUpperCase()} | ${q.num_games} GAME(S) | ${q.min_players}P | ${modeLabel}]`;
      } else {
        qs.className = 'quest-banner';
        qs.textContent = '[STATUS: NO QUEST SET FOR TODAY | REFRESHES 05:30 IST]';
      }

      renderChips();
      renderTable();
    } catch (e) {
      toast('ERR: FAILED TO FETCH TELEMETRY');
    }
  }

  async function saveQuest() {
    const game = document.getElementById('qGame').value.trim();
    const in_gc = document.getElementById('qWhere').value === 'gc';
    const num_games = parseInt(document.getElementById('qCount').value || '2', 10);
    const rawPlayers = document.getElementById('qPlayers').value.trim();
    const min_players = rawPlayers ? parseInt(rawPlayers, 10) : null;

    if (!game) return toast('ENTER QUEST GAME NAME');

    try {
      const res = await fetch('/api/admin/quest', {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify({ op: 'set', game, num_games, min_players, in_gc })
      });
      const data = await res.json();
      if (!res.ok) return toast(data.detail || 'ACCESS DENIED');
      toast(data.message || 'QUEST UPDATED');
      loadData();
    } catch (e) {
      toast('ERR: FAILED TO SET QUEST');
    }
  }

  async function clearQuest() {
    try {
      const res = await fetch('/api/admin/quest', {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify({ op: 'clear' })
      });
      const data = await res.json();
      if (!res.ok) return toast(data.detail || 'ACCESS DENIED');
      document.getElementById('qGame').value = '';
      document.getElementById('qPlayers').value = '';
      toast(data.message || 'QUEST CLEARED');
      loadData();
    } catch (e) {
      toast('ERR: FAILED TO CLEAR QUEST');
    }
  }

  function renderChips() {
    document.getElementById('adminChips').innerHTML = stateData.admins.map(u =>
      `<div class="chip"><span>${u}</span><span class="del" onclick="runRoleOp('remove_admin', '${u}')">[X]</span></div>`
    ).join('');

    document.getElementById('wlChips').innerHTML = stateData.whitelist.map(u =>
      `<div class="chip"><span>${u}</span><span class="del" onclick="runRoleOp('remove_whitelist', '${u}')">[X]</span></div>`
    ).join('');
  }

  function renderTable() {
    const q = document.getElementById('searchBox').value.toLowerCase().trim();
    const filter = document.getElementById('filterSelect').value;
    const adminsSet = new Set(stateData.admins.map(x => x.toLowerCase()));
    const wlSet = new Set(stateData.whitelist.map(x => x.toLowerCase()));

    const filtered = stateData.members.filter(m => {
      const low = m.username.toLowerCase();
      if (q && !low.includes(q)) return false;
      if (filter === 'active' && m.weekly_msgs <= 0) return false;
      if (filter === 'inactive' && m.weekly_msgs > 0) return false;
      if (filter === 'protected' && !adminsSet.has(low) && !wlSet.has(low)) return false;
      return true;
    });

    document.getElementById('memberRows').innerHTML = filtered.map((m, i) => {
      const low = m.username.toLowerCase();
      let badge = '<span class="badge idle">MEMBER</span>';
      if (adminsSet.has(low)) badge = '<span class="badge adm">ADMIN</span>';
      else if (wlSet.has(low)) badge = '<span class="badge wl">WHITELIST</span>';

      return `<tr>
        <td class="sticky-col">${String(i + 1).padStart(2, '0')}. <b>${m.username}</b></td>
        <td>${badge}</td>
        <td><b>${m.weekly_msgs}</b></td>
        <td>${m.total_msgs}</td>
        <td>${timeAgo(m.last_seen)}</td>
      </tr>`;
    }).join('');
  }

  async function runRoleOp(op, target) {
    try {
      const res = await fetch('/api/admin/role', {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify({ op, target })
      });
      const data = await res.json();
      if (!res.ok) {
        toast(data.detail || 'ACCESS DENIED');
        return;
      }
      toast(data.message || 'OK');
      loadData();
    } catch (e) {
      toast('ERR: COMMAND FAILED');
    }
  }

  function modifyRole(op) {
    const inp = document.getElementById('roleInput');
    const val = inp.value.replace(/^@/, '').trim();
    if (!val) return toast('ENTER A USERNAME FIRST');
    inp.value = '';
    runRoleOp(op, val);
  }

  loadData();
  setInterval(loadData, 15000);
</script>
</body>
</html>
"""


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def dashboard_ui():
    return DASHBOARD_HTML


@app.get("/health")
def health():
    tracked = members_col.count_documents({}) if members_col is not None else 0
    return {
        "status": "online",
        "bot": BOT_NAME,
        "mongo_connected": members_col is not None,
        "tracked_members": tracked,
        "buffered_users": len(pending_updates),
    }


@app.get("/api/dashboard")
def api_dashboard():
    cfg = get_config()
    members = []
    if members_col is not None:
        members = list(members_col.find({}, {"_id": 0}).sort([("weekly_msgs", -1), ("username", 1)]))

    now = time.time()
    host_online = bool(active_host["device_id"] and (now - active_host["last_seen"]) <= HOST_TIMEOUT_SEC)

    return {
        "bot": BOT_NAME,
        "active_host": active_host["device_id"],
        "host_online": host_online,
        "admins": cfg.get("admins", []),
        "whitelist": cfg.get("whitelist", []),
        "daily_quest": cfg.get("daily_quest"),
        "members": members,
        "buffered_updates": len(pending_updates),
    }


@app.post("/api/admin/quest")
def api_admin_quest(payload: QuestPayload, x_admin_secret: str = Header(default="")):
    verify_admin_token(x_admin_secret)
    if config_col is None:
        raise HTTPException(status_code=503, detail="MONGODB NOT CONNECTED")

    if payload.op == "clear":
        save_daily_quest(None, set_by="Dashboard")
        return {"status": "ok", "message": "DAILY QUEST CLEARED"}

    game = payload.game.strip()
    if not game:
        raise HTTPException(status_code=400, detail="GAME NAME REQUIRED")

    num_games = max(1, min(5, int(payload.num_games or 2)))
    min_players = infer_min_players(game, payload.min_players)
    saved = save_daily_quest(
        {
            "game": game,
            "num_games": num_games,
            "min_players": min_players,
            "in_gc": payload.in_gc,
        },
        set_by="Dashboard",
    )
    return {
        "status": "ok",
        "message": f"QUEST SET: {saved['game'].upper()} ({saved['num_games']}X, {saved['min_players']}P)",
    }


@app.post("/api/admin/role")
def api_admin_role(payload: RoleOpPayload, x_admin_secret: str = Header(default="")):
    verify_admin_token(x_admin_secret)
    if config_col is None:
        raise HTTPException(status_code=503, detail="MONGODB NOT CONNECTED")

    ensure_db_initialized_and_check_reset()
    op = payload.op
    target = payload.target.lstrip("@").strip()
    if not target:
        raise HTTPException(status_code=400, detail="USERNAME REQUIRED")

    cfg = get_config()

    if op == "add_admin":
        if not any(u.lower() == target.lower() for u in cfg.get("admins", [])):
            config_col.update_one(
                {"_id": "bot_config"},
                {"$addToSet": {"admins": target, "whitelist": target}},
                upsert=True,
            )
        return {"status": "ok", "message": f"ADDED {target} TO ADMINS & WHITELIST"}

    if op == "remove_admin":
        existing = next((u for u in cfg.get("admins", []) if u.lower() == target.lower()), None)
        if existing:
            config_col.update_one({"_id": "bot_config"}, {"$pull": {"admins": existing}})
        return {"status": "ok", "message": f"REMOVED {target} FROM ADMINS"}

    if op == "add_whitelist":
        if not any(u.lower() == target.lower() for u in cfg.get("whitelist", [])):
            config_col.update_one(
                {"_id": "bot_config"},
                {"$addToSet": {"whitelist": target}},
                upsert=True,
            )
        return {"status": "ok", "message": f"PROTECTED {target} IN WHITELIST"}

    if op == "remove_whitelist":
        existing = next((u for u in cfg.get("whitelist", []) if u.lower() == target.lower()), None)
        if existing:
            config_col.update_one({"_id": "bot_config"}, {"$pull": {"whitelist": existing}})
        return {"status": "ok", "message": f"REMOVED {target} FROM WHITELIST"}

    raise HTTPException(status_code=400, detail="INVALID OPERATION")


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

    gotd_msg, gotd_action = check_hourly_gotd_trigger()
    daily_sync_action = {"type": "sync_members"} if should_trigger_daily_member_sync() else None
    scheduled_action = gotd_action or daily_sync_action

    if not event.is_trigger:
        if gotd_msg:
            paginated = paginate_reply(gotd_msg)
            return {
                "reply": paginated[0] if paginated else None,
                "replies": paginated,
                "action": scheduled_action,
                "status": "gotd_scheduled",
            }
        return {
            "reply": None,
            "replies": [],
            "action": scheduled_action,
            "status": "logged",
        }

    if is_on_cooldown(event.text):
        return {
            "reply": None,
            "replies": [],
            "action": scheduled_action,
            "status": "cooldown",
        }

    raw_reply, action = process_command(event.sender, event.text)
    final_action = action or scheduled_action

    if not raw_reply and not final_action:
        return {"reply": None, "replies": [], "action": None, "status": "ignored"}

    if gotd_msg and raw_reply:
        raw_reply = f"{raw_reply}\n{gotd_msg}"
    elif gotd_msg and not raw_reply:
        raw_reply = gotd_msg

    paginated = paginate_reply(raw_reply) if raw_reply else []
    if raw_reply:
        chat_history.append(f"{BOT_NAME}: {raw_reply}")

    return {
        "reply": paginated[0] if paginated else None,
        "replies": paginated,
        "action": final_action,
        "status": "ok",
    }
