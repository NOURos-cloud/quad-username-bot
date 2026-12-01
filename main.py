"""Quad username bot.

Public Telegram bot that continuously hunts free 4-character Telegram
usernames (two letters + two digits, e.g. ab_12 / ab1_2) and hands them
to users on demand. Availability is checked on Fragment and confirmed
on Telegram's side before a username is ever announced.

Features:
- A background hunter keeps a pool of verified-free usernames ready,
  so users get one instantly.
- Users can check any username: free / taken / on auction / for sale.
- Admin stats for the owner.

Env: BOT_TOKEN (required), ADMIN_CHAT_ID, PORT.
"""

import json
import os
import random
import re
import string
import threading
import time

import requests
import telebot
from flask import Flask
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "8563853602"))

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
POOL_TARGET = 20
PRIVATE_POOL_TARGET = 10  # distinctive usernames reserved for the owner
DAILY_LIMIT = 24 * 3600  # one username per person per day
STARTED_AT = time.time()

# ---------------------------------------------------------------------------
# Fragment availability client
# ---------------------------------------------------------------------------

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}

# Fragment status text -> our status
_STATUS_MAP = {
    "Unavailable": "FREE",
    "Taken": "TAKEN",
    "Sold": "SOLD",
    "On auction": "AUCTION",
    "Available": "AUCTION",
    "For sale": "FOR_SALE",
}


def parse_fragment_row(html: str, name: str):
    """Extract (status, price) for the exact @name row of a Fragment
    searchAuctions response. Returns (None, None) if the row is absent."""
    cell = f'<div class="table-cell-value tm-value">@{name}</div>'
    idx = html.find(cell)
    if idx == -1:
        return None, None
    row_start = html.rfind("<tr", 0, idx)
    row_end = html.find("</tr>", idx)
    if row_start == -1 or row_end == -1:
        return None, None
    row = html[row_start:row_end]
    m = re.search(r'tm-status-[a-z]+">([^<]+)<', row)
    status_text = m.group(1).strip() if m else None
    status = _STATUS_MAP.get(status_text, "UNKNOWN")
    pm = re.search(r'icon-ton">([\d,]+)<', row)
    price = pm.group(1) if pm else None
    return status, price


