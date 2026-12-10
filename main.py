"""Quad-username hunter bot.

Hunts free Telegram usernames and hands them out under strict rules:

Tiers (per person):
  - Daily:    underscore quads (ab_12 / ab1_2), 1 per day.
  - Weekly:   distinctive usernames (repeated letter or digit: aa, 11),
              1 per week.
  - Monthly:  rare no-separator 5-char usernames (patterned, meaningful
              words, famous names), 1 per month.
The owner (admin) is exempt from all limits.

Rules:
  - A username is sent ONLY after strict verification at handout time:
    Fragment says it is free (not taken/auction/for sale) AND t.me shows
    no existing chat. Unverifiable usernames are never sent, and a failed
    verification never consumes the user's daily/weekly/monthly slot.
  - A username the bot has ever handed out or announced as free is never
    repeated again (permanent "handed" set).
  - True 4-character usernames cannot be claimed for free (Telegram
    minimum is 5; 4-char names exist only as paid Fragment collectibles),
    so the bot never hands them out; the checker reports their Fragment
    auction status instead.

Fragment check flow (verified live):
  GET fragment.com -> stel_ssid cookie + api hash -> POST /api?hash=...
  type=usernames, method=searchAuctions, query=<name>. The exact-row
  status text decides: Unavailable=FREE, Taken=TAKEN, Sold=SOLD,
  On auction=AUCTION, For sale=FOR_SALE. Fragment's edge blocks plain
  datacenter clients, so requests go through a Chrome-impersonating
  client (curl_cffi) when available.
"""

import json
import os
import random
import re
import threading
import time

import requests
import telebot
from flask import Flask
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

try:
    from curl_cffi import requests as cffi_requests

    HAVE_CFFI = True
except Exception:
    cffi_requests = None
    HAVE_CFFI = False

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "8563853602"))
PORT = int(os.environ.get("PORT", "8000"))
# Force-join gate: users must subscribe to this channel before using the bot.
CHANNEL_USERNAME = os.environ.get("CHANNEL_USERNAME", "oh0on")
_GATE_CACHE_TTL = 120  # seconds
_gate_cache = {}  # user_id -> (allowed, checked_at)
_gate_broken = False  # True when membership cannot be checked (bot not channel admin yet)
_gate_pending = {}  # user_id -> ts of last gate message from THIS bot
_GATE_PENDING_TTL = 24 * 3600
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

POOL_TARGET = 20
DISTINCTIVE_TARGET = 40
RARE_TARGET = 5
DAILY_LIMIT = 24 * 3600
WEEKLY_LIMIT = 7 * 24 * 3600
MONTHLY_LIMIT = 30 * 24 * 3600
STARTED_AT = time.time()

_LETTERS = "abcdefghijklmnopqrstuvwxyz"
_DIGITS = "0123456789"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Username generation
# ---------------------------------------------------------------------------

MEANINGFUL_WORDS = [
    "tiger", "eagle", "ocean", "river", "storm", "cloud", "flame", "stone",
    "light", "night", "dream", "happy", "smile", "queen", "pearl", "amber",
    "coral", "ivory", "maple", "cedar", "birch", "lotus", "tulip", "daisy",
    "lucky", "magic", "royal", "crown", "blade", "arrow", "comet", "orbit",
    "astro", "lunar", "solar", "venus", "pluto", "atlas", "titan", "raven",
    "cobra", "viper", "shark", "whale", "panda", "koala", "zebra", "horse",
    "camel", "oasis", "cairo", "egypt", "sunny", "moon7", "star9", "king7",
    "wolf7", "lion9", "bear5", "gold7", "ruby9", "onyx7", "jade5", "rose7",
    "nova7", "mars9", "zeus7", "hera9", "odin7", "thor9", "hawk7", "nile7",
    "qwert", "asdfg", "zxcvb",
]

FAMOUS_NAMES = [
    "ahmed", "karim", "sarah", "layla", "noura", "fatma", "tarek", "samer",
    "messi", "salah", "omar7", "nour5", "sara9", "rana7", "dina5", "lina9",
    "adam1", "john7", "mike5", "alex9", "emma7", "lily5", "noah7", "liam9",
    "mia99", "yara7", "huda5", "mona9", "reem7", "salma", "hany7", "amr99",
    "zyad7", "seif9", "nadia", "rania", "dalia", "sama7", "jana9", "lama5",
]


def generate_quad() -> str:
    """Daily-tier quads. Owner's rule: similarity everywhere — digits that
    echo a letter's shape, digit sequences, keyboard-adjacent letters.
    5 chars normally; a 6-char regular quad sometimes."""
    l1, l2 = random.choice(_LETTERS), random.choice(_LETTERS)
    style = random.choices(
        ["similar_digit", "digit_seq", "adjacent", "plain", "six"],
        weights=[3, 2, 2, 1, 1],
    )[0]
    if style == "similar_digit":
        d1 = _sim_digit(l1 + l2)
        d2 = _sim_digit(l1 + l2)
        if d1 == d2:  # keep it daily-tier (no repeated digit)
            d2 = random.choice([d for d in _DIGITS if d != d1])
        return random.choice([f"{l1}{l2}_{d1}{d2}", f"{l1}{l2}{d1}_{d2}"])
    if style == "digit_seq":
        start = random.randint(0, 8)
        pair = _DIGITS[start : start + 2]
        if random.random() < 0.5:
            pair = pair[::-1]
        return random.choice([f"{l1}{l2}_{pair}", f"{l1}{l2}{pair[0]}_{pair[1]}"])
    if style == "adjacent":
        rows = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]
        row = random.choice(rows)
        i = random.randint(0, len(row) - 2)
        l1, l2 = row[i], row[i + 1]
        d1, d2 = random.choice(_DIGITS), random.choice(_DIGITS)
        return random.choice([f"{l1}{l2}_{d1}{d2}", f"{l1}{l2}{d1}_{d2}"])
    if style == "six":
        l3 = random.choice(_LETTERS)
        d1 = _sim_digit(l1 + l2 + l3)
        d2 = random.choice(_DIGITS)
        return random.choice([f"{l1}{l2}{l3}_{d1}{d2}", f"{l1}{l2}_{d1}{d2}{l3}"])
    d1, d2 = random.choice(_DIGITS), random.choice(_DIGITS)
    return random.choice([f"{l1}{l2}_{d1}{d2}", f"{l1}{l2}{d1}_{d2}"])


def _letters_of(name):
    return [c for c in name if c.isalpha()]


def _digits_of(name):
    return [c for c in name if c.isdigit()]


# Digits that visually echo a letter (owner's similarity rule).
_SIM_DIGIT = {
    "o": "0", "q": "0", "l": "1", "i": "1", "z": "2", "e": "3",
    "a": "4", "s": "5", "g": "6", "t": "7", "b": "8",
}


def _sim_digit(letters: str) -> str:
    """A digit that looks like one of the given letters, when possible."""
    options = [_SIM_DIGIT[c] for c in letters.lower() if c in _SIM_DIGIT]
    return random.choice(options) if options else random.choice(_DIGITS)


# Glyph-lookalike families (Hl0HI style): characters that visually resemble
# each other. Compared case-insensitively (Telegram usernames are).
_LOOKALIKE_FAMILIES = [
    set("HIL10OT"),  # master family: Hl0HI + T_I_l1 live here (verticals + oval)
    set("O0Q"),
    set("S5"),
    set("Z2"),
    set("B8"),
    set("G69"),
    set("A4"),
    set("E3"),
    set("T7"),
    set("UV"),
]


def is_hl0hi_style(name: str) -> bool:
    """Exact Hl0HI style: EVERY character (letters AND digits together)
    from ONE glyph-lookalike family, a family digit woven in, and a
    repeated letter framing it. 5-6 chars, no separator."""
    if "_" in name:
        return False
    core = name.upper()
    if not (5 <= len(core) <= 6):
        return False
    letters = [c for c in core if c.isalpha()]
    digits = [c for c in core if c.isdigit()]
    if not digits or len(letters) == len(set(letters)):
        return False  # needs a digit and a repeated letter (the frame)
    return any(all(c in fam for c in core) for fam in _LOOKALIKE_FAMILIES)


def generate_hl0hi() -> str:
    """Hl0HI-exact names: one lookalike family for letters+digits alike,
    digit in the middle, repeated-letter frame. Master family weighted
    highest — it is the richest (H, I, L, 1, 0, O)."""
    fams = [f for f in _LOOKALIKE_FAMILIES if any(c.isdigit() for c in f)]
    fam = random.choices(fams, weights=[6] + [1] * (len(fams) - 1))[0]
    letters = [c for c in fam if c.isalpha()]
    digits = [c for c in fam if c.isdigit()]
    a = random.choice(letters)
    b = random.choice(letters)
    c = random.choice(letters)
    d = random.choice(digits)
    d2 = random.choice(digits)
    patterns = [
        f"{a}{b}{d}{a}{c}",       # Hl0HI: frame A..A, digit middle
        f"{a}{b}{d}{b}{a}",       # mirror
        f"{a}{b}{d}{a}{b}",       # frame + echo
        f"{a}{a}{d}{b}{c}",       # double head
        f"{a}{b}{d}{c}{a}",       # frame, digit middle
        f"{a}{b}{d}{a}{c}{b}",    # 6-char frame (very distinctive only)
        f"{a}{b}{d2}{d}{a}{c}",   # 6-char, two family digits
    ]
    # Owner's rule: 5 chars is the standard and the hunting focus;
    # 6 chars only as a rare ceiling when very distinctive.
    return random.choices(patterns, weights=[4, 4, 4, 3, 4, 1, 1])[0].lower()


