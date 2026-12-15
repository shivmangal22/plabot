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
BOT_ALIASES = ("vinlandbot")
PREFIX = "!"
BOT_TAG_PREFIX = "VinAI •"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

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

chat_history = deque(maxlen=20)
recent_wyr = deque(maxlen=15)
recently_triggered = {}
COOLDOWN_SEC = 10.0

active_host = {"device_id": None, "last_seen": 0.0}
HOST_TIMEOUT_SEC = 12.0

# --- Queue for Web Dashboard -> Phone Bridge Actions ---
web_action_queue = deque(maxlen=25)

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


class AdminOpPayload(BaseModel):
    op: str
    targets: list[str] = []
    target: str = ""


def verify_admin_token(x_admin_secret: str):
    valid_secrets = {s for s in (ADMIN_SECRET, BOT_SECRET) if s}
    if valid_secrets and x_admin_secret not in valid_secrets:
        raise HTTPException(status_code=401, detail="Invalid admin passcode")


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
        f"You are {BOT_NAME}, a witty, flirty-yet-funny, playful, cute, and mannered group chat bot in a Plato gaming GC. "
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

    if cmd in ("stats", "top"):
        if members_col is None:
            return "MongoDB not connected yet.", None
        flush_activity_buffer(force=True)
        if arg:
            target = arg.lstrip("@").strip()
            doc = members_col.find_one({"_id": target.lower()})
            if not doc:
                return f"No record for {target} yet.", None
            return f"\n📊 {doc['username']}: {doc.get('weekly_msgs', 0)} msgs this week ({doc.get('total_msgs', 0)} all-time).", None

        top_docs = list(members_col.find().sort("weekly_msgs", -1).limit(10))
        if not top_docs:
            return "No weekly messages tracked yet!", None
        board = ", ".join(f"{i}. {d['username']} ({d.get('weekly_msgs', 0)})" for i, d in enumerate(top_docs, 1))
        return f"🏆 Weekly messages Top 10:\n{board}", None

    if cmd == "admins":
        cfg = get_config()
        return f"👑 Admins:\n{', '.join(cfg.get('admins', []))}", None

    if cmd == "syncmembers":
        if not is_admin(sender):
            return "Only admins can trigger a full GC member sync.", None
        return "🔄 Scanning Group Details to sync new members into List...", {"type": "sync_members"}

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
        return f"💘💘💘\n{a} x {b} = {score}%\n({vibe})", None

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