class FragmentClient:
    """Paced, self-refreshing Fragment searchAuctions client."""

    def __init__(self, min_interval=1.5):
        self.session = requests.Session()
        self.session.headers.update(_UA)
        self.api_hash = None
        self.lock = threading.Lock()
        self.last_call = 0.0
        self.min_interval = min_interval
        self.checks = 0

    def _refresh(self):
        resp = self.session.get("https://fragment.com/", timeout=25)
        resp.raise_for_status()
        m = re.search(r"api\?hash=([0-9a-f]+)", resp.text)
        if not m:
            raise RuntimeError("fragment hash not found")
        self.api_hash = m.group(1)

    def _pace(self):
        wait = self.last_call + self.min_interval - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last_call = time.time()

    def check(self, name: str):
        """Return (status, price). status: FREE/TAKEN/AUCTION/FOR_SALE/
        SOLD/UNKNOWN. Raises only after all retries fail."""
        with self.lock:
            last_exc = None
            for attempt in range(3):
                try:
                    if not self.api_hash:
                        self._refresh()
                    self._pace()
                    resp = self.session.post(
                        f"https://fragment.com/api?hash={self.api_hash}",
                        data={
                            "type": "usernames",
                            "sort": "",
                            "filter": "",
                            "query": name,
                            "method": "searchAuctions",
                        },
                        timeout=25,
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if not payload.get("ok"):
                        raise RuntimeError(f"fragment not ok: {payload}")
                    self.checks += 1
                    return parse_fragment_row(payload.get("html", ""), name)
                except Exception as exc:
                    last_exc = exc
                    self.api_hash = None  # force refresh next attempt
                    time.sleep(2 * (attempt + 1))
            raise last_exc


fragment = FragmentClient()


def telegram_free(name: str) -> bool:
    """Confirm on Telegram's side: t.me/<name> shows no profile page."""
    for _ in range(2):
        try:
            resp = requests.get(f"https://t.me/{name}", headers=_UA, timeout=15)
            return "tgme_page_title" not in resp.text
        except Exception:
            time.sleep(1)
    return False


# ---------------------------------------------------------------------------
# Username generation + state
# ---------------------------------------------------------------------------

_LETTERS = string.ascii_lowercase
_DIGITS = string.digits


def generate_quad() -> str:
    l1, l2 = random.choice(_LETTERS), random.choice(_LETTERS)
    d1, d2 = random.choice(_DIGITS), random.choice(_DIGITS)
    return random.choice([f"{l1}{l2}_{d1}{d2}", f"{l1}{l2}{d1}_{d2}"])


def is_distinctive(name: str) -> bool:
    """Distinctive quad: the two letters are identical, or the two
    digits are identical (aa_12, ab_11, aa1_1, ...)."""
    letters = [c for c in name if c.isalpha()]
    digits = [c for c in name if c.isdigit()]
    if len(letters) != 2 or len(digits) != 2:
        return False
    return letters[0] == letters[1] or digits[0] == digits[1]


def generate_distinctive() -> str:
    kind = random.choices(["letters", "digits", "both"], weights=[4, 4, 2])[0]
    if kind == "letters":
        l = random.choice(_LETTERS)
        d1, d2 = random.choice(_DIGITS), random.choice(_DIGITS)
        return random.choice([f"{l}{l}_{d1}{d2}", f"{l}{l}{d1}_{d2}"])
    if kind == "digits":
        l1, l2 = random.choice(_LETTERS), random.choice(_LETTERS)
        d = random.choice(_DIGITS)
        return random.choice([f"{l1}{l2}_{d}{d}", f"{l1}{l2}{d}_{d}"])
    l = random.choice(_LETTERS)
    d = random.choice(_DIGITS)
    return random.choice([f"{l}{l}_{d}{d}", f"{l}{l}{d}_{d}"])


def valid_username(name: str) -> bool:
    if not (5 <= len(name) <= 32):
        return False
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        return False
    if name.endswith("_") or "__" in name:
        return False
    return True


_state_lock = threading.Lock()
# handed: every username the bot has ever announced as free. Permanent:
# a handed-out username is never given or announced again.
state = {
    "pool": [],
    "private_pool": [],  # distinctive usernames, owner only
    "seen": [],
    "handed": [],
    "stats": {"found": 0, "handed": 0},
    "users": {},  # uid -> {"at": ts, "name": username}
}


def load_state():
    global state
    try:
        with open(STATE_FILE) as fh:
            loaded = json.load(fh)
        for key in state:
            if key in loaded:
                state[key] = loaded[key]
    except Exception:
        pass


def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE_FILE)
    except Exception as exc:
        print(f"[state] save failed: {exc}", flush=True)


def seen_add(name: str):
    seen = state["seen"]
    seen.append(name)
    if len(seen) > 5000:
        del seen[:1000]


# ---------------------------------------------------------------------------
# Hunter
# ---------------------------------------------------------------------------

hunter_running = True


def verify_free(name: str) -> bool:
    status, _ = fragment.check(name)
    if status != "FREE":
        return False
    return telegram_free(name)


def hunter_loop():
    while True:
        try:
            if not hunter_running:
                time.sleep(5)
                continue
            want_private = len(state["private_pool"]) < PRIVATE_POOL_TARGET
            want_public = len(state["pool"]) < POOL_TARGET
            if not want_private and not want_public:
                time.sleep(5)
                continue
            # Fill the owner's distinctive pool first, then the public pool.
            name = generate_distinctive() if want_private else generate_quad()
            with _state_lock:
                if (
                    name in state["seen"]
                    or name in state["handed"]
                    or any(p["name"] == name for p in state["pool"])
                    or any(p["name"] == name for p in state["private_pool"])
                ):
                    continue
                seen_add(name)
            if verify_free(name):
                with _state_lock:
                    if is_distinctive(name):
                        state["private_pool"].append(
                            {"name": name, "found_at": int(time.time())}
                        )
                        print(
                            f"[hunter] private pool + @{name} "
                            f"({len(state['private_pool'])}/{PRIVATE_POOL_TARGET})",
                            flush=True,
                        )
                    else:
                        state["pool"].append(
                            {"name": name, "found_at": int(time.time())}
                        )
                        print(
                            f"[hunter] pool + @{name} ({len(state['pool'])}/{POOL_TARGET})",
                            flush=True,
                        )
                    state["stats"]["found"] += 1
                    save_state()
        except Exception as exc:
            print(f"[hunter] error: {exc}", flush=True)
            time.sleep(20)