def is_lookalike(name: str) -> bool:
    """Glyph-lookalike name: at least 3 characters from one lookalike
    family (counting repeats) including a family digit. Underscores
    are ignored, so T_I_l1 counts (T, I, L, 1 — one vertical-glyph
    family). Core length 4-6."""
    core = name.replace("_", "").upper()
    if not (4 <= len(core) <= 6):
        return False
    for fam in _LOOKALIKE_FAMILIES:
        fam_digits = [c for c in fam if c.isdigit()]
        if sum(1 for c in core if c in fam) >= 3 and any(
            c in fam_digits for c in core
        ):
            return True
    return False


def generate_til1() -> str:
    """T_I_l1 style (the owner's own username): single vertical-glyph
    letters separated by underscores, ending in a lookalike letter+digit
    pair (l1 / i1 / o0). One glyph family throughout — the same visual
    stroke repeated. 5 chars is the standard; the 6-char canonical
    L_L_l1 form is a rare ceiling only."""
    verticals = "tilh"
    a = random.choice(verticals)
    b = random.choice(verticals)
    end = random.choice(["l1", "l1", "i1", "l1", "i1"])
    patterns = [
        f"{a}{b}_{end}",       # TI_l1 (5)
        f"{a}_{end}{b}",       # T_l1I (5)
        f"{a}_{b}{end[0]}1",   # T_Il1 (5)
        f"{a}{a}_{end}",       # TT_l1 repeated frame (5)
        f"{end}_{a}{b}",       # l1_TI (5)
        f"{a}{b}{end}{b}",     # no-separator blend: TIl1I (5)
        f"{a}_{b}_o0",         # oval ending (6, ceiling)
        f"{a}_{b}_{end}",      # T_I_l1 canonical (6, ceiling)
    ]
    return random.choices(patterns, weights=[4, 3, 2, 3, 2, 2, 1, 1])[0]


def generate_lookalike() -> str:
    """Hl0HI-style names: lookalike glyphs, a digit woven in, framed or
    mirrored repeats. 5-6 chars, no separator, starts with a letter."""
    fam = random.choice(_LOOKALIKE_FAMILIES)
    letters = [c for c in fam if c.isalpha()]
    digits = [c for c in fam if c.isdigit()]
    a = random.choice(letters)
    b = random.choice(letters)
    d = random.choice(digits) if digits else random.choice(_DIGITS)
    d2 = random.choice(_DIGITS)
    patterns = [
        f"{a}{b}{d}{a}{b}",          # frame: Hl0HI
        f"{a}{b}{d}{b}{a}",          # mirror
        f"{a}{a}{d}{b}{b}",          # double pairs
        f"{a}{d}{a}{d}{b}",          # alternating
        f"{a}{b}{d}{a}{d2}{b}",      # 6-char frame
        f"{a}{b}{b}{d}{a}",          # inner double
        f"{a}{d}{b}{b}{a}{d2}",      # 6-char mirror-ish
    ]
    name = random.choices(patterns, weights=[3, 3, 2, 2, 1, 2, 1])[0]
    return name.lower()


def is_distinctive(name: str) -> bool:
    """Distinctive: a repeated letter/digit (aa, 11, ...), or an
    Hl0HI-style glyph-lookalike name."""
    letters = _letters_of(name)
    digits = _digits_of(name)
    if len(letters) != len(set(letters)) or len(digits) != len(set(digits)):
        return True
    return is_lookalike(name)


_KEYBOARD_ROWS = ("qwertyuiop", "asdfghjkl", "zxcvbnm")


def _has_sequence(name: str) -> bool:
    """3+ consecutive letters (abc) or digits (123) in order."""
    for i in range(len(name) - 2):
        a, b, c = name[i], name[i + 1], name[i + 2]
        if a.isalpha() and b.isalpha() and c.isalpha():
            if ord(b) - ord(a) == 1 and ord(c) - ord(b) == 1:
                return True
            if ord(a) - ord(b) == 1 and ord(b) - ord(c) == 1:
                return True
        if a.isdigit() and b.isdigit() and c.isdigit():
            if int(b) - int(a) == 1 and int(c) - int(b) == 1:
                return True
            if int(a) - int(b) == 1 and int(b) - int(c) == 1:
                return True
    return False


def _is_keyboard_walk(name: str) -> bool:
    for row in _KEYBOARD_ROWS:
        for i in range(len(name) - 3):
            if name[i : i + 4] in row or name[i : i + 4] in row[::-1]:
                return True
    return False


def is_rare_worthy(name: str) -> bool:
    """Rare tier bar (owner's definition, 2026-12-03): a rare name is
    FIVE chars made of TWO similar pairs plus ONE different character
    (ii440 = ii + 44 + 0; an underscore may be the different char).
    Meaningful words / famous names and clean patterns (palindrome,
    sequence, keyboard walk) also count as rare."""
    if len(name) != 5:
        return False
    if is_rare_pairs(name):
        return True
    if "_" in name:
        return False
    if name == name[::-1] or _has_sequence(name) or _is_keyboard_walk(name):
        return True
    base = name.rstrip("0123456789")
    if name in MEANINGFUL_WORDS or name in FAMOUS_NAMES:
        return True
    if len(base) >= 3 and (base in MEANINGFUL_WORDS or base in FAMOUS_NAMES):
        return True
    return False


# Letter -> digit glyph twins: when a letter appears, its lookalike
# digit belongs with it (o with 0, l/i with 1, s with 5, ...).
_GLYPH_TWINS = {
    "o": "0", "q": "0", "l": "1", "i": "1", "z": "2", "e": "3",
    "a": "4", "s": "5", "g": "6", "t": "7", "b": "8",
}


def _has_glyph_pair(core: str) -> bool:
    """True when some letter in core appears together with its
    lookalike digit twin (o+0, l+1, s+5, ...)."""
    low = core.lower()
    return any(
        letter in low and twin in low for letter, twin in _GLYPH_TWINS.items()
    )


def is_similar2(name: str) -> bool:
    """Distinctive signature style (owner's rule): similar everywhere
    with at most TWO differing characters — at least 3 characters
    from one glyph-lookalike family, at most 2 outsiders, a family
    digit, a letter+digit glyph pair (o with 0), and a repeated
    letter or near-total family dominance. Underscores ignored."""
    core = name.replace("_", "").upper()
    if not (4 <= len(core) <= 6):
        return False
    if not _has_glyph_pair(core):
        return False
    letters = [c for c in core if c.isalpha()]
    repeated = len(letters) != len(set(letters))
    for fam in _LOOKALIKE_FAMILIES:
        fam_count = sum(1 for c in core if c in fam)
        outsiders = len(core) - fam_count
        has_fam_digit = any(c in fam and c.isdigit() for c in core)
        if fam_count >= 3 and outsiders <= 2 and has_fam_digit:
            if repeated or fam_count >= 4:
                return True
    return False


_GLYPH_US_LETTERS = "hiltonqaesgbz"


def is_glyph_underscore(name: str) -> bool:
    """Owner's N_H_0 style (2026-12-03): five chars of glyph-lookalike
    letters and a twin digit separated by underscores — N_H_0, H_T_0,
    T_L1. The underscores frame the glyphs; the digit echoes a letter."""
    if len(name) != 5 or "_" not in name:
        return False
    core = name.replace("_", "")
    if not (3 <= len(core) <= 4):
        return False
    letters = [c for c in core if c.isalpha()]
    digits = [c for c in core if c.isdigit()]
    if not letters or not digits:
        return False
    if any(c not in _GLYPH_US_LETTERS for c in letters):
        return False
    twins = {_GLYPH_TWINS.get(c) for c in letters}
    if any(d in twins for d in digits):
        return True
    # Vertical-glyph letters (h/i/l/t/o/n) pair with 0/1 visually.
    return all(c in "hilton" for c in letters) and all(
        d in "01" for d in digits
    )


def generate_glyph_underscore() -> str:
    """N_H_0-style distinctive names: glyph letters + twin digit,
    framed by underscores."""
    for _ in range(50):
        a = random.choices(_GLYPH_US_LETTERS, weights=[3, 3, 3, 3, 2, 3, 1, 1, 1, 1, 1, 1, 1])[0]
        b = random.choices(_GLYPH_US_LETTERS, weights=[3, 3, 3, 3, 2, 3, 1, 1, 1, 1, 1, 1, 1])[0]
        d = _GLYPH_TWINS.get(a) or _GLYPH_TWINS.get(b) or random.choice("01")
        patterns = [
            f"{a}_{b}_{d}",
            f"{a}_{b}{d}",
            f"{a}{b}_{d}",
            f"{a}_{d}_{b}",
            f"{a}_{d}{b}",
        ]
        name = random.choices(patterns, weights=[3, 2, 2, 1, 1])[0]
        if is_glyph_underscore(name) and claimable_format(name):
            return name
    return "n_h_0"


def is_distinctive_tier(name: str) -> bool:
    """The distinctive pool's bar: the similar-with-at-most-two-
    differences style, the exact Hl0HI style, or the owner's
    N_H_0 glyph-underscore style."""
    return is_similar2(name) or is_hl0hi_style(name) or is_glyph_underscore(name)


