import os
import queue
import socket
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter, deque
import requests
import uiautomator2 as u2

# 1. Your live Render URL and secret
RAW_SERVER_URL = os.getenv("RENDER_SERVER_URL", "https://vins-bot.onrender.com/event").strip().rstrip("/")
BASE_SERVER_URL = RAW_SERVER_URL[:-6] if RAW_SERVER_URL.endswith("/event") else RAW_SERVER_URL
SERVER_URL = f"{BASE_SERVER_URL}/event"
SYNC_URL = f"{BASE_SERVER_URL}/sync_members"
BOT_SECRET = os.getenv("BOT_SECRET", "26vins12ang14")

# 2. Exact Plato display name logged into this phone
MY_PLATO_USERNAME = (os.getenv("MY_PLATO_USERNAME") or "VinlandBot").strip()

BOT_ALIASES = ("vinlandbot", "vinland ai", "vins")
PREFIX = "!"
BOT_TAG_PREFIX = "VinAI •"
DEVICE_ID = socket.gethostname()

d = u2.connect()
d.settings["wait_timeout"] = 1.0
d.settings["operation_delay"] = (0, 0)

bot_sent_texts = deque(maxlen=100)
command_queue = queue.Queue()
ui_lock = threading.Lock()
prev_visible_texts = []

cached_ui = {
    "chat_box_xy": (540, 1400),
    "send_btn_xy": (1019, 1574),
    "header_xy": (540, 140),
}


def parse_bounds(bounds_str: str):
    nums = bounds_str.replace("][", ",").strip("[]").split(",")
    return tuple(map(int, nums))


def center_of(bounds_tuple):
    x1, y1, x2, y2 = bounds_tuple
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def plato_alpha_key(name: str) -> tuple:
    """Orders underscores first, then digits, then case-insensitive letters."""
    res = []
    for ch in name.lower():
        if ch == "_":
            res.append((0, ch))
        elif ch.isdigit():
            res.append((1, ch))
        elif ch.isalpha():
            res.append((2, ch))
        else:
            res.append((3, ch))
    return tuple(res)