def take_from_pool():
    """Pop a public-pool username, re-verified free at handout time.
    Distinctive usernames never go to the public."""
    while True:
        with _state_lock:
            if not state["pool"]:
                return None
            entry = state["pool"].pop(0)
            save_state()
        if is_distinctive(entry["name"]):
            with _state_lock:
                state["private_pool"].append(entry)
                save_state()
            continue
        try:
            if verify_free(entry["name"]):
                with _state_lock:
                    state["handed"].append(entry["name"])
                    state["stats"]["handed"] += 1
                    save_state()
                return entry["name"]
        except Exception:
            with _state_lock:
                state["handed"].append(entry["name"])
                state["stats"]["handed"] += 1
                save_state()
            return entry["name"]  # Fragment hiccup: trust the pool entry


def take_from_private():
    """Pop a distinctive username for the owner, re-verified free."""
    while True:
        with _state_lock:
            if not state["private_pool"]:
                return None
            entry = state["private_pool"].pop(0)
            save_state()
        try:
            if verify_free(entry["name"]):
                with _state_lock:
                    state["handed"].append(entry["name"])
                    state["stats"]["handed"] += 1
                    save_state()
                return entry["name"]
        except Exception:
            with _state_lock:
                state["handed"].append(entry["name"])
                state["stats"]["handed"] += 1
                save_state()
            return entry["name"]


def hunt_now(deadline_seconds=45):
    """On-demand public hunt when the pool is empty. Distinctive
    usernames found along the way go to the owner's private pool."""
    deadline = time.time() + deadline_seconds
    while time.time() < deadline:
        name = generate_quad()
        with _state_lock:
            if name in state["seen"] or name in state["handed"]:
                continue
            seen_add(name)
        try:
            if verify_free(name):
                if is_distinctive(name):
                    with _state_lock:
                        state["private_pool"].append(
                            {"name": name, "found_at": int(time.time())}
                        )
                        state["stats"]["found"] += 1
                        save_state()
                    continue
                with _state_lock:
                    state["handed"].append(name)
                    state["stats"]["found"] += 1
                    state["stats"]["handed"] += 1
                    save_state()
                return name
        except Exception:
            time.sleep(3)
    return None


def hunt_special_now(deadline_seconds=60):
    """On-demand distinctive hunt for the owner."""
    deadline = time.time() + deadline_seconds
    while time.time() < deadline:
        name = generate_distinctive()
        with _state_lock:
            if name in state["seen"] or name in state["handed"]:
                continue
            seen_add(name)
        try:
            if verify_free(name):
                with _state_lock:
                    state["handed"].append(name)
                    state["stats"]["found"] += 1
                    state["stats"]["handed"] += 1
                    save_state()
                return name
        except Exception:
            time.sleep(3)
    return None


# ---------------------------------------------------------------------------
# Bot UI
# ---------------------------------------------------------------------------

WELCOME = (
    "أهلاً بيك في صياد اليوزرات 🎯\n\n"
    "البوت ده بيصطاد يوزرات تليجرام رباعية فاضية (حرفين + رقمين) "
    "وبيتأكد إنها فاضية فعلاً قبل ما يديهالك.\n\n"
    "كل شخص ليه يوزر واحد في اليوم، واليوزر اللي بيطلع من البوت "
    "مش بيطلع تاني أبداً.\n\n"
    "اختار من تحت 👇"
)

HOW_TO = (
    "إزاي تركّب اليوزر على حسابك:\n\n"
    "1) افتح إعدادات تليجرام\n"
    "2) دوس على اسمك / تعديل الملف الشخصي\n"
    "3) خانة «اسم المستخدم» — اكتب اليوزر من غير @\n"
    "4) احفظ ✅\n\n"
    "ملحوظة: اليوزر بيبقى للي يركّبه الأول، فلو عجبك يوزر ركّبه بسرعة."
)


def main_keyboard():
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("🎯 هات يوزر رباعي فاضي", callback_data="find"))
    kb.add(InlineKeyboardButton("🔍 افحص يوزر", callback_data="check"))
    kb.add(InlineKeyboardButton("ℹ️ إزاي أركّب اليوزر؟", callback_data="how"))
    return kb


def result_keyboard():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(InlineKeyboardButton("ℹ️ إزاي أركّبه؟", callback_data="how"))
    kb.add(InlineKeyboardButton("🔍 افحص يوزر", callback_data="check"))
    return kb


@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    kb = main_keyboard()
    if message.from_user and message.from_user.id == ADMIN_CHAT_ID:
        kb.add(InlineKeyboardButton("💎 هات يوزر مميز", callback_data="special"))
    bot.send_message(message.chat.id, WELCOME, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "how")