def generate_similar2() -> str:
    """Distinctive signature names: one glyph family, a letter+digit
    glyph pair woven in, and at most two outsider characters.
    Always passes is_similar2."""
    fams = [f for f in _LOOKALIKE_FAMILIES if any(c.isdigit() for c in f)]
    for _ in range(50):
        fam = random.choices(fams, weights=[6] + [1] * (len(fams) - 1))[0]
        letters = [c for c in fam if c.isalpha()]
        digits = [c for c in fam if c.isdigit()]
        a = random.choice(letters)
        b = random.choice(letters)
        # digit = glyph twin of a used letter when possible (o -> 0)
        twin = _GLYPH_TWINS.get(a.lower()) or _GLYPH_TWINS.get(b.lower())
        d = twin if twin in digits else random.choice(digits)
        out_letters = [c for c in _LETTERS if c.upper() not in fam]
        out_any = [c for c in (_LETTERS + _DIGITS) if c.upper() not in fam]
        x = random.choice(out_any)
        y = random.choice(out_any)
        xl = random.choice(out_letters)
        patterns = [
            f"{a}{b}{d}{a}{x}",    # one outsider
            f"{a}{b}{d}{x}{a}",
            f"{a}{x}{d}{a}{b}",
            f"{a}{b}{d}{x}{y}",    # two outsiders
            f"{a}{x}{d}{b}{y}",
            f"{a}{a}{d}{x}{b}",
            f"{a}_{b}{d}{x}",      # underscore variants (5 chars)
            f"{a}{b}_{d}{x}",
            f"{a}{d}_{a}{x}",
            f"{a}_{a}{d}{x}",
            f"{xl}{a}{b}{d}{a}",   # outsider letter leads
        ]
        name = random.choices(
            patterns, weights=[3, 3, 2, 2, 2, 2, 2, 2, 1, 1, 1]
        )[0].lower()
        if is_similar2(name):
            return name
    # Guaranteed fallback: master family, o+0 pair, repeated frame
    x = random.choice([c for c in _LETTERS if c.upper() not in _LOOKALIKE_FAMILIES[0]])
    return f"oh0o{x}"


def generate_distinctive() -> str:
    # Signature styles lead: similar-with-at-most-two-differences
    # (glyph pairs like o+0), Hl0HI-exact, and T_I_l1. Output always
    # passes the distinctive tier bar.
    for _ in range(30):
        kind = random.choices(
            ["similar2", "hl0hi", "til1", "glyph_us", "lookalike", "quad_letters", "quad_both"],
            weights=[5, 4, 4, 4, 2, 1, 1],
        )[0]
        if kind == "glyph_us":
            name = generate_glyph_underscore()
        elif kind == "similar2":
            name = generate_similar2()
        elif kind == "hl0hi":
            name = generate_hl0hi()
        elif kind == "til1":
            name = generate_til1()
        elif kind == "lookalike":
            name = generate_lookalike()
        elif kind == "quad_letters":
            l = random.choice(_LETTERS)
            d1 = _sim_digit(l)
            d2 = random.choice(_DIGITS)
            name = random.choice([f"{l}{l}_{d1}{d2}", f"{l}{l}{d1}_{d2}"])
        else:  # quad_both
            l = random.choice(_LETTERS)
            d = _sim_digit(l)
            name = random.choice([f"{l}{l}_{d}{d}", f"{l}{l}{d}_{d}"])
        if is_distinctive_tier(name):
            return name
    return generate_similar2()


def _patterned() -> str:
    kind = random.choice(["seq_letters", "seq_digits", "doubles", "palindrome", "walk"])
    if kind == "seq_letters":
        start = random.randint(0, 23)
        letters = _LETTERS[start : start + 3]
        return letters + random.choice(_DIGITS) + random.choice(_DIGITS)
    if kind == "seq_digits":
        start = random.randint(0, 7)
        digits = _DIGITS[start : start + 3]
        return random.choice(_LETTERS) + random.choice(_LETTERS) + digits
    if kind == "doubles":
        a, b = random.choice(_LETTERS), random.choice(_LETTERS)
        return a + a + b + random.choice(_DIGITS) + random.choice(_DIGITS)
    if kind == "palindrome":
        a, b = random.choice(_LETTERS), random.choice(_LETTERS)
        return a + b + random.choice(_LETTERS) + b + a
    walks = ["qwert", "asdfg", "zxcvb", "qwerty"[:5], "1qaz2"[:5]]
    walk = random.choice(walks)
    return walk if walk[0].isalpha() else "q" + walk[1:]


def _stylish() -> str:
    """ix3raY-style: 5 chars standard (6 only occasionally), letters
    dominant, 1-2 digits embedded that echo a letter's shape, a letter
    echoed for repetition, pronounceable-ish (at least one vowel)."""
    vowels = "aeiou"
    consonants = "bcdfghjklmnpqrstvwxz"
    templates = ["LLDLL", "LDLLL", "LLLDL", "LLDLLL", "LDLLLL", "LLLDLL"]
    template = random.choices(templates, weights=[3, 3, 3, 1, 1, 1])[0]
    letters = [random.choice(consonants + vowels) for _ in template if _ == "L"]
    # repetition is mandatory: echo one letter into another letter slot
    if len(letters) >= 3:
        src = random.randrange(len(letters))
        dst = random.choice([i for i in range(len(letters)) if i != src])
        letters[dst] = letters[src]
    if not any(v in letters for v in vowels):
        letters[random.randrange(len(letters))] = random.choice(vowels)
    chars, li = [], 0
    for c in template:
        if c == "L":
            chars.append(letters[li])
            li += 1
        else:
            chars.append(_sim_digit("".join(letters)))
    return "".join(chars)


def is_rare_similar(name: str) -> bool:
    """Rare signature style (owner's idea): similar in every
    character except ONE. Two forms, both 5 chars:
    (a) no separator: FOUR characters from one glyph-lookalike
        family and exactly ONE outsider character;
    (b) one underscore: the four glyphs all from one family and
        the underscore itself is the single difference.
    Both need a family digit and a repeated family letter."""
    if len(name) != 5:
        return False
    if "_" in name:
        if name.count("_") != 1 or name.startswith("_") or name.endswith("_"):
            return False
        core = name.replace("_", "").upper()
        for fam in _LOOKALIKE_FAMILIES:
            if all(c in fam for c in core):
                fam_digits = [c for c in core if c.isdigit()]
                fam_letters = [c for c in core if c.isalpha()]
                if fam_digits and len(fam_letters) != len(set(fam_letters)):
                    return True
        return False
    core = name.upper()
    for fam in _LOOKALIKE_FAMILIES:
        fam_chars = [c for c in core if c in fam]
        if len(fam_chars) != 4:
            continue
        fam_digits = [c for c in fam_chars if c.isdigit()]
        fam_letters = [c for c in fam_chars if c.isalpha()]
        if fam_digits and len(fam_letters) != len(set(fam_letters)):
            return True
    return False


# Owner's rare definition (2026-12-03): a rare username is FIVE chars
# made of TWO similar pairs plus ONE different character — e.g. ii440
# (ii + 44 + 0), ll400 (ll + 00 + 4). A pair is two identical chars or
# two glyph lookalikes (i+1, o+0, a+4, ...). An underscore may be the
# single different character (aa_4a).
_PAIR_GROUPS = [
    {"i", "l", "t", "1", "7"},
    {"o", "q", "0"},
    {"a", "4"},
    {"e", "3"},
    {"s", "5"},
    {"g", "6", "9"},
    {"b", "8"},
    {"z", "2"},
    {"h"},
]


def _pair_group(ch: str):
    for g in _PAIR_GROUPS:
        if ch in g:
            return g
    return {ch}


def _pair_similar(a: str, b: str) -> bool:
    return a == b or b in _pair_group(a)


def _two_pairs(chars) -> bool:
    """True when 4 chars split into two similar pairs (any pairing)."""
    a, b, c, d = chars
    return (
        (_pair_similar(a, b) and _pair_similar(c, d))
        or (_pair_similar(a, c) and _pair_similar(b, d))
        or (_pair_similar(a, d) and _pair_similar(b, c))
    )


def is_rare_pairs(name: str) -> bool:
    """Owner's rare pattern: two similar pairs + one different char.
    The different char must not be similar to any pair char."""
    if len(name) != 5:
        return False
    name = name.lower()
    if "_" in name:
        if name.count("_") != 1 or name.startswith("_") or name.endswith("_"):
            return False
        return _two_pairs(list(name.replace("_", "")))
    for s in range(5):
        single = name[s]
        rest = [name[i] for i in range(5) if i != s]
        if any(_pair_similar(single, c) for c in rest):
            continue
        if _two_pairs(rest):
            return True
    return False


def _pick_pair(group):
    """One similar pair from a glyph group, biased to digit-involving
    mixes (letter+digit twin or digit pair): names built from digits
    and underscores were rarely owned before, so Telegram's
    released-username cooldown almost never blocks them."""
    chars = sorted(group)
    letters = [c for c in chars if c.isalpha()]
    digits = [c for c in chars if c.isdigit()]
    r = random.random()
    if digits and letters and r < 0.55:
        pair = [random.choice(letters), random.choice(digits)]
        random.shuffle(pair)
        return pair
    if digits and r < 0.75:
        d = random.choice(digits)
        return [d, d]
    c = random.choice(chars)
    return [c, c] if random.random() < 0.6 else [c, random.choice(chars)]


def generate_rare_pairs() -> str:
    """Rare names in the owner's pattern: pair + pair + one different
    char (ii440 style), generated setability-safe: digit-involving
    pairs and a frequent underscore single, so Telegram's cooldown
    on previously-owned names almost never applies."""
    for _ in range(60):
        g1 = random.choice(_PAIR_GROUPS)
        if random.random() < 0.3:
            g2 = g1
        else:
            g2 = random.choice([g for g in _PAIR_GROUPS if g is not g1])
        others = [g for g in _PAIR_GROUPS if g is not g1 and g is not g2]
        g3 = random.choice(others)
        a1, a2 = _pick_pair(g1)
        b1, b2 = _pick_pair(g2)
        if random.random() < 0.5:
            z = "_"
        else:
            z = random.choice(sorted(g3))
        patterns = [
            [a1, a2, b1, b2, z],
            [a1, a2, z, b1, b2],
            [z, a1, a2, b1, b2],
            [a1, b1, a2, b2, z],
            [a1, b1, z, a2, b2],
            [z, a1, b1, a2, b2],
        ]
        name = "".join(random.choices(patterns, weights=[3, 2, 2, 1, 1, 1])[0])
        if name[0].isdigit() or name.startswith("_") or name.endswith("_"):
            continue
        if is_rare_pairs(name) and claimable_format(name):
            return name
    return "ii440"