# ==============================================================================
# WEB UI & ADMIN CONTROL PANEL ENDPOINTS
# ==============================================================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vinland AI • Admin Console</title>
<style>
  :root {
    --bg: #0b0e14; --card: #131822; --card2: #1a2130; --border: #252e42;
    --text: #e6edf7; --muted: #8b98b3; --accent: #6366f1; --accent-h: #4f46e5;
    --green: #10b981; --red: #ef4444; --amber: #f59e0b;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: var(--bg); color: var(--text); padding: 16px; max-width: 1120px; margin: 0 auto; line-height: 1.45; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 18px; padding-bottom: 14px; border-bottom: 1px solid var(--border); }
  .brand { display: flex; align-items: center; gap: 10px; }
  .dot { width: 11px; height: 11px; border-radius: 50%; background: var(--green); box-shadow: 0 0 10px var(--green); }
  .dot.offline { background: var(--red); box-shadow: 0 0 10px var(--red); }
  h1 { font-size: 1.25rem; font-weight: 700; letter-spacing: -0.02em; }
  .badge { font-size: 0.75rem; padding: 3px 9px; border-radius: 999px; background: var(--card2); border: 1px solid var(--border); color: var(--muted); }
  .auth-bar { display: flex; gap: 8px; align-items: center; }
  input, select { background: var(--card2); border: 1px solid var(--border); color: var(--text); padding: 8px 11px; border-radius: 8px; font-size: 0.88rem; outline: none; }
  input:focus { border-color: var(--accent); }
  button { background: var(--accent); color: #fff; border: none; padding: 8px 13px; border-radius: 8px; font-size: 0.85rem; font-weight: 600; cursor: pointer; transition: 0.15s; white-space: nowrap; }
  button:hover { background: var(--accent-h); }
  button.sec { background: var(--card2); border: 1px solid var(--border); color: var(--text); }
  button.sec:hover { border-color: var(--accent); }
  button.danger { background: rgba(239,68,68,0.16); border: 1px solid rgba(239,68,68,0.45); color: #fca5a5; }
  button.danger:hover { background: var(--red); color: #fff; }
  button.warn { background: rgba(245,158,11,0.16); border: 1px solid rgba(245,158,11,0.45); color: #fcd34d; }
  button.warn:hover { background: var(--amber); color: #111; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .stat { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }
  .stat .label { font-size: 0.76rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .stat .val { font-size: 1.45rem; font-weight: 700; margin-top: 4px; }
  .panels { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 18px; }
  @media (max-width: 780px) { .panels { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
  .card h2 { font-size: 0.98rem; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; }
  .row-form { display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
  .row-form input { flex: 1; min-width: 150px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .chip { display: inline-flex; align-items: center; gap: 6px; background: var(--card2); border: 1px solid var(--border); padding: 4px 10px; border-radius: 999px; font-size: 0.8rem; }
  .chip span.x { color: var(--red); cursor: pointer; font-weight: bold; }
  .toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
  .table-wrap { overflow-x: auto; max-height: 460px; overflow-y: auto; border: 1px solid var(--border); border-radius: 10px; }
  table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
  th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); }
  th { background: var(--card2); color: var(--muted); font-weight: 600; position: sticky; top: 0; z-index: 1; }
  tr:hover td { background: rgba(255,255,255,0.02); }
  .tag { font-size: 0.72rem; padding: 2px 7px; border-radius: 6px; font-weight: 600; }
  .tag.admin { background: rgba(99,102,241,0.2); color: #a5b4fc; }
  .tag.wl { background: rgba(16,185,129,0.2); color: #6ee7b7; }
  .tag.zero { background: rgba(239,68,68,0.18); color: #fca5a5; }
  .chat-box { max-height: 210px; overflow-y: auto; font-size: 0.82rem; background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px; display: flex; flex-direction: column; gap: 6px; }
  .chat-line { color: var(--muted); }
  .chat-line b { color: var(--text); }
  #toast { position: fixed; bottom: 18px; right: 18px; background: #1e293b; border: 1px solid var(--accent); color: #fff; padding: 10px 16px; border-radius: 10px; font-size: 0.86rem; box-shadow: 0 10px 25px rgba(0,0,0,0.45); display: none; z-index: 99; }
</style>
</head>
<body>
  <header>
    <div class="brand">
      <div id="statusDot" class="dot"></div>
      <h1>Vinland AI Console</h1>
      <span id="hostBadge" class="badge">Connecting...</span>
    </div>
    <div class="auth-bar">
      <input type="password" id="secretInput" placeholder="Admin / Bot Secret">
      <button onclick="saveSecret()">Unlock</button>
    </div>
  </header>

  <div class="grid">
    <div class="stat"><div class="label">Tracked Members</div><div class="val" id="sMembers">-</div></div>
    <div class="stat"><div class="label">Active This Week</div><div class="val" id="sActive">-</div></div>
    <div class="stat"><div class="label">Zero-Msg Lurkers</div><div class="val" id="sZero">-</div></div>
    <div class="stat"><div class="label">RAM Buffer / Queue</div><div class="val" id="sBuf">-</div></div>
  </div>

  <div class="panels">
    <div class="card">
      <h2>Quick Admin Actions</h2>
      <div class="row-form">
        <input type="text" id="kickInput" placeholder="Kick user(s): @user1 @user2">
        <button class="danger" onclick="queueKickFromInput()">Queue Kick</button>
      </div>
      <div class="row-form">
        <button class="sec" onclick="runOp('sync_members')">🔄 Sync GC Roster</button>
        <button class="sec" onclick="runOp('flush')">💾 Flush RAM Buffer</button>
        <button class="warn" onclick="confirmWeeklyReset()">♻️ Reset Weekly Counts</button>
      </div>
      <div style="margin-top:12px;">
        <div class="label" style="font-size:0.75rem;color:var(--muted);margin-bottom:6px;">Recent Live GC Feed</div>
        <div class="chat-box" id="chatFeed">Loading chat feed...</div>
      </div>
    </div>

    <div class="card">
      <h2>Admins & Whitelist</h2>
      <div class="row-form">
        <input type="text" id="roleInput" placeholder="Username (e.g. Malloc)">
        <button onclick="modifyRole('add_admin')">+ Admin</button>
        <button class="sec" onclick="modifyRole('add_whitelist')">+ Whitelist</button>
      </div>
      <div style="font-size:0.78rem;color:var(--muted);margin-top:6px;">Bot Admins</div>
      <div class="chips" id="adminChips"></div>
      <div style="font-size:0.78rem;color:var(--muted);margin-top:12px;">Whitelisted (Kick-Protected)</div>
      <div class="chips" id="wlChips"></div>
    </div>
  </div>

  <div class="card">
    <div class="toolbar">
      <h2>Member Activity Leaderboard (Resets Tue 5:00 PM IST)</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input type="text" id="searchBox" placeholder="Search username..." oninput="renderTable()">
        <select id="filterSelect" onchange="renderTable()">
          <option value="all">All Members</option>
          <option value="active">Active (&ge;1 msg)</option>
          <option value="inactive">Inactive (0 msgs)</option>
          <option value="protected">Admins & Whitelist</option>
        </select>
        <button class="sec" onclick="loadData()">Refresh</button>
      </div>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Username</th>
            <th>Role</th>
            <th>Weekly Msgs</th>
            <th>All-Time</th>
            <th>Last Seen</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody id="memberRows"></tbody>
      </table>
    </div>
  </div>

  <div id="toast"></div>

<script>
  let stateData = { members: [], admins: [], whitelist: [], chat: [] };
  document.getElementById('secretInput').value = localStorage.getItem('vins_secret') || '';

  function toast(msg) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.style.display = 'block';
    clearTimeout(window._tt);
    window._tt = setTimeout(() => el.style.display = 'none', 3200);
  }

  function saveSecret() {
    localStorage.setItem('vins_secret', document.getElementById('secretInput').value.trim());
    toast('Passcode saved!');
    loadData();
  }

  function getHeaders() {
    return {
      'Content-Type': 'application/json',
      'X-Admin-Secret': localStorage.getItem('vins_secret') || ''
    };
  }

  function timeAgo(ts) {
    if (!ts) return 'Never seen';
    const diff = Math.floor(Date.now() / 1000 - ts);
    if (diff < 60) return diff + 's ago';
    if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    return Math.floor(diff / 86400) + 'd ago';
  }

  async function loadData() {
    try {
      const res = await fetch('/api/dashboard');
      const data = await res.json();
      stateData = data;

      document.getElementById('sMembers').textContent = data.members.length;
      document.getElementById('sActive').textContent = data.members.filter(m => m.weekly_msgs > 0).length;
      document.getElementById('sZero').textContent = data.members.filter(m => m.weekly_msgs === 0).length;
      document.getElementById('sBuf').textContent = `${data.buffered_updates} / ${data.queued_actions}`;

      const dot = document.getElementById('statusDot');
      const hb = document.getElementById('hostBadge');
      if (data.host_online) {
        dot.classList.remove('offline');
        hb.textContent = `Phone Live: ${data.active_host}`;
      } else {
        dot.classList.add('offline');
        hb.textContent = data.active_host ? `Host Idle (${data.active_host})` : 'No Phone Connected';
      }

      renderChips();
      renderChat();
      renderTable();
    } catch (e) {
      toast('Failed to load dashboard data');
    }
  }

  function renderChips() {
    const aWrap = document.getElementById('adminChips');
    aWrap.innerHTML = stateData.admins.map(u =>
      `<div class="chip">👑 ${u} <span class="x" onclick="runOp('remove_admin', '${u}')">&times;</span></div>`
    ).join('');

    const wWrap = document.getElementById('wlChips');
    wWrap.innerHTML = stateData.whitelist.map(u =>
      `<div class="chip">🛡️ ${u} <span class="x" onclick="runOp('remove_whitelist', '${u}')">&times;</span></div>`
    ).join('');
  }

  function renderChat() {
    const box = document.getElementById('chatFeed');
    if (!stateData.chat.length) {
      box.innerHTML = '<div class="chat-line">No recent chat messages buffered.</div>';
      return;
    }
    box.innerHTML = stateData.chat.slice().reverse().map(line => {
      const idx = line.indexOf(':');
      if (idx === -1) return `<div class="chat-line">${line}</div>`;
      return `<div class="chat-line"><b>${line.slice(0, idx)}:</b> ${line.slice(idx + 1)}</div>`;
    }).join('');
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

    const tbody = document.getElementById('memberRows');
    tbody.innerHTML = filtered.map((m, i) => {
      const low = m.username.toLowerCase();
      const isAdm = adminsSet.has(low);
      const isWl = wlSet.has(low);
      let roleBadge = '<span class="badge">Member</span>';
      if (isAdm) roleBadge = '<span class="tag admin">Admin</span>';
      else if (isWl) roleBadge = '<span class="tag wl">Whitelisted</span>';
      else if (m.weekly_msgs === 0) roleBadge = '<span class="tag zero">Inactive</span>';

      const wlBtn = isWl
        ? `<button class="sec" onclick="runOp('remove_whitelist', '${m.username}')">Unprotect</button>`
        : `<button class="sec" onclick="runOp('add_whitelist', '${m.username}')">Protect</button>`;
      const kickBtn = (isAdm || isWl)
        ? ''
        : `<button class="danger" onclick="queueSingleKick('${m.username}')">Kick</button>`;

      return `<tr>
        <td>${i + 1}</td>
        <td><b>${m.username}</b></td>
        <td>${roleBadge}</td>
        <td><b>${m.weekly_msgs}</b></td>
        <td>${m.total_msgs}</td>
        <td>${timeAgo(m.last_seen)}</td>
        <td style="display:flex;gap:6px;">${wlBtn}${kickBtn}</td>
      </tr>`;
    }).join('');
  }

  async function runOp(op, target = '', targets = []) {
    try {
      const res = await fetch('/api/admin/op', {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify({ op, target, targets })
      });
      const data = await res.json();
      if (!res.ok) {
        toast('Error: ' + (data.detail || 'Unauthorized'));
        return;
      }
      toast(data.message || 'Done!');
      loadData();
    } catch (e) {
      toast('Request failed');
    }
  }

  function modifyRole(op) {
    const inp = document.getElementById('roleInput');
    const val = inp.value.replace(/^@/, '').trim();
    if (!val) return toast('Enter a username first');
    inp.value = '';
    runOp(op, val);
  }

  function queueKickFromInput() {
    const inp = document.getElementById('kickInput');
    const users = inp.value.split(/\\s+/).map(u => u.replace(/^@/, '').trim()).filter(Boolean);
    if (!users.length) return toast('Enter at least one username');
    if (!confirm(`Queue kick for: ${users.join(', ')}?`)) return;
    inp.value = '';
    runOp('kick', '', users);
  }

  function queueSingleKick(username) {
    if (!confirm(`Queue kick for ${username} on the phone bridge?`)) return;
    runOp('kick', '', [username]);
  }

  function confirmWeeklyReset() {
    if (!confirm('Reset ALL weekly message counters to 0 right now?')) return;
    runOp('reset_weekly');
  }

  loadData();
  setInterval(loadData, 15000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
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
        docs = list(members_col.find({}, {"_id": 0}).sort([("weekly_msgs", -1), ("username", 1)]))
        members = docs

    now = time.time()
    host_online = bool(active_host["device_id"] and (now - active_host["last_seen"]) <= HOST_TIMEOUT_SEC)

    return {
        "bot": BOT_NAME,
        "active_host": active_host["device_id"],
        "host_online": host_online,
        "admins": cfg.get("admins", []),
        "whitelist": cfg.get("whitelist", []),
        "members": members,
        "chat": list(chat_history),
        "buffered_updates": len(pending_updates),
        "queued_actions": len(web_action_queue),
    }


@app.post("/api/admin/op")
def api_admin_op(payload: AdminOpPayload, x_admin_secret: str = Header(default="")):
    verify_admin_token(x_admin_secret)
    if config_col is None or members_col is None:
        raise HTTPException(status_code=503, detail="MongoDB not connected")

    ensure_db_initialized_and_check_reset()
    op = payload.op
    target = payload.target.lstrip("@").strip()

    if op == "kick":
        clean_targets = [t.lstrip("@").strip() for t in payload.targets if t.strip()]
        if not clean_targets:
            raise HTTPException(status_code=400, detail="No targets provided")
        web_action_queue.append({"type": "kick", "targets": clean_targets})
        return {"status": "ok", "message": f"Queued kick for {', '.join(clean_targets)} (runs on next phone ping)"}

    if op == "sync_members":
        web_action_queue.append({"type": "sync_members"})
        return {"status": "ok", "message": "Queued GC roster sync on phone bridge!"}

    if op == "flush":
        flush_activity_buffer(force=True)
        return {"status": "ok", "message": "Flushed RAM buffer to MongoDB!"}

    if op == "reset_weekly":
        members_col.update_many({}, {"$set": {"weekly_msgs": 0}})
        config_col.update_one({"_id": "bot_config"}, {"$set": {"last_reset_ts": time.time()}})
        return {"status": "ok", "message": "All weekly message counters reset to 0!"}

    if op == "add_admin" and target:
        config_col.update_one(
            {"_id": "bot_config"},
            {"$addToSet": {"admins": target, "whitelist": target}},
            upsert=True,
        )
        return {"status": "ok", "message": f"Added {target} as Admin & Whitelisted"}

    if op == "remove_admin" and target:
        config_col.update_one({"_id": "bot_config"}, {"$pull": {"admins": target}})
        return {"status": "ok", "message": f"Removed {target} from Admins"}

    if op == "add_whitelist" and target:
        config_col.update_one({"_id": "bot_config"}, {"$addToSet": {"whitelist": target}}, upsert=True)
        return {"status": "ok", "message": f"Protected {target} in Whitelist"}

    if op == "remove_whitelist" and target:
        config_col.update_one({"_id": "bot_config"}, {"$pull": {"whitelist": target}})
        return {"status": "ok", "message": f"Removed {target} from Whitelist"}

    raise HTTPException(status_code=400, detail="Unknown operation")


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

    # Heartbeat ping from client.py when chat is quiet (delivers queued web dashboard actions)
    if event.sender == "__heartbeat__":
        queued = web_action_queue.popleft() if web_action_queue else None
        return {"reply": None, "replies": [], "action": queued, "status": "heartbeat"}

    buffer_activity(event.sender)
    chat_history.append(f"{event.sender}: {event.text}")

    queued_web_action = web_action_queue.popleft() if web_action_queue else None
    daily_sync_action = {"type": "sync_members"} if should_trigger_daily_member_sync() else None

    if not event.is_trigger:
        return {
            "reply": None,
            "replies": [],
            "action": queued_web_action or daily_sync_action,
            "status": "logged",
        }

    if is_on_cooldown(event.text):
        return {
            "reply": None,
            "replies": [],
            "action": queued_web_action or daily_sync_action,
            "status": "cooldown",
        }

    raw_reply, action = process_command(event.sender, event.text)
    final_action = action or queued_web_action or daily_sync_action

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