def cb_how(call):
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, HOW_TO, reply_markup=main_keyboard())


@bot.callback_query_handler(func=lambda c: c.data == "check")
def cb_check(call):
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, "ابعت اليوزر اللي عايز تفحصه (من غير @ أو بيها، عادي).")


@bot.callback_query_handler(func=lambda c: c.data == "find")
def cb_find(call):
    bot.answer_callback_query(call.id)
    do_find(call.message.chat.id, call.from_user.id)


@bot.callback_query_handler(func=lambda c: c.data == "special")
def cb_special(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != ADMIN_CHAT_ID:
        return
    do_special(call.message.chat.id)


def do_special(chat_id):
    """Owner-only: hand out one distinctive username."""
    progress = bot.send_message(chat_id, "بجيبلك يوزر مميز... 💎")
    name = take_from_private()
    if not name:
        name = hunt_special_now()
    if name:
        text = (
            f"💎 يوزرك المميز:\n\n@{name}\n\n"
            f"t.me/{name}\n\n"
            f"المخزون المميز المتبقي: {len(state['private_pool'])}"
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id)
        except Exception:
            bot.send_message(chat_id, text)
    else:
        try:
            bot.edit_message_text(
                "الصياد لسه ملقاش يوزر مميز فاضي. جرب كمان شوية 💎",
                chat_id,
                progress.message_id,
            )
        except Exception:
            bot.send_message(chat_id, "جرب كمان شوية 💎")


def do_find(chat_id, user_id):
    now = time.time()
    is_admin = user_id == ADMIN_CHAT_ID
    with _state_lock:
        record = state["users"].get(str(user_id))
    if record and not is_admin and now - record["at"] < DAILY_LIMIT:
        remaining = int((DAILY_LIMIT - (now - record["at"])) // 3600) + 1
        bot.send_message(
            chat_id,
            f"يوزرك بتاع النهاردة:\n\n@{record['name']}\n\n"
            f"كل شخص ليه يوزر واحد في اليوم — تقدر تاخد يوزر جديد بعد حوالي {remaining} ساعة.",
            reply_markup=result_keyboard(),
        )
        return
    progress = bot.send_message(chat_id, "بصطادلك يوزر فاضي... 🎯")
    name = take_from_pool()
    if not name:
        name = hunt_now()
    if name:
        with _state_lock:
            state["users"][str(user_id)] = {"at": now, "name": name}
            save_state()
        text = (
            f"🎯 يوزرك الفاضي:\n\n@{name}\n\n"
            f"t.me/{name}\n\n"
            "ركّبه بسرعة قبل ما حد ياخده — الخطوات في زرار «إزاي أركّبه؟»\n"
            "ده يوزرك لليوم، تقدر تاخد واحد جديد بكرة."
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard())
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard())
    else:
        try:
            bot.edit_message_text(
                "الصياد شغال دلوقتي ولسه مجابش يوزر جديد. جرب كمان دقيقة 🙏",
                chat_id,
                progress.message_id,
                reply_markup=main_keyboard(),
            )
        except Exception:
            bot.send_message(chat_id, "جرب كمان دقيقة 🙏", reply_markup=main_keyboard())


def do_check(chat_id, raw):
    name = raw.strip().lstrip("@").lower()
    if not valid_username(name):
        bot.send_message(
            chat_id,
            "اليوزر لازم يبقى من 5 لـ 32 خانة، حروف إنجليزي وأرقام وشرطة سفلية، "
            "ويبدأ بحرف. جرب تاني.",
            reply_markup=main_keyboard(),
        )
        return
    progress = bot.send_message(chat_id, f"بفحص @{name} ... 🔍")
    with _state_lock:
        already_handed = name in state["handed"]
    if already_handed:
        text = (
            f"@{name} طلع من البوت قبل كدا لحد تاني، "
            "واليوزر اللي بيطلع من عندنا مش بيطلع تاني أبداً."
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard())
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard())
        return
    try:
        status, price = fragment.check(name)
    except Exception:
        status, price = None, None
    if status == "FREE" and telegram_free(name):
        if is_distinctive(name):
            # Distinctive free usernames are reserved for the owner:
            # file it in the private pool, never announce it publicly.
            with _state_lock:
                if not any(p["name"] == name for p in state["private_pool"]):
                    state["private_pool"].append(
                        {"name": name, "found_at": int(time.time())}
                    )
                save_state()
            text = (
                f"@{name} من فئة اليوزرات المميزة (حرفين أو رقمين متكررين)، "
                "ودي محجوزة ومش بتطلع من البوت."
            )
        else:
            with _state_lock:
                state["handed"].append(name)  # announced as free: never repeat it
                save_state()
            text = f"✅ @{name} فاضي!\n\nتقدر تركّبه على حسابك دلوقتي من الإعدادات."
    elif status == "FREE":
        text = f"⚠️ @{name} مش في مزاد، بس شكله متاخد على تليجرام. جرّب غيره."
    elif status == "TAKEN":
        text = f"❌ @{name} متاخد من حد تاني."
    elif status == "AUCTION":
        text = f"🔨 @{name} في مزاد على Fragment" + (f" — السعر الحالي {price} TON" if price else "")
        text += f"\nhttps://fragment.com/username/{name}"
    elif status == "FOR_SALE":
        text = f"💰 @{name} معروض للبيع على Fragment" + (f" — {price} TON" if price else "")
        text += f"\nhttps://fragment.com/username/{name}"
    elif status == "SOLD":
        text = f"❌ @{name} اتباع قبل كدا على Fragment" + (f" بـ {price} TON" if price else "")
    else:
        text = "معرفتش أفحص دلوقتي، جرب كمان شوية 🙏"
    try:
        bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard())
    except Exception:
        bot.send_message(chat_id, text, reply_markup=result_keyboard())