def generate_rare_similar() -> str:
    """Rare signature names: one glyph family everywhere except a
    single outsider character. Master family weighted highest."""
    fams = [f for f in _LOOKALIKE_FAMILIES if any(c.isdigit() for c in f)]
    fam = random.choices(fams, weights=[6] + [1] * (len(fams) - 1))[0]
    letters = [c for c in fam if c.isalpha()]
    digits = [c for c in fam if c.isdigit()]
    a = random.choice(letters)
    b = random.choice(letters)
    d = random.choice(digits)
    out_letters = [c for c in _LETTERS if c.upper() not in fam]
    out_any = [c for c in (_LETTERS + _DIGITS) if c.upper() not in fam]
    x = random.choice(out_any)
    xl = random.choice(out_letters)
    patterns = [
        f"{a}{b}{d}{a}{x}",    # outsider at the end
        f"{a}{b}{d}{x}{a}",    # outsider before the frame
        f"{a}{x}{d}{a}{b}",    # outsider early
        f"{a}{b}{x}{d}{a}",    # outsider middle
        f"{a}{a}{d}{x}{b}",    # double head + outsider
        f"{xl}{a}{b}{d}{a}",   # outsider letter leads
        f"{a}{b}_{d}{a}",      # underscore is the one difference
        f"{a}{d}_{a}{b}",
        f"{a}_{b}{d}{a}",
        f"{a}{b}{d}_{a}",
    ]
    return random.choices(patterns, weights=[3, 3, 2, 2, 2, 1, 2, 2, 2, 1])[0].lower()


def generate_rare() -> str:
    """Rare candidates in the owner's pattern: two similar pairs plus
    one different character (ii440 style). Meaningful words and famous
    names stay in the mix. No plain random names."""
    for _ in range(30):
        kind = random.choices(
            ["pairs", "word", "name", "patterned"],
            weights=[8, 1, 1, 1],
        )[0]
        if kind == "pairs":
            name = generate_rare_pairs()
        elif kind == "patterned":
            name = _patterned()
        elif kind == "word":
            name = random.choice(MEANINGFUL_WORDS)
        else:
            name = random.choice(FAMOUS_NAMES)
        if is_rare_worthy(name):
            return name
    return generate_rare_pairs()


# Owner's "certain" rule (2026-12-03): the bot sends distinctive
# usernames only, and only ones that are near-certainly settable.
# Telegram cooldown-blocks previously-owned names invisibly, so a
# name is "certain" when it is distinctive AND carries entropy that
# makes prior ownership implausible: a letter outside the attractive
# glyph set (the letters name-hunters chase), or an SY_T4-style
# underscore pattern. ii400/h_t_0 (all-glyph) failed live; vv33j-style
# names pass.
_GLYPH_LETTERS = set("hiltonqaesgbz")
_SYT4_RE = re.compile(
    r"^([a-z]{2}[0-9]_[0-9]|[a-z]{2}_[0-9]{2}|[a-z]_[a-z][0-9]{2}|[a-z]{2}[0-9]{2}_[a-z]|[a-z]_[a-z]{2}[0-9])$"
)


def is_certain(name: str) -> bool:
    if not (
        is_distinctive_tier(name) or is_rare_pairs(name) or _SYT4_RE.match(name)
    ):
        return False
    # Entropy is mandatory (2026-12-03 live lesson: zz9_9 — SY_T4
    # pattern but all-glyph symmetric letters — was cooldown-blocked).
    # The underscore pattern alone is not entropy.
    letters = [c for c in name if c.isalpha()]
    return any(c not in _GLYPH_LETTERS for c in letters)


def generate_certain() -> str:
    """Distinctive names built to be near-certainly never owned."""
    roll = random.random()
    if roll < 0.35:
        # Large-space repetitive shapes with non-glyph letters
        # (~17k names each). Small-space alternations (XdXdS, only
        # ~1.5k) were mostly previously owned despite v0v0m setting
        # once (2026-12-03 live tests).
        nonglyph = "cdfjkmpruvwxy"
        x, y, z = random.sample(nonglyph, 3)
        d = random.choice("0123456789")
        shape = random.random()
        if shape < 0.4:
            return f"{x}{d}{y}{d}{z}"  # repeated digit pair
        if shape < 0.7:
            return f"{x}{x}{d}{y}{z}"  # letter pair
        return f"{x}{y}{x}{z}{d}"  # first letter repeats
    if roll < 0.65:
        # rare pairs anchored on non-glyph letters
        for _ in range(30):
            name = generate_rare_pairs()
            if is_certain(name):
                return name
        return generate_rare_pairs()
    if roll < 0.8:
        # SY_T4-style: two random letters + digit/underscore pattern
        letters = "abcdefghijklmnopqrstuvwxyz"
        a, b = random.choice(letters), random.choice(letters)
        d1, d2 = random.choice("0123456789"), random.choice("0123456789")
        pattern = random.choice(
            [
                f"{a}{b}{d1}_{d2}",
                f"{a}{b}_{d1}{d2}",
                f"{a}_{b}{d1}{d2}",
                f"{a}_{b}{b}{d1}",
                f"{a}{a}{d1}_{d2}",
            ]
        )
        return pattern
    for _ in range(30):
        name = generate_glyph_underscore()
        if is_certain(name):
            return name
    return generate_glyph_underscore()


def classify(name: str):
    """Which pool a verified-free username belongs to. Owner's length
    rule: 5 chars is the premium standard; a 6-char name counts as rare
    only when very distinctive, otherwise it is a regular (daily) name.
    A plain 5-char no-separator name with no distinctiveness belongs
    nowhere (None) — every tier must show repetition/similarity.
    The rare pattern (two similar pairs + one different character)
    files as rare even though it is also distinctive. Owner's cap
    (2026-12-03): distinctive/rare names never exceed 5 chars."""
    if len(name) >= 6:
        return "pool"
    if is_rare_pairs(name):
        return "rare_pool"
    if is_distinctive_tier(name):
        return "distinctive_pool"
    if "_" in name:
        return "pool"
    if is_rare_worthy(name):
        return "rare_pool"
    return None


_FORMAT_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")


def valid_telegram_format(name: str) -> bool:
    """Format Telegram accepts for checking (4-32 chars for market info)."""
    if not _FORMAT_RE.match(name):
        return False
    if name.endswith("_") or "__" in name:
        return False
    return True


def claimable_format(name: str) -> bool:
    """Format that can actually be claimed free in Telegram settings."""
    return valid_telegram_format(name) and len(name) >= 5


# ---------------------------------------------------------------------------
# Fragment client (Chrome-impersonating when curl_cffi is available)
# ---------------------------------------------------------------------------