def calibrate_ui():
    """Dynamically detects chat box, send button, and top GC header coordinates."""
    chat_box = d(resourceId="com.plato.android:id/plato_conversation_chat_box")
    if chat_box.exists(timeout=1.5):
        chat_box.click()
        time.sleep(0.35)

    root = ET.fromstring(d.dump_hierarchy())
    cb = root.find(".//node[@resource-id='com.plato.android:id/plato_conversation_chat_box']")
    if cb is not None and cb.attrib.get("bounds"):
        cached_ui["chat_box_xy"] = center_of(parse_bounds(cb.attrib["bounds"]))

    sb = root.find(".//node[@resource-id='com.plato.android:id/plato_button_send']")
    if sb is not None and sb.attrib.get("bounds"):
        cached_ui["send_btn_xy"] = center_of(parse_bounds(sb.attrib["bounds"]))

    w, _ = d.window_size()
    cached_ui["header_xy"] = (w // 2, 135)
    my_lower = MY_PLATO_USERNAME.lower()
    for node in root.iter("node"):
        b = node.attrib.get("bounds") or ""
        txt = (node.attrib.get("text") or "").strip()
        if b and txt and txt.lower() != my_lower:
            x1, y1, x2, y2 = parse_bounds(b)
            if 50 <= y1 <= 200 and x1 > 100 and x2 < (w - 100):
                cached_ui["header_xy"] = center_of((x1, y1, x2, y2))
                break


def recover_if_modal_open():
    chat_box = d(resourceId="com.plato.android:id/plato_conversation_chat_box")
    if not chat_box.exists(timeout=0.15):
        d.press("back")
        time.sleep(0.2)
        if chat_box.exists(timeout=0.5):
            d.click(*cached_ui["chat_box_xy"])
            time.sleep(0.2)


def ensure_on_chat_screen() -> bool:
    for _ in range(3):
        if d(resourceId="com.plato.android:id/plato_conversation_chat_box").exists(timeout=0.3):
            return True
        d.press("back")
        time.sleep(0.35)
    return False


def open_group_details() -> bool:
    if d(text="Group Details").exists(timeout=0.2):
        return True
    d.click(*cached_ui["header_xy"])
    return d(text="Group Details").wait(timeout=2.5)


def kick_single_member(target_username: str) -> bool:
    target_clean = (target_username or "").lstrip("@").strip()
    if not target_clean or target_clean.lower() == MY_PLATO_USERNAME.lower():
        return False

    target_key = plato_alpha_key(target_clean)
    w, h = d.window_size()
    last_xml = ""
    stale_scrolls = 0
    seen_regular_section = False

    for _ in range(45):
        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        nodes = list(root.iter("node"))
        passed_target_alphabetically = False

        for i, node in enumerate(nodes):
            txt = (node.attrib.get("text") or "").strip()
            bounds_str = node.attrib.get("bounds") or ""
            if not txt or not bounds_str:
                continue

            if txt.lower() == target_clean.lower():
                x1, y1, x2, y2 = parse_bounds(bounds_str)
                if 200 <= y1 <= (h - 140):
                    d.click((x1 + x2) // 2, (y1 + y2) // 2)
                    time.sleep(0.45)

                    remove_btn = d(textMatches="(?i)^remove from group$")
                    if remove_btn.exists(timeout=1.2):
                        remove_btn.click()
                        time.sleep(0.35)

                        confirm_btn = d(textMatches="(?i)^(remove|yes|confirm|ok)$")
                        if confirm_btn.exists(timeout=0.8):
                            confirm_btn.click()
                            time.sleep(0.35)

                        print(f" -> Successfully kicked: {target_clean}")
                        return True
                    else:
                        d.press("back")
                        time.sleep(0.3)
                        return False

            if txt.startswith("Last active "):
                for back in range(1, 5):
                    if i - back >= 0:
                        candidate = (nodes[i - back].attrib.get("text") or "").strip()
                        if (
                            candidate
                            and not candidate.startswith("Last active ")
                            and not candidate.startswith("MEMBERS")
                            and candidate != "Group Details"
                        ):
                            cand_key = plato_alpha_key(candidate)
                            if candidate[0] == "_" or candidate[0].isdigit():
                                seen_regular_section = True
                            if seen_regular_section and cand_key > target_key:
                                passed_target_alphabetically = True
                            break

        if passed_target_alphabetically:
            print(f" -> Passed alphabetical spot for {target_clean}; stopping early.")
            break

        if xml == last_xml:
            stale_scrolls += 1
            if stale_scrolls >= 2:
                break
        else:
            stale_scrolls = 0
        last_xml = xml

        d.swipe(w // 2, int(h * 0.78), w // 2, int(h * 0.28), duration=0.25)
        time.sleep(0.3)

    print(f" -> Could not find or remove: {target_clean}")
    return False


def execute_kick_action(targets: list[str]):
    if not targets:
        return
    sorted_targets = sorted(targets, key=plato_alpha_key)
    with ui_lock:
        try:
            if not open_group_details():
                print(" -> Failed to open Group Details screen.")
                return

            for user in sorted_targets:
                kick_single_member(user)
        except Exception as e:
            print("Kick action error:", e)
        finally:
            ensure_on_chat_screen()


def execute_member_sync_action():
    """Scans all usernames in Group Details and sends them to Render /sync_members."""
    found_members = set()
    with ui_lock:
        try:
            if not open_group_details():
                print(" -> Failed to open Group Details for sync.")
                return

            w, h = d.window_size()
            last_xml = ""
            stale_scrolls = 0

            for _ in range(50):
                xml = d.dump_hierarchy()
                root = ET.fromstring(xml)

                nodes = list(root.iter("node"))
                for i, node in enumerate(nodes):
                    txt = (node.attrib.get("text") or "").strip()
                    if txt.startswith("Last active "):
                        for back in range(1, 5):
                            if i - back >= 0:
                                candidate = (nodes[i - back].attrib.get("text") or "").strip()
                                if (
                                    candidate
                                    and not candidate.startswith("Last active ")
                                    and not candidate.startswith("MEMBERS")
                                    and candidate != "Group Details"
                                ):
                                    found_members.add(candidate)
                                    break

                if xml == last_xml:
                    stale_scrolls += 1
                    if stale_scrolls >= 2:
                        break
                else:
                    stale_scrolls = 0
                last_xml = xml

                d.swipe(w // 2, int(h * 0.80), w // 2, int(h * 0.25), duration=0.25)
                time.sleep(0.28)
        except Exception as e:
            print("Member sync scan error:", e)
        finally:
            ensure_on_chat_screen()

    if found_members:
        try:
            resp = requests.post(
                SYNC_URL,
                json={"device_id": DEVICE_ID, "members": sorted(found_members)},
                headers={"X-Bot-Secret": BOT_SECRET},
                timeout=30,
            )
            print(f" -> Synced {len(found_members)} members to DB: {resp.json()}")
        except Exception as e:
            print("Sync upload error:", e)


def parse_visible_messages(xml_str: str) -> list[dict]:
    root = ET.fromstring(xml_str)
    messages = []
    last_sender = None
    my_lower = MY_PLATO_USERNAME.lower()

    for container in root.findall(
        ".//node[@resource-id='com.plato.android:id/item_message_entire_container']"
    ):
        user_node = container.find(
            ".//node[@resource-id='com.plato.android:id/message_header_user_name']"
        )
        text_node = container.find(
            ".//node[@resource-id='com.plato.android:id/message_text_text']"
        )

        if user_node is not None:
            raw_sender = (user_node.attrib.get("text") or "").strip()
            if raw_sender:
                last_sender = raw_sender

        if text_node is not None:
            text = (text_node.attrib.get("text") or "").strip()
            if not text:
                continue
            bounds = text_node.attrib.get("bounds") or ""

            is_self = bool(
                (last_sender and last_sender.lower() == my_lower)
                or (text in bot_sent_texts)
                or text.startswith(BOT_TAG_PREFIX)
                or text.startswith("▸")
            )
            if is_self:
                last_sender = MY_PLATO_USERNAME

            messages.append({
                "sender": last_sender or "Member",
                "text": text,
                "bounds": bounds,
                "is_self": is_self,
            })

    return messages


def get_truly_new_messages(prev_texts: list[str], user_msgs: list[dict]) -> list[dict]:
    if not user_msgs or not prev_texts:
        return []

    curr_texts = [m["text"] for m in user_msgs]
    max_k = min(len(prev_texts), len(curr_texts))
    for k in range(max_k, 0, -1):
        if prev_texts[-k:] == curr_texts[:k]:
            return user_msgs[k:]

    prev_counts = Counter(prev_texts)
    seen_in_curr = Counter()
    new_items = []
    for m in user_msgs:
        t = m["text"]
        seen_in_curr[t] += 1
        if seen_in_curr[t] > prev_counts[t]:
            new_items.append(m)

    return new_items


def find_live_bubble_and_viewport(target_text: str):
    try:
        rv = d(resourceId="com.plato.android:id/conversation_recycler_view")
        rv_info = rv.info.get("bounds", {}) if rv.exists(timeout=0.2) else {}
        rv_top = rv_info.get("top", 398)
        rv_bottom = rv_info.get("bottom", 1450)

        nodes = d(resourceId="com.plato.android:id/message_text_text", text=target_text)
        count = nodes.count
        if count > 0:
            info = nodes[count - 1].info.get("bounds", {})
            return (info["left"], info["top"], info["right"], info["bottom"]), rv_top, rv_bottom
    except Exception:
        pass
    return None, 398, 1450


def reply_to_message(msg: dict, replies: list[str]):
    """Sends part 1/N as a quoted reply to msg, and parts 2/N..N/N immediately after."""
    if not replies:
        return

    with ui_lock:
        for idx, text_part in enumerate(replies):
            bot_sent_texts.append(text_part)

            if idx == 0:
                live_bounds, rv_top, rv_bottom = find_live_bubble_and_viewport(msg["text"])
                if not live_bounds and msg.get("bounds"):
                    live_bounds = parse_bounds(msg["bounds"])

                if live_bounds:
                    x1, y1, x2, y2 = live_bounds
                    y_tap = max(rv_top + 20, min((y1 + y2) // 2, rv_bottom - 20))
                    x_tap = (x1 + x2) // 2

                    if rv_top <= y_tap <= rv_bottom:
                        d.long_click(x_tap, y_tap, duration=0.45)
                        reply_btn = d(textMatches="(?i)^reply$")
                        if reply_btn.exists(timeout=0.6):
                            reply_btn.click()
                            time.sleep(0.1)
                        else:
                            d.press("back")
                            time.sleep(0.1)

            recover_if_modal_open()
            chat_box = d(resourceId="com.plato.android:id/plato_conversation_chat_box")
            chat_box.set_text(text_part)
            time.sleep(0.08)
            d(resourceId="com.plato.android:id/plato_button_send").click()

            if idx < len(replies) - 1:
                time.sleep(0.45)


def send_to_render(msg: dict, is_trigger: bool) -> tuple[list[str], dict | None]:
    try:
        resp = requests.post(
            SERVER_URL,
            json={
                "device_id": DEVICE_ID,
                "sender": msg.get("sender") or "Member",
                "text": msg.get("text") or "",
                "is_trigger": is_trigger,
            },
            headers={"X-Bot-Secret": BOT_SECRET},
            timeout=50,
        )
        if resp.status_code == 200:
            data = resp.json()
            replies = data.get("replies") or ([] if not data.get("reply") else [data["reply"]])
            return replies, data.get("action")
    except Exception as e:
        print("Render request error:", e)
    return [], None


def worker_loop():
    while True:
        msg, is_trigger = command_queue.get()
        try:
            replies, action = send_to_render(msg, is_trigger)
            if replies:
                print(f" -> Replying to [{msg['sender']}]: {replies}")
                reply_to_message(msg, replies)
            if action:
                atype = action.get("type")
                if atype == "kick":
                    execute_kick_action(action.get("targets") or [])
                elif atype == "sync_members":
                    execute_member_sync_action()
        except Exception as e:
            print("Worker error:", e)
            ensure_on_chat_screen()
        finally:
            command_queue.task_done()


threading.Thread(target=worker_loop, daemon=True).start()

calibrate_ui()
initial_msgs = parse_visible_messages(d.dump_hierarchy())
prev_visible_texts = [m["text"] for m in initial_msgs if not m["is_self"]]
last_wake_poke = time.time()

print(f"Phone bridge live ({DEVICE_ID}) -> Render: {SERVER_URL}")

while True:
    try:
        # Keep ColorOS screen awake past 30-min idle cap
        if time.time() - last_wake_poke > 900:
            with ui_lock:
                d.press("wakeup")
            last_wake_poke = time.time()

        if ui_lock.locked():
            time.sleep(0.05)
            continue

        with ui_lock:
            if not d(resourceId="com.plato.android:id/plato_conversation_chat_box").exists(timeout=0.2):
                time.sleep(0.2)
                continue

            xml = d.dump_hierarchy()
            current_msgs = parse_visible_messages(xml)
            user_msgs = [m for m in current_msgs if not m["is_self"]]
            if not user_msgs:
                time.sleep(0.15)
                continue

            new_msgs = get_truly_new_messages(prev_visible_texts, user_msgs)
            prev_visible_texts = [m["text"] for m in user_msgs]

        for msg in new_msgs:
            msg_text = msg.get("text") or ""
            print(f"[{msg['sender']}]: {msg_text}")
            lower = msg_text.lower()
            is_trigger = msg_text.startswith(PREFIX) or any(
                f"@{alias}" in lower for alias in BOT_ALIASES
            )
            command_queue.put((msg, is_trigger))

        time.sleep(0.15)

    except Exception as e:
        print("Reader error:", e)
        time.sleep(0.3)