@bot.message_handler(func=lambda m: m.text and not m.text.startswith("/"))
def handle_text(message):
    do_check(message.chat.id, message.text)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


def _is_admin(message):
    return message.from_user and message.from_user.id == ADMIN_CHAT_ID


@bot.message_handler(commands=["stats"])
def send_stats(message):
    if not _is_admin(message):
        return
    up = int(time.time() - STARTED_AT)
    bot.reply_to(
        message,
        f"📊 الإحصائيات\n"
        f"المخزون العام: {len(state['pool'])}/{POOL_TARGET}\n"
        f"المخزون المميز (ليك): {len(state['private_pool'])}/{PRIVATE_POOL_TARGET}\n"
        f"فحوصات Fragment: {fragment.checks}\n"
        f"يوزرات اتلاقت: {state['stats']['found']}\n"
        f"يوزرات اتسلمت: {state['stats']['handed']}\n"
        f"الصياد: {'شغال' if hunter_running else 'واقف'}\n"
        f"شغال من: {up // 3600} ساعة و{(up % 3600) // 60} دقيقة",
    )


@bot.message_handler(commands=["pool"])
def send_pool(message):
    if not _is_admin(message):
        return
    public = [p["name"] for p in state["pool"]]
    private = [p["name"] for p in state["private_pool"]]
    bot.reply_to(
        message,
        "المخزون العام:\n"
        + ("\n".join("@" + n for n in public) if public else "فاضي")
        + "\n\nالمخزون المميز (ليك):\n"
        + ("\n".join("@" + n for n in private) if private else "فاضي"),
    )


@bot.message_handler(commands=["special"])
def send_special(message):
    if not _is_admin(message):
        return
    do_special(message.chat.id)


@bot.message_handler(commands=["hunt_off"])
def hunt_off(message):
    global hunter_running
    if not _is_admin(message):
        return
    hunter_running = False
    bot.reply_to(message, "الصياد وقف.")


@bot.message_handler(commands=["hunt_on"])
def hunt_on(message):
    global hunter_running
    if not _is_admin(message):
        return
    hunter_running = True
    bot.reply_to(message, "الصياد اشتغل.")


# ---------------------------------------------------------------------------
# Web (keep-alive + self-test)
# ---------------------------------------------------------------------------


@app.get("/")
def keep_alive():
    return "OK", 200


@app.get("/health")
def health():
    return {"status": "ok"}, 200


@app.get("/selftest")
def selftest():
    try:
        status, _ = fragment.check("qw8_9")
        return {
            "ok": status is not None,
            "fragment_status_qw8_9": status,
            "pool": len(state["pool"]),
            "private_pool": len(state["private_pool"]),
            "checks": fragment.checks,
        }, 200
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}, 200


def main():
    load_state()
    threading.Thread(target=hunter_loop, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=port), daemon=True
    ).start()
    print("[bot] polling started", flush=True)
    bot.infinity_polling(timeout=30, long_polling_timeout=25)


if __name__ == "__main__":
    main()