class FragmentClient:
    def __init__(self):
        self.session = None
        self.api_hash = None
        self.checks = 0
        self.last_ok = False
        self._lock = threading.Lock()

    def _new_session(self):
        if HAVE_CFFI:
            s = cffi_requests.Session(impersonate="chrome")
        else:
            s = requests.Session()
        s.headers.update(
            {
                "User-Agent": _UA,
                "Accept": "text/html,application/xhtml+xml,application/json,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        return s

    def _ensure(self):
        if self.session is not None and self.api_hash:
            return
        self.session = self._new_session()
        resp = self.session.get("https://fragment.com/", timeout=25)
        resp.raise_for_status()
        m = re.search(r"api\?hash=([0-9a-f]{16,})", resp.text)
        if not m:
            raise RuntimeError("fragment api hash not found")
        self.api_hash = m.group(1)

    def _reset(self):
        self.session = None
        self.api_hash = None

    def check(self, name: str):
        """Return (status, price). status in FREE/TAKEN/SOLD/AUCTION/
        FOR_SALE/UNKNOWN. Raises on transport failure after one rebuild."""
        with self._lock:
            last_exc = None
            for attempt in range(2):
                try:
                    self._ensure()
                    resp = self.session.post(
                        f"https://fragment.com/api?hash={self.api_hash}",
                        data={
                            "type": "usernames",
                            "method": "searchAuctions",
                            "query": name,
                        },
                        headers={"X-Requested-With": "XMLHttpRequest"},
                        timeout=25,
                    )
                    resp.raise_for_status()
                    self.checks += 1
                    self.last_ok = True
                    body = resp.text
                    if body.lstrip().startswith("{"):
                        try:
                            body = resp.json().get("html", body)
                        except Exception:
                            pass
                    return self._parse(body, name)
                except Exception as exc:
                    last_exc = exc
                    self._reset()
                    time.sleep(2)
            self.last_ok = False
            raise last_exc

    @staticmethod
    def _parse(html: str, name: str):
        marker = f'<div class="table-cell-value tm-value">@{name}</div>'
        idx = html.find(marker)
        if idx < 0:
            return "UNKNOWN", None
        window = html[idx : idx + 1200]
        m = re.search(r'tm-status-[a-z-]+">([^<]+)<', window)
        status_text = m.group(1).strip() if m else ""
        price_m = re.search(r'icon-ton">([\d,]+)<', window)
        price = price_m.group(1) if price_m else None
        mapping = {
            "Unavailable": "FREE",
            "Taken": "TAKEN",
            "Sold": "SOLD",
            "On auction": "AUCTION",
            "Available": "AUCTION",  # unminted collectible: biddable, not free
            "For sale": "FOR_SALE",
        }
        return mapping.get(status_text, "UNKNOWN"), price


fragment = FragmentClient()


def telegram_free(name: str) -> bool:
    """True when t.me shows no existing chat for the username."""
    try:
        if HAVE_CFFI:
            resp = cffi_requests.get(
                f"https://t.me/{name}",
                headers={"User-Agent": _UA},
                impersonate="chrome",
                timeout=20,
            )
        else:
            resp = requests.get(
                f"https://t.me/{name}", headers={"User-Agent": _UA}, timeout=20
            )
        return "tgme_page_title" not in resp.text
    except Exception:
        return False


def verify_claimable(name: str, internal: bool = False):
    """Strict verification. True = claimable free right now.
    False = definitively not claimable. None = could not verify
    (transport failure) — such usernames must never be sent.
    Layers: Fragment FREE + t.me free + (when configured) Telegram's
    own internal username check via MTProto, which is the only layer
    that sees Telegram's released-username cooldown."""
    if not claimable_format(name):
        return False
    for _ in range(3):
        try:
            status, _price = fragment.check(name)
        except Exception:
            time.sleep(2)
            continue
        if status != "FREE":
            return False
        if not telegram_free(name):
            return False
        if internal:
            # Internal (user-session) check is reserved for handout
            # moments to keep the secondary account's usage minimal
            # (نور, 2026-12-03: the second account matters too).
            mt = mtproto_available(name)
            if mt is False:
                return False
        return True
    return None


# ---------------------------------------------------------------------------
# MTProto internal username check (authoritative setability)
# Fragment + t.me cannot see Telegram's cooldown on previously-owned
# usernames; bots.checkBotUsername can. Needs TG_API_ID/TG_API_HASH env
# (owner-created at my.telegram.org) and runs on the bot's own session.
# ---------------------------------------------------------------------------

_mt_client = None
_mt_loop = None
_mt_lock = threading.Lock()
_mt_cache = {}
_MT_CACHE_TTL = 3600


_mt_last_error = None
_mt_last_call = 0.0


def _mt_start():
    global _mt_client, _mt_loop
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not api_id or not api_hash:
        return False

    session_str = os.environ.get("TG_SESSION", "").strip()

    def _run():
        global _mt_client, _mt_loop, _mt_last_error
        try:
            import asyncio

            from telethon import TelegramClient
            from telethon.sessions import StringSession

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            if session_str:
                # User session (نور's secondary account, 2026-12-03):
                # read-only account.checkUsername only, paced calls.
                # connect() can hang from some egress routes: bound it
                # with a timeout and retry, alternating transports.
                from telethon.network import ConnectionTcpObfuscated

                client = None
                last_exc = None
                for attempt in range(1, 21):
                    try:
                        conn = ConnectionTcpObfuscated if attempt % 2 == 0 else None
                        kwargs = dict(
                            loop=loop,
                            connection_retries=2,
                            retry_delay=2,
                            timeout=15,
                            request_retries=2,
                        )
                        if conn is not None:
                            kwargs["connection"] = conn
                        client = TelegramClient(
                            StringSession(session_str), int(api_id), api_hash, **kwargs
                        )
                        loop.run_until_complete(
                            asyncio.wait_for(client.connect(), timeout=25)
                        )
                        if not loop.run_until_complete(
                            asyncio.wait_for(client.is_user_authorized(), timeout=15)
                        ):
                            raise RuntimeError("TG_SESSION not authorized")
                        break
                    except Exception as exc:
                        last_exc = exc
                        _mt_last_error = f"attempt {attempt}: {type(exc).__name__}: {exc}"
                        print(f"[mtproto] {_mt_last_error}", flush=True)
                        try:
                            loop.run_until_complete(client.disconnect())
                        except Exception:
                            pass
                        client = None
                        time.sleep(20)
                if client is None:
                    raise RuntimeError(f"connect failed after retries: {last_exc}")
                mode = "user"
            else:
                client = TelegramClient(
                    StringSession(), int(api_id), api_hash, loop=loop
                )
                client.start(bot_token=BOT_TOKEN)
                mode = "bot"
            _mt_client = client
            _mt_loop = loop
            print(f"[mtproto] internal username check active ({mode})", flush=True)
            loop.run_forever()
        except Exception as exc:
            _mt_last_error = f"{type(exc).__name__}: {exc}"
            print(f"[mtproto] disabled: {_mt_last_error}", flush=True)
            _mt_client = None
            _mt_loop = None

    threading.Thread(target=_run, daemon=True).start()
    for _ in range(30):
        if _mt_client is not None:
            return True
        if _mt_last_error:
            return False
        time.sleep(1)
    return _mt_client is not None


def mtproto_available(name: str):
    """True = Telegram itself says the username can be set.
    False = occupied/invalid/collectible-purchase only.
    None = checker unavailable (not configured or transport error)."""
    if _mt_client is None:
        return None
    now = time.time()
    with _mt_lock:
        hit = _mt_cache.get(name)
        if hit and now - hit[0] < _MT_CACHE_TTL:
            return hit[1]
    try:
        import asyncio

        from telethon.errors import (
            UsernameInvalidError,
            UsernameOccupiedError,
            UsernamePurchaseAvailableError,
        )
        from telethon.tl.functions.bots import CheckUsernameRequest

        async def _check():
            # Conservative pacing protects the user session: at most
            # one internal check every 2 seconds, FloodWait = back off.
            global _mt_last_call
            wait = 2.0 - (time.time() - _mt_last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            _mt_last_call = time.time()
            if os.environ.get("TG_SESSION", "").strip():
                from telethon.tl.functions.account import (
                    CheckUsernameRequest as AccountCheckUsernameRequest,
                )

                return await _mt_client(
                    AccountCheckUsernameRequest(username=name)
                )
            try:
                return await _mt_client(CheckUsernameRequest(username=name))
            except Exception as exc:
                if type(exc).__name__ != "BotMethodInvalidError":
                    raise
                # bots.checkUsername is restricted for bot sessions on the
                # current layer; channels.checkUsername (bot is admin of
                # the gate channel) runs the same availability logic.
                from telethon.tl.functions.channels import (
                    CheckUsernameRequest as ChannelCheckUsernameRequest,
                )

                channel = await _mt_client.get_entity(CHANNEL_USERNAME)
                return await _mt_client(
                    ChannelCheckUsernameRequest(channel=channel, username=name)
                )

        fut = asyncio.run_coroutine_threadsafe(_check(), _mt_loop)
        result = bool(fut.result(timeout=20))
    except Exception as exc:
        if type(exc).__name__ in (
            "UsernameOccupiedError",
            "UsernameInvalidError",
            "UsernamePurchaseAvailableError",
        ):
            result = False
        else:
            global _mt_last_error
            _mt_last_error = f"{type(exc).__name__}: {exc}"
            print(f"[mtproto] check failed for @{name}: {_mt_last_error}", flush=True)
            return None
    with _mt_lock:
        _mt_cache[name] = (now, result)
        if len(_mt_cache) > 2000:
            _mt_cache.clear()
    return result


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_state_lock = threading.Lock()
# handed: every username ever handed out or announced free. Permanent.
state = {
    "pool": [],
    "distinctive_pool": [],
    "rare_pool": [],
    "seen": [],
    "handed": [],
    "stats": {"found": 0, "handed": 0},
    "users": {},  # uid -> {"daily": {at,name}, "weekly": {...}, "monthly": {...}}
}


UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
UPSTASH_KEY = "quadbot:state"


def _upstash_get():
    """Load state JSON from Upstash Redis (REST). None when unset/empty."""
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    resp = requests.get(
        f"{UPSTASH_URL}/get/{UPSTASH_KEY}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=15,
    )
    resp.raise_for_status()
    result = resp.json().get("result")
    if not result:
        return None
    return json.loads(result)


def _upstash_set():
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    resp = requests.post(
        f"{UPSTASH_URL}/set/{UPSTASH_KEY}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        data=json.dumps(state),
        timeout=15,
    )
    resp.raise_for_status()


def load_state():
    data = None
    try:
        data = _upstash_get()
        if data:
            print("[state] loaded from Upstash", flush=True)
    except Exception as exc:
        print(f"[state] Upstash load failed: {exc}", flush=True)
    if data is None:
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            print("[state] loaded from seed file", flush=True)
        except Exception:
            data = None
    if data is None:
        return
    try:
        for key in state:
            if key in data:
                state[key] = data[key]
        # migrate older schemas
        if "private_pool" in data and not state["distinctive_pool"]:
            state["distinctive_pool"] = data["private_pool"]
        for uid, rec in list(state["users"].items()):
            if isinstance(rec, dict) and "at" in rec:  # old flat daily record
                state["users"][uid] = {"daily": rec}
        # normalize pool entries to {"name": ..., "found_at": ...}
        for key in ("pool", "distinctive_pool", "rare_pool"):
            state[key] = [
                p if isinstance(p, dict) else {"name": p, "found_at": int(time.time())}
                for p in state[key]
            ]
        # quality purge: re-file every pooled name through classify()
        # so each sits in the tier its distinctiveness earns; names
        # with no distinctiveness are dropped (they stay in "seen"
        # and are never re-hunted). Owner's rule: repetition +
        # similarity everywhere.
        refilled = {"pool": [], "distinctive_pool": [], "rare_pool": []}
        dropped = 0
        for key in ("pool", "distinctive_pool", "rare_pool"):
            for p in state[key]:
                dest = classify(p["name"])
                if dest is None:
                    dropped += 1
                else:
                    refilled[dest].append(p)
        for key in refilled:
            if len(refilled[key]) != len(state[key]):
                print(
                    f"[state] {key}: {len(state[key])} -> {len(refilled[key])} after quality purge",
                    flush=True,
                )
            state[key] = refilled[key]
        if dropped:
            print(f"[state] purged {dropped} weak pooled names", flush=True)
    except Exception:
        pass


def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass
    try:
        _upstash_set()
    except Exception as exc:
        print(f"[state] Upstash save failed: {exc}", flush=True)


def seen_add(name: str):
    state["seen"].append(name)
    if len(state["seen"]) > 5000:
        del state["seen"][:1000]


def _in_any_pool(name: str) -> bool:
    return any(
        any(p["name"] == name for p in state[key])
        for key in ("pool", "distinctive_pool", "rare_pool")
    )


# ---------------------------------------------------------------------------
# Hunter
# ---------------------------------------------------------------------------

hunter_running = True


def _file_found(name: str):
    key = classify(name)
    if key is None:
        print(f"[hunter] dropped @{name} (no distinctiveness)", flush=True)
        return
    with _state_lock:
        state[key].append({"name": name, "found_at": int(time.time())})
        state["stats"]["found"] += 1
        save_state()
        size = len(state[key])
    print(f"[hunter] {key} + @{name} ({size})", flush=True)


def hunter_loop():
    while True:
        try:
            if not hunter_running:
                time.sleep(5)
                continue
            if len(state["distinctive_pool"]) < DISTINCTIVE_TARGET:
                name = generate_certain()
            elif len(state["rare_pool"]) < RARE_TARGET:
                name = generate_rare()
            elif len(state["pool"]) < POOL_TARGET:
                name = generate_certain()
            else:
                time.sleep(5)
                continue
            with _state_lock:
                if name in state["seen"] or name in state["handed"] or _in_any_pool(name):
                    continue
                seen_add(name)
            verdict = verify_claimable(name)
            if verdict is True:
                _file_found(name)
            elif verdict is None:
                time.sleep(10)  # Fragment unreachable: back off
        except Exception as exc:
            print(f"[hunter] error: {exc}", flush=True)
            time.sleep(20)


def take_from(pool_key: str):
    """Pop a username from a pool, strictly re-verified at handout.
    Unverifiable entries stay in the pool; dead entries are dropped.
    Entries failing the tier's distinctiveness bar are dropped too."""
    bars = {
        "distinctive_pool": is_certain,
        "rare_pool": lambda n: is_rare_worthy(n) and is_certain(n),
        "pool": is_certain,
    }
    bar = bars.get(pool_key)
    tried = 0
    while True:
        with _state_lock:
            pool = state[pool_key]
            if not pool or tried >= len(pool):
                return None
            # Underscore names first: Telegram holds previously-owned
            # usernames in a cooldown that Fragment/t.me cannot see, and
            # underscore names were rarely owned before (the SY_T4
            # tool's names always set fine for exactly this reason).
            idx = next(
                (i for i, e in enumerate(pool) if "_" in e["name"]), 0
            )
            entry = pool.pop(idx)
            save_state()
        if bar is not None and not bar(entry["name"]):
            print(f"[handout] dropped weak @{entry['name']} from {pool_key}", flush=True)
            continue
        verdict = verify_claimable(entry["name"], internal=True)
        if verdict is True:
            with _state_lock:
                state["handed"].append(entry["name"])
                state["stats"]["handed"] += 1
                save_state()
            return entry["name"]
        if verdict is None:
            with _state_lock:
                state[pool_key].append(entry)  # keep for later
                save_state()
            tried += 1
            continue
        # definitively dead: drop it


def hunt_now(generator, deadline_seconds=45):
    """On-demand strict hunt. Finds for other tiers are filed away."""
    deadline = time.time() + deadline_seconds
    while time.time() < deadline:
        name = generator()
        if not is_certain(name):
            continue  # certain-only bot: never spend checks on the rest
        with _state_lock:
            if name in state["seen"] or name in state["handed"] or _in_any_pool(name):
                continue
            seen_add(name)
        verdict = verify_claimable(name)
        if verdict is True:
            key = classify(name)
            if key is None:
                continue  # verified free but not distinctive enough for any tier
            return name, key
        if verdict is None:
            time.sleep(3)
    return None, None


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

bot = telebot.TeleBot(BOT_TOKEN)

WELCOME = (
    "أهلاً بيك في صياد اليوزرات 🎯\n\n"
    "البوت ده بيصطاد يوزرات تليجرام فاضية وبيتأكد إنها فاضية فعلاً "
    "قبل ما يديهالك — مش بيبعت أي يوزر غير متاح.\n\n"
    "💎 يوزر مميز (حروف متشابهة/متكررة ورقم شبه حرفها)\n"
    "🔥 يوزر نادر (5 حروف: زوجين متشابهين وحرف واحد مختلف — زي ii440)\n\n"
    "خد أي يوزر في أي وقت — لحد 10 يوزرات في اليوم.\n"
    "كل اليوزرات مميزة ومختارة عشان تتركّب فعلاً.\n"
    "واليوزر اللي بيطلع من البوت مش بيطلع تاني أبداً.\n"
    "اختار من تحت 👇"
)

HOW_TO = (
    "إزاي تركّب اليوزر على حسابك:\n\n"
    "1️⃣ افتح إعدادات تليجرام\n"
    "2️⃣ دوس على اسمك / «تعديل الملف الشخصي»\n"
    "3️⃣ في خانة «اسم المستخدم» اكتب اليوزر من غير @\n"
    "4️⃣ دوس حفظ ✅\n\n"
    "ركّبه بسرعة قبل ما حد ياخده!"
)


def main_keyboard():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(InlineKeyboardButton("💎 هات يوزر مميز", callback_data="find"))
    kb.add(InlineKeyboardButton("🔥 هات يوزر نادر", callback_data="rare"))
    kb.add(InlineKeyboardButton("🔍 افحص يوزر", callback_data="check"))
    kb.add(InlineKeyboardButton("ℹ️ إزاي أركّبه؟", callback_data="how"))
    return kb


def result_keyboard(tier_key=None):
    kb = InlineKeyboardMarkup(row_width=2)
    if tier_key:
        # Telegram sometimes blocks a verified-free username at set time
        # (released-username cooldown, invisible to Fragment/t.me checks).
        # This button swaps it for a fresh one without burning the slot.
        kb.add(
            InlineKeyboardButton(
                "🔁 ماتقبلش؟ هات غيره", callback_data=f"replace:{tier_key}"
            )
        )
    kb.add(InlineKeyboardButton("ℹ️ إزاي أركّبه؟", callback_data="how"))
    kb.add(InlineKeyboardButton("🔍 افحص يوزر", callback_data="check"))
    return kb


TIERS = {
    # Owner's rule (2026-12-03): the bot sends distinctive usernames
    # only, drawn from the "certain" generation (see is_certain).
    # The daily slot is now the distinctive slot; the old weekly
    # distinctive tier is retired (key kept for state compatibility).
    "daily": {
        "pool": "pool",
        "generator": generate_certain,
        "limit": DAILY_LIMIT,
        "label": "مميز",
        "emoji": "💎",
        "period": "اليوم",
        "next": "بكرة",
    },
    "weekly": {
        "pool": "distinctive_pool",
        "generator": generate_certain,
        "limit": WEEKLY_LIMIT,
        "label": "مميز",
        "emoji": "💎",
        "period": "الأسبوع",
        "next": "الأسبوع الجاي",
    },
    "monthly": {
        "pool": "rare_pool",
        "generator": generate_rare,
        # Owner's rule (2026-12-03): rare every 7 days, not 30 — nobody
        # should wait a month because one name was blocked. The key
        # stays "monthly" so existing user records keep working.
        "limit": WEEKLY_LIMIT,
        "label": "نادر",
        "emoji": "🔥",
        "period": "الأسبوع",
        "next": "الأسبوع الجاي",
    },
}


def _remaining_text(seconds_left: float) -> str:
    days = int(seconds_left // 86400)
    hours = int((seconds_left % 86400) // 3600)
    if days > 0:
        return f"{days} يوم و{hours} ساعة"
    return f"{hours + 1} ساعة"


def _day_key():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 7200))


def _daily_count(user_id):
    with _state_lock:
        rec = state["users"].get(str(user_id), {}).get("day_count") or {}
    return rec.get("n", 0) if rec.get("day") == _day_key() else 0


def _daily_bump(user_id):
    with _state_lock:
        u = state["users"].setdefault(str(user_id), {})
        rec = u.get("day_count") or {}
        n = rec.get("n", 0) if rec.get("day") == _day_key() else 0
        u["day_count"] = {"day": _day_key(), "n": n + 1}
        save_state()
        return n + 1


DAILY_HANDOUT_CAP = 10


def do_tier(chat_id, user_id, tier_key):
    tier = TIERS[tier_key]
    now = time.time()
    is_admin = user_id == ADMIN_CHAT_ID
    # Owner's rule (2026-12-10): any username, any time — no
    # per-tier waiting periods. The only limit is 10 handouts
    # per user per day (admin exempt).
    if not is_admin and _daily_count(user_id) >= DAILY_HANDOUT_CAP:
        bot.send_message(
            chat_id,
            f"وصلت لحدك اليومي ({DAILY_HANDOUT_CAP} يوزرات) ✅\n"
            "تقدر تاخد يوزرات جديدة بكرة.",
            reply_markup=result_keyboard(tier_key),
        )
        return
    progress = bot.send_message(chat_id, f"بصطادلك يوزر {tier['label']} فاضي... {tier['emoji']}")
    name = take_from(tier["pool"])
    rounds = 0
    while not name and rounds < 3:
        rounds += 1
        found, key = hunt_now(tier["generator"])
        if found and key == tier["pool"]:
            with _state_lock:
                state["handed"].append(found)
                state["stats"]["handed"] += 1
                save_state()
            name = found
        elif found:
            _file_found(found)  # belongs to another tier: keep it there
            name = take_from(tier["pool"])
        else:
            break
    if name:
        with _state_lock:
            state["users"].setdefault(str(user_id), {})[tier_key] = {
                "at": now,
                "name": name,
            }
            save_state()
        _used = _daily_bump(user_id) if not is_admin else 0
        text = (
            f"{tier['emoji']} يوزرك الـ{tier['label']}:\n\n@{name}\n\n"
            f"t.me/{name}\n\n"
            "اتأكدت إنه فاضي فعلاً قبل ما أبعتهولك. ركّبه بسرعة قبل ما حد ياخده!\n"
            + (f"ده اليوزر رقم {_used} من {DAILY_HANDOUT_CAP} النهارده — "
               "تقدر تاخد غيره في أي وقت." if not is_admin else "")
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard(tier_key))
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard(tier_key))
    else:
        # No verified username right now: the slot is NOT consumed.
        text = (
            "الصياد ملقاش يوزر فاضي متأكد منه دلوقتي. "
            "جرب كمان شوية — حصتك لسه محفوظة ومش هتضيع."
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard())
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard())


def do_check(chat_id, raw_name):
    name = raw_name.strip().lstrip("@").lower()
    if not valid_telegram_format(name):
        bot.send_message(
            chat_id,
            "اليوزر ده مش بصيغة صحيحة.\n"
            "الصيغة الصح: من 5 لـ 32 حرف، يبدأ بحرف، وحروف وأرقام وشرطة سفلية (_) بس، "
            "ومينفعش ينتهي بشرطة سفلية أو يكون فيه شرطتين ورا بعض.",
        )
        return
    progress = bot.send_message(chat_id, f"بفحص @{name} ... 🔍")
    with _state_lock:
        already_handed = name in state["handed"]
    if already_handed:
        text = (
            f"@{name} طلع من البوت قبل كدا، "
            "واليوزر اللي بيطلع من عندنا مش بيطلع تاني أبداً."
        )
        _finish_check(chat_id, progress, text)
        return
    try:
        status, price = fragment.check(name)
    except Exception:
        status, price = None, None
    if status == "FREE" and len(name) < 5:
        text = (
            f"@{name} يوزر رباعي (4 حروف). اليوزرات الرباعية مش بتتاخد ببلاش: "
            "تليجرام بيطلب 5 حروف على الأقل، والرباعي بيتباع بس في مزادات Fragment بعملة TON."
        )
    elif status == "FREE" and telegram_free(name):
        tier = classify(name)
        if tier in ("distinctive_pool", "rare_pool"):
            with _state_lock:
                if not _in_any_pool(name):
                    state[tier].append(
                        {"name": name, "found_at": int(time.time())}
                    )
                save_state()
            if tier == "rare_pool":
                text = (
                    f"@{name} من فئة النادرة (متشابه في كل حروفه إلا حرف واحد). "
                    "النادرة بتتوزع من زرار 🔥، فمش هقدر أأكدلك حالته من الفحص."
                )
            else:
                text = (
                    f"@{name} من فئة المميزة (حروف متشابهة ورقم شبه حرفها). "
                    "المميزة بتتوزع من زرار 💎، فمش هقدر أأكدلك حالته من الفحص."
                )
        else:
            with _state_lock:
                state["handed"].append(name)  # announced as free: never repeat
                save_state()
            text = f"✅ @{name} فاضي!\n\nتقدر تركّبه على حسابك دلوقتي من الإعدادات."
    elif status == "TAKEN" or (status == "FREE" and not telegram_free(name)):
        text = f"❌ @{name} متاخد خلاص."
    elif status == "AUCTION":
        text = f"🔨 @{name} في مزاد على Fragment.\nأقل مزايدة: {price} TON\nfragment.com/username/{name}"
    elif status == "FOR_SALE":
        text = f"🏷️ @{name} معروض للبيع على Fragment بـ {price} TON.\nfragment.com/username/{name}"
    elif status == "SOLD":
        text = f"💰 @{name} اتباع قبل كدا على Fragment بـ {price} TON."
    else:
        text = "معرفتش أوصل لنتيجة مؤكدة دلوقتي. جرب كمان دقيقة."
    _finish_check(chat_id, progress, text)


def _finish_check(chat_id, progress, text):
    try:
        bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard())
    except Exception:
        bot.send_message(chat_id, text, reply_markup=result_keyboard())


