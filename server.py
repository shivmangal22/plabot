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

# 2. Exact Plato display name and target GC name logged into this phone
MY_PLATO_USERNAME = (os.getenv("MY_PLATO_USERNAME") or "VinlandBot").strip()
TARGET_GC_NAME = (os.getenv("TARGET_GC_NAME") or "Vinland").strip()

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
    "games_tab_xy": (540, 324),
    "chat_tab_xy": (180, 324),
    "gc_title": TARGET_GC_NAME,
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
    """Dynamically detects chat box, send button, tab bar, GC title, and top GC header coordinates."""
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

    tab_bar = root.find(".//node[@resource-id='com.plato.android:id/group_pager_tab_layout']")
    if tab_bar is not None and tab_bar.attrib.get("bounds"):
        tx1, ty1, tx2, ty2 = parse_bounds(tab_bar.attrib["bounds"])
        tab_y = (ty1 + ty2) // 2
        cached_ui["chat_tab_xy"] = (tx1 + (tx2 - tx1) // 6, tab_y)
        cached_ui["games_tab_xy"] = ((tx1 + tx2) // 2, tab_y)

    title_node = root.find(".//node[@resource-id='com.plato.android:id/plato_addressee']")
    if title_node is not None and (title_node.attrib.get("text") or "").strip():
        cached_ui["gc_title"] = (title_node.attrib.get("text") or "").strip()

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


def is_in_gc_chat() -> bool:
    return bool(d(resourceId="com.plato.android:id/plato_conversation_chat_box").exists(timeout=0.2))


def is_plato_root_screen() -> bool:
    if is_in_gc_chat():
        return False
    return bool(
        d(textMatches="(?i)^feed$").exists(timeout=0.15)
        or d(textMatches="(?i)^people$").exists(timeout=0.15)
    )


def recover_if_modal_open():
    chat_box = d(resourceId="com.plato.android:id/plato_conversation_chat_box")
    if not chat_box.exists(timeout=0.15) and not is_plato_root_screen():
        d.press("back")
        time.sleep(0.2)
        if chat_box.exists(timeout=0.5):
            d.click(*cached_ui["chat_box_xy"])
            time.sleep(0.2)


def ensure_on_chat_screen() -> bool:
    for _ in range(5):
        if is_in_gc_chat():
            return True
        chat_tab = d(textMatches="(?i)^chat$")
        if chat_tab.exists(timeout=0.2):
            chat_tab.click()
            time.sleep(0.35)
            if is_in_gc_chat():
                return True
        if is_plato_root_screen():
            return open_gc_from_groups_tab()
        d.press("back")
        time.sleep(0.35)
    return False


def open_group_details() -> bool:
    if d(text="Group Details").exists(timeout=0.2):
        return True
    d.click(*cached_ui["header_xy"])
    opened = d(text="Group Details").wait(timeout=2.5)
    if opened:
        time.sleep(0.4)
    return opened


def kick_single_member(target_username: str) -> bool:
    target_clean = (target_username or "").lstrip("@").strip()
    if not target_clean or target_clean.lower() == MY_PLATO_USERNAME.lower():
        return False

    target_key = plato_alpha_key(target_clean)
    w, h = d.window_size()
    last_xml = ""
    stale_scrolls = 0
    seen_members_header = False

    print(f" -> Searching Group Details for: {target_clean}")

    for scroll_idx in range(160):
        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        nodes = list(root.iter("node"))
        regular_names_on_screen = []

        for i, node in enumerate(nodes):
            txt = (node.attrib.get("text") or "").strip()
            bounds_str = node.attrib.get("bounds") or ""
            if not txt or not bounds_str:
                continue

            if txt.upper().startswith("MEMBERS"):
                seen_members_header = True

            if txt.lower() == target_clean.lower():
                x1, y1, x2, y2 = parse_bounds(bounds_str)
                if 180 <= y1 <= (h - 120):
                    print(f" -> Found {target_clean} at y={y1}, tapping...")
                    d.click((x1 + x2) // 2, (y1 + y2) // 2)
                    time.sleep(0.55)

                    remove_btn = d(textMatches="(?i)^remove from group$")
                    if remove_btn.exists(timeout=1.5):
                        remove_btn.click()
                        time.sleep(0.4)

                        confirm_btn = d(textMatches="(?i)^(remove|yes|confirm|ok)$")
                        if confirm_btn.exists(timeout=1.0):
                            confirm_btn.click()
                            time.sleep(0.4)

                        print(f" -> Successfully kicked: {target_clean}")
                        return True
                    else:
                        print(" -> 'Remove from Group' option not visible.")
                        d.press("back")
                        time.sleep(0.3)
                        return False

            if seen_members_header and txt.startswith("Last active "):
                for back in range(1, 5):
                    if i - back >= 0:
                        candidate = (nodes[i - back].attrib.get("text") or "").strip()
                        if (
                            candidate
                            and not candidate.startswith("Last active ")
                            and not candidate.upper().startswith("MEMBERS")
                            and candidate != "Group Details"
                        ):
                            regular_names_on_screen.append(candidate)
                            break

        if scroll_idx >= 4 and len(regular_names_on_screen) >= 3:
            if all(plato_alpha_key(name) > target_key for name in regular_names_on_screen):
                print(f" -> Passed alphabetical spot for {target_clean} (at {regular_names_on_screen[0]}); stopping early.")
                break

        if xml == last_xml:
            stale_scrolls += 1
            if stale_scrolls >= 4:
                print(f" -> Reached bottom of Group Details without finding {target_clean}.")
                break
        else:
            stale_scrolls = 0
        last_xml = xml

        d.swipe(w // 2, int(h * 0.78), w // 2, int(h * 0.30), duration=0.28)
        time.sleep(0.35)

    print(f" -> Could not find or remove: {target_clean}")
    return False


def execute_kick_action(targets: list[str]):
    if not targets:
        return
    target = targets[0]
    with ui_lock:
        try:
            if not open_group_details():
                print(" -> Failed to open Group Details screen.")
                return
            kick_single_member(target)
        except Exception as e:
            print("Kick action error:", e)
        finally:
            ensure_on_chat_screen()


def execute_member_sync_action():
    found_members = set()
    with ui_lock:
        try:
            if not open_group_details():
                print(" -> Failed to open Group Details for sync.")
                return

            w, h = d.window_size()
            last_xml = ""
            stale_scrolls = 0

            for _ in range(160):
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
                                    and not candidate.upper().startswith("MEMBERS")
                                    and candidate != "Group Details"
                                ):
                                    found_members.add(candidate)
                                    break

                if xml == last_xml:
                    stale_scrolls += 1
                    if stale_scrolls >= 3:
                        break
                else:
                    stale_scrolls = 0
                last_xml = xml

                d.swipe(w // 2, int(h * 0.78), w // 2, int(h * 0.30), duration=0.25)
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


def open_gc_from_groups_tab() -> bool:
    w, h = d.window_size()

    if not d(textMatches="(?i)^people$").exists(timeout=0.4):
        d.click(int(w * 0.70), int(h * 0.96))
        time.sleep(0.6)

    groups_tab = d(textMatches="(?i)^groups$")
    if groups_tab.exists(timeout=1.5):
        groups_tab.click()
        time.sleep(0.6)

    gc_candidates = []
    for name in (TARGET_GC_NAME, cached_ui.get("gc_title", "")):
        clean = (name or "").strip()
        if clean and clean.lower() not in [c.lower() for c in gc_candidates]:
            gc_candidates.append(clean)

    last_xml = ""
    stale = 0
    for _ in range(15):
        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        for node in root.iter("node"):
            txt = (node.attrib.get("text") or "").strip()
            desc = (node.attrib.get("content-desc") or "").strip()
            b = node.attrib.get("bounds") or ""
            if not b:
                continue

            combined = f"{txt} {desc}".strip()
            cleaned_txt = "".join(ch for ch in txt if ch.isalnum() or ch in " _-").strip()
            combined_low = combined.lower()
            cleaned_low = cleaned_txt.lower()

            if "vinlandbot" in combined_low:
                continue

            matched = any(
                cand.lower() == cleaned_low or cand.lower() in combined_low
                for cand in gc_candidates
            )
            if matched:
                x1, y1, x2, y2 = parse_bounds(b)
                if 260 <= y1 <= int(h * 0.90):
                    print(f" -> Opening GC from GROUPS tab: '{txt}' at ({(x1+x2)//2}, {(y1+y2)//2})")
                    d.click((x1 + x2) // 2, (y1 + y2) // 2)
                    time.sleep(0.8)
                    chat_tab = d(textMatches="(?i)^chat$")
                    if chat_tab.exists(timeout=1.0):
                        chat_tab.click()
                        time.sleep(0.35)
                    if is_in_gc_chat():
                        return True

        if xml == last_xml:
            stale += 1
            if stale >= 2:
                break
        else:
            stale = 0
        last_xml = xml

        d.swipe(w // 2, int(h * 0.75), w // 2, int(h * 0.35), duration=0.25)
        time.sleep(0.35)

    return False


def dismiss_retracted_request_popup() -> bool:
    ok_btn = d(textMatches="(?i)^(ok|confirm|dismiss|close|got it)$")
    if ok_btn.exists(timeout=0.2):
        print(" -> Dismissing retracted friend request popup...")
        ok_btn.click()
        time.sleep(0.35)
        return True
    return False


def exit_gc_to_home() -> bool:
    for step in range(3):
        if is_plato_root_screen():
            return True
        print(f" -> Pressing system Back ({step + 1})...")
        d.press("back")
        time.sleep(0.55)
        if is_plato_root_screen():
            return True

    return not is_in_gc_chat()


def execute_accept_friend_requests_action():
    with ui_lock:
        try:
            w, h = d.window_size()
            print(" -> Running !accfrs: leaving GC to Plato Home screen...")

            if not exit_gc_to_home():
                print(" -> Failed to exit GC chat screen; aborting !accfrs safely.")
                return

            if not d(textMatches="(?i)^people$").exists(timeout=0.4):
                d.click(int(w * 0.70), int(h * 0.96))
                time.sleep(0.7)

            friends_tab = d(textMatches="(?i)^friends$")
            if friends_tab.exists(timeout=1.5):
                friends_tab.click()
                time.sleep(0.5)

            fr_row = d(textMatches="(?i)^friend requests$")
            if fr_row.exists(timeout=2.0):
                fr_row.click()
                time.sleep(0.7)

                accepted_count = 0
                for _ in range(40):
                    dismiss_retracted_request_popup()

                    xml = d.dump_hierarchy()
                    root = ET.fromstring(xml)
                    accept_xy = None

                    for node in root.iter("node"):
                        b = node.attrib.get("bounds") or ""
                        clickable = node.attrib.get("clickable") == "true"
                        desc = (node.attrib.get("content-desc") or "").lower()
                        if not b:
                            continue
                        x1, y1, x2, y2 = parse_bounds(b)
                        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                        if 220 <= cy <= int(h * 0.88) and clickable:
                            if "accept" in desc or "confirm" in desc or cx >= int(w * 0.83):
                                accept_xy = (cx, cy)
                                break

                    if not accept_xy:
                        break

                    d.click(*accept_xy)
                    accepted_count += 1
                    time.sleep(0.45)
                    dismiss_retracted_request_popup()

                print(f" -> Accepted {accepted_count} friend request(s).")

                if not d(textMatches="(?i)^people$").exists(timeout=0.3):
                    top_back = d(descriptionMatches="(?i)^(go back|navigate up|back)$")
                    if top_back.exists(timeout=0.4):
                        top_back.click()
                    else:
                        d.press("back")
                    time.sleep(0.55)
            else:
                print(" -> No pending 'Friend requests' row found.")

            if not open_gc_from_groups_tab():
                print(" -> Could not locate GC in GROUPS tab; checking fallback...")
                ensure_on_chat_screen()

        except Exception as e:
            print("Accept friend requests error:", e)
            ensure_on_chat_screen()


def execute_invite_all_action():
    with ui_lock:
        try:
            w, h = d.window_size()
            print(" -> Running !invite: opening top-right 3-dot menu...")

            menu_btn = d(resourceId="com.plato.android:id/plato_button_hamburger")
            if not menu_btn.exists(timeout=1.0):
                menu_btn = d(descriptionMatches="(?i)^menu button$")
            if menu_btn.exists(timeout=1.0):
                menu_btn.click()
            else:
                d.click(int(w * 0.93), 174)
            time.sleep(0.55)

            invite_opt = d(textMatches="(?i)^invite new members$")
            if not invite_opt.exists(timeout=2.0):
                print(" -> 'Invite New Members' option not found.")
                if not is_plato_root_screen():
                    d.press("back")
                return
            invite_opt.click()
            time.sleep(0.7)

            selected_total = 0
            last_xml = ""
            stale = 0

            for _ in range(30):
                xml = d.dump_hierarchy()
                root = ET.fromstring(xml)
                clicked_this_pass = 0

                for node in root.iter("node"):
                    b = node.attrib.get("bounds") or ""
                    if not b:
                        continue
                    x1, y1, x2, y2 = parse_bounds(b)
                    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                    cls = node.attrib.get("class") or ""
                    checkable = node.attrib.get("checkable") == "true"
                    checked = node.attrib.get("checked") == "true"
                    clickable = node.attrib.get("clickable") == "true"

                    if 260 <= cy <= int(h * 0.92) and not checked:
                        if checkable or "CheckBox" in cls or (clickable and cx >= int(w * 0.80)):
                            d.click(cx, cy)
                            selected_total += 1
                            clicked_this_pass += 1
                            time.sleep(0.2)

                if clicked_this_pass > 0:
                    xml = d.dump_hierarchy()

                if xml == last_xml:
                    stale += 1
                    if stale >= 2:
                        break
                else:
                    stale = 0
                last_xml = xml

                d.swipe(w // 2, int(h * 0.82), w // 2, int(h * 0.30), duration=0.28)
                time.sleep(0.35)

            print(f" -> Selected {selected_total} friend(s) to invite.")

            if selected_total > 0:
                confirm_tick = d(descriptionMatches="(?i)^(done|confirm|invite|save|check).*")
                if confirm_tick.exists(timeout=0.8):
                    confirm_tick.click()
                else:
                    d.click(int(w * 0.91), 174)
                time.sleep(0.6)
            else:
                top_back = d(descriptionMatches="(?i)^(go back|navigate up|back)$")
                if top_back.exists(timeout=0.5):
                    top_back.click()
                elif not is_plato_root_screen():
                    d.press("back")
                time.sleep(0.4)

        except Exception as e:
            print("Invite all error:", e)
        finally:
            ensure_on_chat_screen()


def select_option_in_settings_sheet(section_hint: str, value_text: str, w: int, h: int) -> bool:
    target_val = value_text.strip()
    if not target_val:
        return False

    for _ in range(5):
        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        nodes = list(root.iter("node"))

        if section_hint:
            sec_y = None
            for node in nodes:
                t = (node.attrib.get("text") or "").strip()
                b = node.attrib.get("bounds") or ""
                if b and t.lower().rstrip(":") == section_hint.lower().rstrip(":"):
                    _, y1, _, _ = parse_bounds(b)
                    sec_y = y1
                    break

            if sec_y is not None:
                best_xy = None
                best_dy = 9999
                for node in nodes:
                    t = (node.attrib.get("text") or "").strip()
                    b = node.attrib.get("bounds") or ""
                    if b and t.lower() == target_val.lower():
                        x1, y1, x2, y2 = parse_bounds(b)
                        dy = y1 - sec_y
                        if 0 <= dy < best_dy and y1 < (h - 140):
                            best_dy = dy
                            best_xy = ((x1 + x2) // 2, (y1 + y2) // 2)
                if best_xy:
                    d.click(*best_xy)
                    time.sleep(0.25)
                    return True

        for node in nodes:
            t = (node.attrib.get("text") or "").strip()
            b = node.attrib.get("bounds") or ""
            if b and t.lower() == target_val.lower():
                x1, y1, x2, y2 = parse_bounds(b)
                if int(h * 0.45) <= y1 <= (h - 140):
                    d.click((x1 + x2) // 2, (y1 + y2) // 2)
                    time.sleep(0.25)
                    return True

        d.swipe(w // 2, int(h * 0.80), w // 2, int(h * 0.55), duration=0.22)
        time.sleep(0.25)

    return False


def _resign_current_game_screen(w: int, h: int, game_name: str = "") -> str:
    """
    From inside an active Plato game screen:
    Opens the top-right 3-dot menu -> taps 'Resign' -> handles confirmation via
    XML selector first, then game-aware coordinate fallback for WebView/canvas popups.
    Returns: "resigned", "waiting", or "failed".
    """
    menu_btn = d(resourceId="com.plato.android:id/plato_button_hamburger")
    if not menu_btn.exists(timeout=0.6):
        menu_btn = d(descriptionMatches="(?i)^menu button$")
    if menu_btn.exists(timeout=0.6):
        menu_btn.click()
    else:
        d.click(int(w * 0.94), int(h * 0.065))
    time.sleep(0.5)

    resign_opt = d(textMatches="(?i)^resign$")
    if not resign_opt.exists(timeout=1.5):
        print(" -> 'Resign' option not found in game menu.")
        return "failed"
    resign_opt.click()
    time.sleep(0.6)

    # 1. Check for "Waiting for players, you cannot resign" dialog
    if d(textMatches="(?i).*waiting for players.*").exists(timeout=0.4):
        ok_btn = d(textMatches="(?i)^ok$")
        if ok_btn.exists(timeout=0.8):
            ok_btn.click()
        else:
            d.click(int(w * 0.50), int(h * 0.625))
        time.sleep(0.4)
        print(" -> Popup: 'Waiting for players, you cannot resign' (dismissed OK).")
        return "waiting"

    # 2. Try XML selector first (ONLY in button row below center title)
    xml = d.dump_hierarchy()
    root = ET.fromstring(xml)
    all_texts_low = " ".join(
        (n.attrib.get("text") or "").strip().lower() for n in root.iter("node")
    )

    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip().lower()
        b = node.attrib.get("bounds") or ""
        if txt in ("yes", "resign") and b:
            x1, y1, x2, y2 = parse_bounds(b)
            cy = (y1 + y2) // 2
            if int(h * 0.48) <= cy <= int(h * 0.72):
                print(f" -> Tapping confirm '{txt}' via XML bounds at ({(x1+x2)//2}, {cy})")
                d.click((x1 + x2) // 2, cy)
                time.sleep(0.6)
                return "resigned"

    # 3. Game-aware & text-aware WebView/canvas fallback
    g_low = game_name.lower()
    use_style_2 = (
        "really resign" in all_texts_low
        or "cancel" in all_texts_low
        or "match monsters" in g_low
    )

    if use_style_2:
        # Style 2: Red 'Resign' button (left) | Blue 'Cancel' button (right)
        tx, ty = int(w * 0.28), int(h * 0.53)
        print(f" -> Tapping 'Resign' (Style 2 fallback) at ({tx}, {ty})")
        d.click(tx, ty)
        time.sleep(0.6)
        return "resigned"

    # Style 1 (default): Red 'NO' (left) | Blue 'YES' (right)
    tx, ty = int(w * 0.72), int(h * 0.625)
    print(f" -> Tapping 'YES' (Style 1 fallback) at ({tx}, {ty})")
    d.click(tx, ty)
    time.sleep(0.6)
    return "resigned"


def _resign_latest_started_game(game_name: str, w: int, h: int, max_wait_sec: float = 25.0):
    """
    Waits for the latest '<Game> started' / 'Go to game' card in chat, taps it to enter,
    and resigns. If 'Waiting for players' appears 2+ times, returns cleanly to chat.
    """
    deadline = time.time() + max_wait_sec
    waiting_hits = 0

    time.sleep(1.5)

    while time.time() < deadline:
        ensure_on_chat_screen()

        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        card_xy = None
        best_y = -1
        g_low = game_name.lower()

        for node in root.iter("node"):
            txt = (node.attrib.get("text") or "").strip()
            b = node.attrib.get("bounds") or ""
            if not txt or not b:
                continue
            t_low = txt.lower()
            if "go to game" in t_low or (g_low in t_low and "started" in t_low):
                x1, y1, x2, y2 = parse_bounds(b)
                if 200 <= y1 <= int(h * 0.88) and y1 > best_y:
                    best_y = y1
                    card_xy = ((x1 + x2) // 2, (y1 + y2) // 2)

        if not card_xy:
            time.sleep(0.3)
            continue

        print(f" -> Tapping game card at {card_xy} to resign...")
        d.click(*card_xy)
        time.sleep(1.8)

        result = _resign_current_game_screen(w, h, game_name)
        if result == "resigned":
            print(f" -> Successfully resigned '{game_name}'.")
            ensure_on_chat_screen()
            return True

        if result == "waiting":
            waiting_hits += 1
            if waiting_hits >= 2:
                print(" -> 'Waiting for players' shown 2 times; returning to chat.")
                ensure_on_chat_screen()
                return False
            time.sleep(2.5)
            result2 = _resign_current_game_screen(w, h, game_name)
            if result2 == "resigned":
                print(f" -> Successfully resigned '{game_name}' on retry.")
                ensure_on_chat_screen()
                return True
            if result2 == "waiting":
                waiting_hits += 1
                print(" -> 'Waiting for players' shown 2 times; returning to chat.")
                ensure_on_chat_screen()
                return False

        ensure_on_chat_screen()
        time.sleep(1.2)

    ensure_on_chat_screen()
    return False


def _create_single_game_lobby(game_name: str, players: int, options: list[dict], w: int, h: int) -> bool:
    if not ensure_on_chat_screen():
        print(" -> Not on GC chat screen before game creation.")
        return False

    games_tab = d(textMatches=r"(?i)^games(\s*\(\d+\))?$")
    if games_tab.exists(timeout=1.5):
        games_tab.click()
    else:
        games_desc = d(descriptionMatches=r"(?i)^games(\s*\(\d+\))?$")
        if games_desc.exists(timeout=0.5):
            games_desc.click()
        else:
            d.click(*cached_ui["games_tab_xy"])
    time.sleep(0.6)

    create_btn = d(textMatches="(?i)^create new game$")
    if not create_btn.exists(timeout=2.0):
        print(" -> CREATE NEW GAME button not found.")
        ensure_on_chat_screen()
        return False
    create_btn.click()
    time.sleep(0.6)

    if not d(textMatches="(?i)^select game$").wait(timeout=2.5):
        print(" -> SELECT GAME sheet did not open.")
        ensure_on_chat_screen()
        return False

    found_game = False
    last_xml = ""
    stale = 0
    for _ in range(18):
        xml = d.dump_hierarchy()
        root = ET.fromstring(xml)
        for node in root.iter("node"):
            t = (node.attrib.get("text") or "").strip()
            b = node.attrib.get("bounds") or ""
            if b and t.lower() == game_name.lower():
                x1, y1, x2, y2 = parse_bounds(b)
                if int(h * 0.35) <= y1 <= (h - 60):
                    d.click((x1 + x2) // 2, (y1 + y2) // 2)
                    found_game = True
                    break
        if found_game:
            break
        if xml == last_xml:
            stale += 1
            if stale >= 2:
                break
        else:
            stale = 0
        last_xml = xml
        d.swipe(w // 2, int(h * 0.82), w // 2, int(h * 0.48), duration=0.25)
        time.sleep(0.28)

    if not found_game:
        print(f" -> Game '{game_name}' not found in SELECT GAME list.")
        ensure_on_chat_screen()
        return False

    time.sleep(0.6)

    if d(textMatches="(?i)^choose game session$").exists(timeout=0.8):
        print(" -> Existing game session detected; tapping CREATE NEW GAME on session sheet...")
        session_new_btn = d(textMatches="(?i)^create new game$")
        if session_new_btn.exists(timeout=1.5):
            session_new_btn.click()
            time.sleep(0.6)
        else:
            print(" -> CREATE NEW GAME button not found on CHOOSE GAME SESSION sheet.")
            ensure_on_chat_screen()
            return False

    if not d(textMatches="(?i)^settings$").wait(timeout=2.5):
        print(" -> SETTINGS sheet did not open.")
        ensure_on_chat_screen()
        return False

    select_option_in_settings_sheet("Players", str(players), w, h)
    select_option_in_settings_sheet("", "Live", w, h)

    for opt in options:
        sec = (opt.get("section") or "").strip()
        val = (opt.get("value") or "").strip()
        if val and "turn" not in val.lower():
            select_option_in_settings_sheet(sec, val, w, h)

    play_btn = d(textMatches="(?i)^play$")
    if play_btn.exists(timeout=1.5):
        play_btn.click()
        print(" -> Tapped PLAY, waiting for game lobby to load...")
        time.sleep(2.2)

        d.press("back")
        time.sleep(0.6)
        chat_tab = d(textMatches="(?i)^chat$")
        if chat_tab.exists(timeout=1.5):
            chat_tab.click()
            time.sleep(0.35)
        ensure_on_chat_screen()
        print(f" -> Game '{game_name}' created and returned to GC chat!")
        return True

    print(" -> PLAY button not found in SETTINGS.")
    ensure_on_chat_screen()
    return False


def execute_create_game_action(action: dict):
    """Creates 1 or more game lobbies sequentially. For !quest (resign_after=True), resigns each before creating the next."""
    game_name = (action.get("game") or "").strip()
    players = int(action.get("players") or 2)
    options = action.get("options") or []
    count = max(1, min(5, int(action.get("count") or 1)))
    resign_after = bool(action.get("resign_after", False))
    if not game_name or players < 2:
        return

    with ui_lock:
        try:
            w, h = d.window_size()
            for idx in range(count):
                print(f" -> Creating game {idx + 1}/{count}: {game_name} ({players}P, Live, resign_after={resign_after})")
                ok = _create_single_game_lobby(game_name, players, options, w, h)
                if not ok:
                    break

                if resign_after:
                    print(f" -> Auto-resigning quest game {idx + 1}/{count}...")
                    _resign_latest_started_game(game_name, w, h)

                if idx < count - 1:
                    ensure_on_chat_screen()
                    print(" -> Cooldown 2.0s on chat screen before next game...")
                    time.sleep(2.0)
        except Exception as e:
            print("Create game error:", e)
        finally:
            ensure_on_chat_screen()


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
                elif atype == "create_game":
                    execute_create_game_action(action)
                elif atype == "accept_friend_requests":
                    execute_accept_friend_requests_action()
                elif atype == "invite_all_members":
                    execute_invite_all_action()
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