# ---------------------------------------------------------------------------
# Force-join gate: users must subscribe to the channel before using the bot.
# Membership is checked live via getChatMember (the bot must be an admin in
# the channel). A chat_member update unlocks the user the moment they join,
# and every action re-checks (120s cache), so leaving the channel re-gates.
# If membership cannot be checked yet (bot not channel admin), the gate
# fails open so the bot never bricks; /selftest reports the state.
# ---------------------------------------------------------------------------
def _channel_member(user_id):
    global _gate_broken
    now = time.time()
    cached = _gate_cache.get(user_id)
    if cached and now - cached[1] < _GATE_CACHE_TTL:
        return cached[0]
    try:
        member = bot.get_chat_member(f"@{CHANNEL_USERNAME}", user_id)
        status = member.status
        allowed = status in ("member", "administrator", "creator") or (
            status == "restricted" and bool(getattr(member, "is_member", False))
        )
        _gate_broken = False
    except Exception:
        _gate_broken = True
        return True  # fail open until the bot is a channel admin
    _gate_cache[user_id] = (allowed, now)
    return allowed


def _gate_allowed(user_id):
    if user_id is None:
        return True
    if user_id == ADMIN_CHAT_ID:
        return True
    return _channel_member(user_id)


def _gate_keyboard():
    kb = InlineKeyboardMarkup()
    kb.add(
        InlineKeyboardButton(
            "📢 اشترك في القناة", url=f"https://t.me/{CHANNEL_USERNAME}"
        )
    )
    kb.add(
        InlineKeyboardButton(
            "✅ اشتركت، فعّل البوت", callback_data="gate_verify"
        )
    )
    return kb


def _send_gate(chat_id, user_id=None):
    if user_id is not None:
        # Remember this bot gated the user, so only THIS bot sends the
        # instant-unlock welcome when they join the channel.
        _gate_pending[user_id] = time.time()
    bot.send_message(
        chat_id,
        "اعذراً عزيزي ⚠️\n"
        "عليك الاشتراك بقناة البوت لتتمكن من استخدامه 🔰\n\n"
        f"- https://t.me/{CHANNEL_USERNAME}\n\n"
        "‼️ اشترك ثم ارسل /start",
        reply_markup=_gate_keyboard(),
    )


def _gate_blocks(message):
    """True when the sender must subscribe first (gate message already sent)."""
    user = getattr(message, "from_user", None)
    if _gate_allowed(user.id if user else None):
        return False
    _send_gate(message.chat.id, user.id if user else None)
    return True


def _gate_blocks_call(call):
    """Callback variant of _gate_blocks."""
    if _gate_allowed(call.from_user.id):
        return False
    bot.answer_callback_query(call.id)
    _send_gate(call.message.chat.id, call.from_user.id)
    return True


@bot.callback_query_handler(func=lambda c: c.data == "gate_verify")
def _on_gate_verify(call):
    _gate_cache.pop(call.from_user.id, None)
    if _gate_allowed(call.from_user.id):
        _gate_pending.pop(call.from_user.id, None)
        bot.answer_callback_query(call.id, "تم التفعيل ✅")
        bot.send_message(call.message.chat.id, WELCOME, reply_markup=main_keyboard())
    else:
        bot.answer_callback_query(
            call.id, "لسه مش مشترك في القناة. اشترك الأول ودوس تاني.", show_alert=True
        )


@bot.chat_member_handler()
def _on_chat_member(update):
    # Instant unlock: fires the moment a user joins/leaves the channel
    # (requires the bot to be a channel admin + chat_member updates).
    try:
        chat = update.chat
        if (chat.username or "").lower() != CHANNEL_USERNAME.lower():
            return
        user_id = update.new_chat_member.user.id
        status = update.new_chat_member.status
        _gate_cache.pop(user_id, None)
        if status in ("member", "administrator", "creator"):
            # Welcome only users THIS bot gated (both bots watch the same
            # channel; without this, joining would trigger both welcomes).
            pending_at = _gate_pending.pop(user_id, None)
            if pending_at is not None and time.time() - pending_at < _GATE_PENDING_TTL:
                bot.send_message(
                    user_id,
                    "أهلاً بيك! اشتراكك في القناة اتفعّل ✅\n\n" + WELCOME,
                    reply_markup=main_keyboard(),
                )
    except Exception:
        pass


@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    if _gate_blocks(message):
        return
    bot.send_message(message.chat.id, WELCOME, reply_markup=main_keyboard())


@bot.callback_query_handler(func=lambda c: c.data == "find")
def cb_find(call):
    if _gate_blocks_call(call):
        return
    bot.answer_callback_query(call.id)
    do_tier(call.message.chat.id, call.from_user.id, "daily")


@bot.callback_query_handler(func=lambda c: c.data == "distinctive")
def cb_distinctive(call):
    if _gate_blocks_call(call):
        return
    bot.answer_callback_query(call.id)
    do_tier(call.message.chat.id, call.from_user.id, "weekly")


@bot.callback_query_handler(func=lambda c: c.data == "rare")
def cb_rare(call):
    if _gate_blocks_call(call):
        return
    bot.answer_callback_query(call.id)
    do_tier(call.message.chat.id, call.from_user.id, "monthly")


MAX_REPLACES = 3
REPLACE_GAP = 300  # seconds between replacements


@bot.callback_query_handler(func=lambda c: c.data.startswith("replace:"))
def cb_replace(call):
    # The handed username was blocked by Telegram at set time (released-
    # username cooldown). Swap it for a fresh verified one; the slot moves
    # to the replacement and the bad name is never offered again.
    # Anti-abuse (the bot cannot see the user's screen): at most
    # MAX_REPLACES swaps per slot, REPLACE_GAP seconds apart, and a swap
    # is refused when the old name has since been claimed (someone —
    # most likely the user — actually set it).
    if _gate_blocks_call(call):
        return
    tier_key = call.data.split(":", 1)[1]
    if tier_key not in TIERS:
        bot.answer_callback_query(call.id)
        return
    tier = TIERS[tier_key]
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    is_admin = user_id == ADMIN_CHAT_ID
    with _state_lock:
        record = state["users"].get(str(user_id), {}).get(tier_key)
    if not record:
        bot.answer_callback_query(call.id, "مفيش يوزر مستلم أبدّله.", show_alert=True)
        return
    old_name = record["name"]
    if not is_admin:
        if record.get("replaces", 0) >= MAX_REPLACES:
            bot.answer_callback_query(
                call.id,
                f"استخدمت التبديل {MAX_REPLACES} مرات لليوزر ده. "
                f"يوزرك الحالي @{old_name} — أو خد يوزر جديد من القايمة.",
                show_alert=True,
            )
            return
        last = record.get("last_replace_at", 0)
        if time.time() - last < REPLACE_GAP:
            bot.answer_callback_query(
                call.id,
                "استنى شوية بين كل تبديل والتاني (5 دقايق).",
                show_alert=True,
            )
            return
        if verify_claimable(old_name) is False:
            bot.answer_callback_query(
                call.id,
                f"@{old_name} اتركّب فعلاً وبقى مأخوذ، فمش هبدّله.",
                show_alert=True,
            )
            return
    bot.answer_callback_query(call.id)
    with _state_lock:
        seen_add(old_name)  # never hunt/file this name again
        for key in ("pool", "distinctive_pool", "rare_pool"):
            state[key] = [p for p in state[key] if p["name"] != old_name]
        save_state()
    progress = bot.send_message(chat_id, f"ببدّل @{old_name} بواحد جديد... {tier['emoji']}")
    name = take_from(tier["pool"])
    rounds = 0
    while not name and rounds < 3:
        rounds += 1
        found, key = hunt_now(tier["generator"])
        if found and key == tier["pool"]:
            with _state_lock:
                state["handed"].append(found)
                state["stats"]["handed"] += 1
                save_state()
            name = found
        elif found:
            _file_found(found)
            name = take_from(tier["pool"])
        else:
            break
    if name:
        with _state_lock:
            state["users"].setdefault(str(user_id), {})[tier_key] = {
                "at": time.time(),
                "name": name,
                "replaces": record.get("replaces", 0) + 1,
                "last_replace_at": time.time(),
            }
            save_state()
        text = (
            f"{tier['emoji']} يوزرك الـ{tier['label']} الجديد:\n\n@{name}\n\n"
            f"t.me/{name}\n\n"
            "اتأكدت إنه فاضي فعلاً قبل ما أبعتهولك. ركّبه بسرعة قبل ما حد ياخده!\n"
            f"ده يوزرك لـ{tier['period']}، والجديد {tier['next']}."
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard(tier_key))
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard(tier_key))
    else:
        text = (
            "الصياد ملقاش بديل فاضي متأكد منه دلوقتي. "
            "حصتك لسه محفوظة — دوس «ماتقبلش؟ هات غيره» كمان شوية."
        )
        try:
            bot.edit_message_text(text, chat_id, progress.message_id, reply_markup=result_keyboard(tier_key))
        except Exception:
            bot.send_message(chat_id, text, reply_markup=result_keyboard(tier_key))


@bot.callback_query_handler(func=lambda c: c.data == "how")
def cb_how(call):
    if _gate_blocks_call(call):
        return
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, HOW_TO)


@bot.callback_query_handler(func=lambda c: c.data == "check")
def cb_check(call):
    if _gate_blocks_call(call):
        return
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "ابعتلي اليوزر اللي عايز تفحصه 👇")
    bot.register_next_step_handler(msg, _check_step)


def _check_step(message):
    if _gate_blocks(message):
        return
    if message.text:
        do_check(message.chat.id, message.text)


@bot.message_handler(func=lambda m: m.text and m.text.strip().startswith("@"))
def check_direct(message):
    if _gate_blocks(message):
        return
    do_check(message.chat.id, message.text)


def _is_admin(message):
    return message.from_user and message.from_user.id == ADMIN_CHAT_ID


@bot.message_handler(commands=["special"])
def send_special(message):
    if not _is_admin(message):
        return
    do_tier(message.chat.id, message.from_user.id, "weekly")


@bot.message_handler(commands=["stats"])
def send_stats(message):
    if not _is_admin(message):
        return
    up = int(time.time() - STARTED_AT)
    bot.reply_to(
        message,
        f"📊 الإحصائيات\n"
        f"المخزون العادي: {len(state['pool'])}/{POOL_TARGET}\n"
        f"المخزون المميز: {len(state['distinctive_pool'])}/{DISTINCTIVE_TARGET}\n"
        f"المخزون النادر: {len(state['rare_pool'])}/{RARE_TARGET}\n"
        f"Fragment: {'شغال' if fragment.last_ok else 'مش واصل'} (فحوصات: {fragment.checks})\n"
        f"يوزرات اتلاقت: {state['stats']['found']}\n"
        f"يوزرات اتسلمت: {state['stats']['handed']}\n"
        f"الصياد: {'شغال' if hunter_running else 'واقف'}\n"
        f"بوابة القناة @{CHANNEL_USERNAME}: {'شغالة' if not _gate_broken else 'البوت مش أدمن في القناة'}\n"
        f"شغال من: {up // 3600} ساعة و{(up % 3600) // 60} دقيقة",
    )


@bot.message_handler(commands=["pool"])
def send_pool(message):
    if not _is_admin(message):
        return
    def fmt(key):
        names = [p["name"] for p in state[key]]
        return "\n".join("@" + n for n in names) if names else "فاضي"

    bot.reply_to(
        message,
        "المخزون العادي:\n" + fmt("pool")
        + "\n\nالمخزون المميز:\n" + fmt("distinctive_pool")
        + "\n\nالمخزون النادر:\n" + fmt("rare_pool"),
    )


@bot.message_handler(commands=["hunt_on"])
def hunt_on(message):
    if not _is_admin(message):
        return
    global hunter_running
    hunter_running = True
    bot.reply_to(message, "الصياد اشتغل 🎯")


@bot.message_handler(commands=["hunt_off"])
def hunt_off(message):
    if not _is_admin(message):
        return
    global hunter_running
    hunter_running = False
    bot.reply_to(message, "الصياد وقف ⏸️")


# ---------------------------------------------------------------------------
# Health / self-test HTTP endpoints
# ---------------------------------------------------------------------------

app = Flask(__name__)


@app.get("/health")
def health():
    return {"status": "ok"}, 200


@app.get("/selftest")
def selftest():
    try:
        status, _ = fragment.check("qw8_9")
        fragment_ok = status is not None
    except Exception as exc:
        return {"ok": False, "fragment_ok": False, "error": type(exc).__name__}, 200
    try:
        member = bot.get_chat_member(f"@{CHANNEL_USERNAME}", ADMIN_CHAT_ID)
        channel_ok = member.status in ("member", "administrator", "creator")
        channel_status = member.status
    except Exception:
        channel_ok = False
        channel_status = None
    return {
        "ok": fragment_ok,
        "fragment_ok": fragment_ok,
        "fragment_status_qw8_9": status,
        "mtproto_ok": _mt_client is not None,
        "mtproto_ii400": mtproto_available("ii400"),
        "mtproto_error": _mt_last_error,
        "pool": len(state["pool"]),
        "distinctive_pool": len(state["distinctive_pool"]),
        "rare_pool": len(state["rare_pool"]),
        "checks": fragment.checks,
        "curl_cffi": HAVE_CFFI,
        "channel": CHANNEL_USERNAME,
        "channel_ok": channel_ok,
        "channel_status": channel_status,
        "gate_broken": _gate_broken,
    }, 200


@app.get("/wa-probe")
def wa_probe():
    # Temporary egress probe for the download bot's WitAnime
    # feature (2026-12-06): does this host's egress pass the
    # witanime.site sources endpoint? Read-only, no tokens out.
    import re as _re
    out = {}
    try:
        from curl_cffi import requests as _crq
        s = _crq.Session(impersonate="chrome")
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
        w = "https://witanime.site/watch/black-clover-2nd-season/1"
        r = s.get(w, headers={"User-Agent": ua,
                              "Referer": "https://witanime.site/"},
                  timeout=25)
        out["watch"] = r.status_code
        m = _re.search(r'name="csrf-token" content="([^"]+)"',
                       r.text or "")
        r2 = s.post(f"{w}/sources", headers={
            "Accept": "application/json",
            "X-CSRF-TOKEN": m.group(1) if m else "",
            "Referer": w}, timeout=25)
        out["sources"] = r2.status_code
        out["sources_head"] = (r2.text or "")[:120]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:160]
    return out, 200


def _run_flask():
    app.run(host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    load_state()
    _mt_start()
    threading.Thread(target=hunter_loop, daemon=True).start()
    threading.Thread(target=_run_flask, daemon=True).start()
    print("[bot] polling started", flush=True)
    bot.infinity_polling(
        skip_pending=True, allowed_updates=telebot.util.update_types
    )
