# -*- coding: utf-8 -*-
import asyncio
import json
import os
import random
import re
from dataclasses import dataclass
from typing import Optional

from curl_cffi import requests
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ============================================================
# CONFIGURATION
# ============================================================
BOT_TOKEN = ""

PROXY_HOST = "gw.dataimpulse.com"
PROXY_PORT = "823"
PROXY_USER = "07936e4f13382899aa0d"
PROXY_PASS = "62eb3699aba7f4bf"

COMMENT = ""
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SESSIONS_FILE = "sessions.json"

# ============================================================
# GLOBAL REDDIT REPORT CATEGORIES
# ============================================================
GLOBAL_CATEGORIES = {
    "harassment": ("harassment", "Harassment"),
    "threatening_violence": ("threatening_violence", "Threatening violence"),
    "hate": ("hate", "Hate"),
    "minor_abuse": ("minor_abuse_or_sexualization", "Minor abuse or sexualization"),
    "personal_information": ("sharing_personal_information", "Sharing personal information"),
    "non_consensual_media": ("non_consensual_intimate_media", "Non-consensual intimate media"),
    "prohibited_transaction": ("prohibited_transaction", "Prohibited transaction"),
    "impersonation": ("impersonation", "Impersonation"),
    "manipulated_content": ("manipulated_content", "Manipulated Content"),
    "copyright": ("copyright_violation", "Copyright violation"),
    "trademark": ("trademark_violation", "Trademark violation"),
    "self_harm": ("self_harm_or_suicide", "Self-harm or suicide"),
    "spam": ("spam", "Spam"),
    "contributor_program": ("contributor_program_violation", "Contributor Program violation"),
    "subreddit_rule": ("__SUBREDDIT_RULE__", "Breaks r/Subreddit rules"),
}

# Conversation states
(
    WAIT_POST_ID,
    WAIT_REPORT_COUNT,
    WAIT_REPORT_CATEGORY,
    WAIT_SUBREDDIT_RULE,
    WAIT_HARASSMENT_TARGET,
    WAIT_REPORT_LOOPS,
    WAIT_SESSION_COOKIE,
) = range(7)


# ============================================================
# STORAGE + ACTIVE JOBS
# ============================================================
@dataclass
class StoredSession:
    label: str
    cookie_str: str
    proxy_url: str
    modhash: Optional[str] = None
    alive: bool = True


SESSIONS: list[StoredSession] = []
ACTIVE_JOBS: dict[int, asyncio.Task] = {}
SUBREDDIT_RULES_CACHE: dict[str, list[dict]] = {}


def load_sessions():
    global SESSIONS
    if not os.path.exists(SESSIONS_FILE):
        SESSIONS = []
        return
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        SESSIONS = [
            StoredSession(
                label=item["label"],
                cookie_str=item["cookie_str"],
                proxy_url=item["proxy_url"],
            )
            for item in data
        ]
        print(f"[INFO] Loaded {len(SESSIONS)} session(s) from {SESSIONS_FILE}")
    except Exception as e:
        print(f"[WARN] Failed to load {SESSIONS_FILE}: {e}")
        SESSIONS = []


def save_sessions():
    data = [
        {
            "label": s.label,
            "cookie_str": s.cookie_str,
            "proxy_url": s.proxy_url,
        }
        for s in SESSIONS
    ]
    try:
        with open(SESSIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[WARN] Failed to save {SESSIONS_FILE}: {e}")


# ============================================================
# HELPERS
# ============================================================
def parse_cookie_string(cookie_str: str) -> dict:
    out = {}
    for part in cookie_str.split("; "):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def build_proxy_url(session_index: int) -> str:
    user = f"{PROXY_USER}__sessid.sess{session_index}"
    return f"http://{user}:{PROXY_PASS}@{PROXY_HOST}:{PROXY_PORT}"


def next_session_index() -> int:
    used = set()
    for s in SESSIONS:
        m = re.fullmatch(r"sess(\d+)", s.label)
        if m:
            used.add(int(m.group(1)))
    idx = 1
    while idx in used:
        idx += 1
    return idx


def extract_post_id(raw: str) -> str:
    raw = raw.strip()
    m = re.search(r"/comments/([a-zA-Z0-9]+)", raw)
    if m:
        return m.group(1)
    if raw.startswith("t3_"):
        return raw[3:]
    return raw


def extract_subreddit(raw: str) -> str:
    m = re.search(r"/r/([^/]+)/", raw.strip())
    return m.group(1) if m else ""


def resolve_short_link(raw: str) -> tuple[str, str]:
    try:
        r = requests.get(
            raw,
            headers={"User-Agent": USER_AGENT},
            impersonate="chrome120",
            timeout=15,
            allow_redirects=True,
        )
        final_url = str(r.url)
        m = re.search(r'<link rel="canonical" href="([^"]+)"', r.text)
        if m and "/comments/" in m.group(1):
            final_url = m.group(1)
        return final_url, extract_subreddit(final_url)
    except Exception:
        return raw, ""


def fetch_post_subreddit(post_id: str, fallback_sess: Optional[StoredSession] = None) -> str:
    url = f"https://www.reddit.com/api/info/?id=t3_{post_id}"
    proxies = None
    cookies = {}
    if fallback_sess:
        proxies = {"http": fallback_sess.proxy_url, "https": fallback_sess.proxy_url}
        cookies = parse_cookie_string(fallback_sess.cookie_str)
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Connection": "close",
            },
            proxies=proxies,
            cookies=cookies,
            impersonate="chrome120",
            timeout=20,
        )
        if r.status_code == 200:
            data = r.json()
            children = data.get("data", {}).get("children", [])
            if children:
                return children[0].get("data", {}).get("subreddit", "")
    except Exception:
        pass
    return ""


def get_subreddit_rules(subreddit: str, fallback_sess: Optional[StoredSession] = None) -> list[dict]:
    """Multi-fallback fetch of subreddit report rules (supports direct {'rules': [...]})."""
    if not subreddit:
        return []
    if subreddit in SUBREDDIT_RULES_CACHE:
        return SUBREDDIT_RULES_CACHE[subreddit]

    proxies = None
    cookies = {}
    if fallback_sess:
        proxies = {"http": fallback_sess.proxy_url, "https": fallback_sess.proxy_url}
        cookies = parse_cookie_string(fallback_sess.cookie_str)

    # 1. JSON API with raw_json=1
    try:
        r = requests.get(
            f"https://www.reddit.com/r/{subreddit}/about/rules.json?raw_json=1",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Referer": f"https://www.reddit.com/r/{subreddit}/",
                "Connection": "close",
            },
            proxies=proxies,
            cookies=cookies,
            impersonate="chrome120",
            timeout=20,
        )
        print(f"[DEBUG] rules.json r/{subreddit}: HTTP {r.status_code}")
        if r.status_code == 200:
            data = r.json()
            # Handle both direct {"rules": [...]} and wrapped {"data": {"rules": [...]}}
            rules = data.get("rules")
            if rules is None:
                rules = data.get("data", {}).get("rules", [])
            print(f"[DEBUG] rules count: {len(rules)}")
            out = []
            for rule in rules:
                short = rule.get("short_name") or ""
                viol = rule.get("violation_reason") or ""
                name = short or viol
                if name:
                    out.append({
                        "short_name": short,
                        "violation_reason": viol or short,
                        "kind": rule.get("kind", "link"),
                        "description": rule.get("description", ""),
                    })
            if out:
                SUBREDDIT_RULES_CACHE[subreddit] = out
                return out
    except Exception as e:
        print(f"[DEBUG] rules.json failed: {e}")

    # 2. old.reddit.com rules page scrape
    try:
        r2 = requests.get(
            f"https://old.reddit.com/r/{subreddit}/about/rules",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html",
                "Connection": "close",
            },
            proxies=proxies,
            cookies=cookies,
            impersonate="chrome120",
            timeout=20,
        )
        if r2.status_code == 200:
            names = re.findall(r'data-rule-short-name="([^"]+)"', r2.text)
            if not names:
                names = re.findall(r'<h1[^>]*class="[^"]*rule[^"]*"[^>]*>(.*?)</h1>', r2.text, re.S)
                names = [re.sub(r'<[^>]+>', '', n).strip() for n in names]
            out = [{"short_name": n, "violation_reason": n} for n in names if n]
            if out:
                SUBREDDIT_RULES_CACHE[subreddit] = out
                return out
    except Exception as e:
        print(f"[DEBUG] old.reddit rules failed: {e}")

    # 3. Main page HTML fallback
    try:
        r3 = requests.get(
            f"https://www.reddit.com/r/{subreddit}/",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html",
                "Connection": "close",
            },
            proxies=proxies,
            cookies=cookies,
            impersonate="chrome120",
            timeout=20,
        )
        if r3.status_code == 200:
            html = r3.text
            found = []
            for m in re.finditer(r'"short_name"\s*:\s*"([^"]+)"', html):
                found.append(m.group(1))
            for m in re.finditer(r'"violation_reason"\s*:\s*"([^"]+)"', html):
                found.append(m.group(1))
            seen = set()
            out = []
            for n in found:
                if n and n not in seen:
                    seen.add(n)
                    out.append({"short_name": n, "violation_reason": n})
            if out:
                SUBREDDIT_RULES_CACHE[subreddit] = out
                return out
    except Exception as e:
        print(f"[DEBUG] HTML scrape failed: {e}")

    return []


def get_modhash_sync(sess: StoredSession) -> str:
    if sess.modhash:
        return sess.modhash
    cookies = parse_cookie_string(sess.cookie_str)
    session = requests.Session(
        impersonate="chrome120",
        proxies={"http": sess.proxy_url, "https": sess.proxy_url},
    )
    resp = session.get(
        "https://www.reddit.com/api/me.json",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Referer": "https://www.reddit.com/",
            "Connection": "close",
        },
        cookies=cookies,
        impersonate="chrome120",
        timeout=25,
    )
    if resp.status_code in (401, 403):
        sess.alive = False
        raise Exception(f"{sess.label}: unauthorized (HTTP {resp.status_code})")
    if resp.status_code != 200:
        raise Exception(f"{sess.label}: /api/me.json -> HTTP {resp.status_code}")
    data = resp.json()
    modhash = data.get("data", {}).get("modhash")
    if not modhash:
        sess.alive = False
        raise Exception(f"{sess.label}: no modhash (session expired)")
    sess.modhash = modhash
    return modhash


def submit_report_sync(
    sess: StoredSession,
    post_id: str,
    category_key: str,
    subreddit: str = "",
    subreddit_rule_name: str = "",
    harassment_target: str = "",
) -> tuple[bool, str]:
    if not subreddit:
        subreddit = fetch_post_subreddit(post_id, sess)

    api_reason, display_label = GLOBAL_CATEGORIES.get(
        category_key, ("spam", "Spam")
    )

    modhash = get_modhash_sync(sess)
    cookies = parse_cookie_string(sess.cookie_str)
    session = requests.Session(
        impersonate="chrome120",
        proxies={"http": sess.proxy_url, "https": sess.proxy_url},
    )

    referer = (
        f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/"
        if subreddit
        else "https://www.reddit.com/"
    )

    if category_key == "subreddit_rule":
        rule_text = subreddit_rule_name or "Breaks community rules"
        payload_candidates = [
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": rule_text,
                "rule_reason": rule_text,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": "subreddit_rule",
                "rule_reason": rule_text,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": rule_text,
            },
        ]
    elif category_key == "harassment" and harassment_target:
        payload_candidates = [
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": "harassment",
                "target": harassment_target,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": f"harassment:{harassment_target}",
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": "harassment",
            },
        ]
    else:
        payload_candidates = [
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": api_reason,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": display_label,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": category_key,
            },
            {
                "api_type": "json",
                "thing_id": f"t3_{post_id}",
                "uh": modhash,
                "reason": "spam",
            },
        ]

    last_detail = "unknown"

    for payload in payload_candidates:
        resp = session.post(
            "https://www.reddit.com/api/report",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Modhash": modhash,
                "Origin": "https://www.reddit.com",
                "Referer": referer,
                "Connection": "close",
            },
            data=payload,
            cookies=cookies,
            impersonate="chrome120",
            timeout=25,
        )

        if resp.status_code in (401, 403):
            sess.alive = False
            return False, f"HTTP {resp.status_code} (session dead)"
        if resp.status_code == 429:
            return False, "HTTP 429 (rate limited)"
        if resp.status_code != 200:
            last_detail = f"HTTP {resp.status_code}: {resp.text[:200]}"
            continue

        try:
            body = resp.json()
        except Exception:
            last_detail = f"Non-JSON: {resp.text[:200]}"
            continue

        errors = body.get("json", {}).get("errors", [])
        if not errors:
            used_reason = payload.get("rule_reason") or payload.get("reason")
            return True, f"ok ({used_reason})"

        err_str = str(errors)
        last_detail = f"API errors: {err_str}"

        if "FREE_FORM_REPORTS_NOT_ALLOWED" in err_str:
            continue
        if "INVALID_REASON" in err_str or "BAD_REASON" in err_str:
            continue
        break

    return False, last_detail


# ============================================================
# COMMAND HANDLERS
# ============================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Reddit Report Bot\n\n"
        "Commands:\n"
        "/add_session - add a Reddit cookie session\n"
        "/remove_session <label> - remove a session\n"
        "/sessions - list sessions & proxy assignment\n"
        "/report - start a report job\n"
        "/stop - stop the active report loop\n"
        "/cancel - cancel current prompt\n"
        "/help - show this message"
    )


async def sessions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not SESSIONS:
        await update.message.reply_text("No sessions loaded. Use /add_session first.")
        return
    lines = [f"Loaded Sessions ({len(SESSIONS)}):"]
    for s in SESSIONS:
        status = "alive" if s.alive else "dead"
        lines.append(f"- {s.label} ({status}) proxy {PROXY_HOST}:{PROXY_PORT}")
    await update.message.reply_text("\n".join(lines))


async def remove_session_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /remove_session sess1")
        return
    label = context.args[0].strip()
    before = len(SESSIONS)
    SESSIONS[:] = [s for s in SESSIONS if s.label != label]
    if len(SESSIONS) == before:
        await update.message.reply_text(f"No session named {label}.")
        return
    save_sessions()
    await update.message.reply_text(
        f"Removed {label}. Total sessions: {len(SESSIONS)}"
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    task = ACTIVE_JOBS.get(chat_id)
    if not task or task.done():
        await update.message.reply_text("No active report job to stop.")
        return
    task.cancel()
    await update.message.reply_text("Stopping report loop...")
    try:
        await task
    except asyncio.CancelledError:
        pass
    ACTIVE_JOBS.pop(chat_id, None)
    await update.message.reply_text("Stopped.")


async def add_session_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send the full Reddit cookie string for this session.\n"
        "It MUST contain both reddit_session=... and loid=...\n"
        "Send /cancel to abort."
    )
    return WAIT_SESSION_COOKIE


async def add_session_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cookie_str = update.message.text.strip()
    if "reddit_session=" not in cookie_str or "loid=" not in cookie_str:
        await update.message.reply_text(
            "Cookie must include both reddit_session= and loid=. Try again or /cancel."
        )
        return WAIT_SESSION_COOKIE
    idx = next_session_index()
    sess = StoredSession(
        label=f"sess{idx}",
        cookie_str=cookie_str,
        proxy_url=build_proxy_url(idx),
    )
    SESSIONS.append(sess)
    save_sessions()
    await update.message.reply_text(
        f"Added {sess.label} with sticky proxy id sess{idx}.\n"
        f"Saved to {SESSIONS_FILE}. Total sessions: {len(SESSIONS)}"
    )
    return ConversationHandler.END


async def report_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id in ACTIVE_JOBS and not ACTIVE_JOBS[chat_id].done():
        await update.message.reply_text(
            "A report loop is already running. Send /stop first."
        )
        return ConversationHandler.END

    if not SESSIONS:
        await update.message.reply_text(
            "No sessions loaded. Add one with /add_session first."
        )
        return ConversationHandler.END

    context.user_data.clear()

    await update.message.reply_text(
        "Send the post to report.\n"
        "You can send a full Reddit URL, a /s/ share link, t3_xxxxx, or just the post ID.\n"
        "Send /cancel to abort."
    )
    return WAIT_POST_ID


async def report_receive_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    subreddit = extract_subreddit(raw)

    if "reddit.com/" in raw and "/s/" in raw:
        await update.message.reply_text("Resolving short link...")
        raw, subreddit = await asyncio.to_thread(resolve_short_link, raw)

    post_id = extract_post_id(raw)
    if not re.fullmatch(r"[a-zA-Z0-9]{5,12}", post_id):
        await update.message.reply_text(
            "Could not parse a valid post ID. Try again or /cancel."
        )
        return WAIT_POST_ID

    if not subreddit:
        await update.message.reply_text("Fetching subreddit info...")
        first_sess = next((s for s in SESSIONS if s.alive), None)
        subreddit = await asyncio.to_thread(fetch_post_subreddit, post_id, first_sess)

    context.user_data["post_id"] = post_id
    context.user_data["subreddit"] = subreddit

    await update.message.reply_text(
        f"Post ID: {post_id}\n"
        f"Subreddit: r/{subreddit or 'unknown'}\n\n"
        f"How many reports should be sent per round?\n"
        f"(1-{len(SESSIONS)}; send 0 for ALL sessions)"
    )
    return WAIT_REPORT_COUNT


async def report_receive_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        count = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Send a number (e.g. 1, 2, 0 for all).")
        return WAIT_REPORT_COUNT

    if count == 0:
        count = len(SESSIONS)
    if count < 1 or count > len(SESSIONS):
        await update.message.reply_text(
            f"Must be between 1 and {len(SESSIONS)} (or 0 for all)."
        )
        return WAIT_REPORT_COUNT

    context.user_data["report_count"] = count

    lines = ["Select a report category:"]
    for key, (_, label) in GLOBAL_CATEGORIES.items():
        lines.append(f"- {key} ({label})")
    lines.append("\nSend the category key (e.g. spam or subreddit_rule).")
    await update.message.reply_text("\n".join(lines))
    return WAIT_REPORT_CATEGORY


async def report_receive_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    category_key = update.message.text.strip().lower()
    if category_key not in GLOBAL_CATEGORIES:
        await update.message.reply_text(
            f"Unknown category. Choose from: {', '.join(GLOBAL_CATEGORIES.keys())}"
        )
        return WAIT_REPORT_CATEGORY

    context.user_data["category_key"] = category_key
    context.user_data["subreddit_rule_name"] = ""
    context.user_data["subreddit_rules"] = []

    if category_key == "subreddit_rule":
        subreddit = context.user_data.get("subreddit", "")
        await update.message.reply_text("Fetching subreddit rules...")
        first_sess = next((s for s in SESSIONS if s.alive), None)
        rules = await asyncio.to_thread(get_subreddit_rules, subreddit, first_sess)
        context.user_data["subreddit_rules"] = rules

        if not rules:
            await update.message.reply_text(
                "No rules found for this subreddit. Send a custom rule text or /cancel."
            )
            return WAIT_SUBREDDIT_RULE

        lines = [f"Rules for r/{subreddit}:"]
        for i, r in enumerate(rules, 1):
            name = r["violation_reason"] or r["short_name"]
            lines.append(f"{i}. {name}")
        lines.append("\nSend the rule number (e.g. 1) or exact rule text:")
        await update.message.reply_text("\n".join(lines))
        return WAIT_SUBREDDIT_RULE

    if category_key == "harassment":
        await update.message.reply_text(
            "Who is the harassment towards?\n"
            "- Send 1 for You\n"
            "- Send 2 for Someone else"
        )
        return WAIT_HARASSMENT_TARGET

    await update.message.reply_text(
        "How many loops/rounds should run?\n"
        "- Send 1 to run once\n"
        "- Send 5 for 5 full rounds\n"
        "- Send 0 for infinite loop until /stop"
    )
    return WAIT_REPORT_LOOPS


async def report_receive_subreddit_rule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    rules = context.user_data.get("subreddit_rules", [])

    chosen_rule = text
    if text.isdigit():
        idx = int(text) - 1
        if 0 <= idx < len(rules):
            r = rules[idx]
            chosen_rule = r["violation_reason"] or r["short_name"]

    context.user_data["subreddit_rule_name"] = chosen_rule
    await update.message.reply_text(
        f"Selected rule: {chosen_rule}\n\n"
        "How many loops/rounds should run?\n"
        "- Send 1 to run once\n"
        "- Send 5 for 5 full rounds\n"
        "- Send 0 for infinite loop until /stop"
    )
    return WAIT_REPORT_LOOPS


async def report_receive_harassment_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    choice = update.message.text.strip().lower()
    if choice in ("1", "you", "self"):
        context.user_data["harassment_target"] = "self"
    elif choice in ("2", "someone else", "other", "someone_else"):
        context.user_data["harassment_target"] = "other"
    else:
        await update.message.reply_text("Send 1 (You) or 2 (Someone else).")
        return WAIT_HARASSMENT_TARGET

    await update.message.reply_text(
        "How many loops/rounds should run?\n"
        "- Send 1 to run once\n"
        "- Send 5 for 5 full rounds\n"
        "- Send 0 for infinite loop until /stop"
    )
    return WAIT_REPORT_LOOPS


async def report_receive_loops(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        loops = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Send a number (0 for infinite, 1, 2, 5...).")
        return WAIT_REPORT_LOOPS

    if loops < 0:
        await update.message.reply_text("Send 0 for infinite, or a positive number.")
        return WAIT_REPORT_LOOPS

    post_id = context.user_data["post_id"]
    subreddit = context.user_data.get("subreddit", "")
    count = context.user_data["report_count"]
    category_key = context.user_data["category_key"]
    subreddit_rule_name = (
        context.user_data.get("subreddit_rule_name", "")
        if category_key == "subreddit_rule"
        else ""
    )
    harassment_target = (
        context.user_data.get("harassment_target", "")
        if category_key == "harassment"
        else ""
    )
    _, category_name = GLOBAL_CATEGORIES[category_key]
    chat_id = update.effective_chat.id

    if chat_id in ACTIVE_JOBS and not ACTIVE_JOBS[chat_id].done():
        await update.message.reply_text("A job is already running. Send /stop first.")
        return ConversationHandler.END

    task = asyncio.create_task(
        run_report_job(
            context,
            chat_id,
            post_id,
            subreddit,
            count,
            category_key,
            category_name,
            subreddit_rule_name,
            harassment_target,
            loops,
        )
    )
    ACTIVE_JOBS[chat_id] = task

    loop_text = "infinite (until /stop)" if loops == 0 else str(loops)
    await update.message.reply_text(
        f"Report job started:\n"
        f"Post: {post_id}\n"
        f"Subreddit: r/{subreddit or 'unknown'}\n"
        f"Category: {category_name} ({category_key})\n"
        f"Rule: {subreddit_rule_name or 'N/A'}\n"
        f"Target: {harassment_target or 'N/A'}\n"
        f"Sessions per round: {count}\n"
        f"Rounds: {loop_text}"
    )
    return ConversationHandler.END


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# ============================================================
# REPORT JOB + LIVE LOG + LOOP
# ============================================================
async def run_report_job(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    post_id: str,
    subreddit: str,
    count: int,
    category_key: str,
    category_name: str,
    subreddit_rule_name: str,
    harassment_target: str,
    loops: int,
):
    bot = context.bot
    round_label = "INF" if loops == 0 else str(loops)
    header = (
        f"Live Report Log - {post_id} | {category_name}"
        f"{' | ' + subreddit_rule_name if subreddit_rule_name else ''} | rounds {round_label}"
    )
    log_msg = await bot.send_message(chat_id=chat_id, text=header)
    log_lines = [header]

    async def push_log(line: str):
        log_lines.append(line)
        display = "\n".join(log_lines[-30:])
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=log_msg.message_id,
                text=display,
            )
        except Exception:
            pass

    chosen = SESSIONS[:count]
    round_num = 0
    total_ok = 0
    total_fail = 0

    try:
        while loops == 0 or round_num < loops:
            round_num += 1
            round_ok = 0
            round_fail = 0

            if loops == 0:
                await push_log(f"\n--- Round {round_num} (infinite) ---")
            else:
                await push_log(f"\n--- Round {round_num}/{loops} ---")

            for i, sess in enumerate(chosen, 1):
                if not sess.alive:
                    await push_log(f"[{i}/{count}] [SKIP] {sess.label} dead")
                    continue

                await push_log(f"[{i}/{count}] -> {sess.label} via proxy")
                try:
                    ok, detail = await asyncio.to_thread(
                        submit_report_sync,
                        sess,
                        post_id,
                        category_key,
                        subreddit,
                        subreddit_rule_name,
                        harassment_target,
                    )
                except Exception as e:
                    ok, detail = False, f"exception: {e}"

                if ok:
                    round_ok += 1
                    total_ok += 1
                    await push_log(f"[{i}/{count}] [OK] {sess.label} {detail}")
                else:
                    round_fail += 1
                    total_fail += 1
                    await push_log(f"[{i}/{count}] [FAIL] {sess.label}: {detail}")

                await asyncio.sleep(random.uniform(1.0, 2.5))

            await push_log(
                f"Round {round_num} done: {round_ok} ok, {round_fail} failed "
                f"(total: {total_ok} ok, {total_fail} failed)"
            )

            if loops == 0 or round_num < loops:
                await asyncio.sleep(random.uniform(2.0, 4.0))

        await push_log(
            f"\nAll rounds finished. Total: {total_ok} ok, {total_fail} failed"
        )
    except asyncio.CancelledError:
        await push_log(
            f"\nStopped by user after {round_num} round(s). "
            f"Total: {total_ok} ok, {total_fail} failed"
        )
        raise


# ============================================================
# APPLICATION WIRING
# ============================================================
def main():
    load_sessions()
    app = Application.builder().token(BOT_TOKEN).build()

    add_conv = ConversationHandler(
        entry_points=[CommandHandler("add_session", add_session_start)],
        states={
            WAIT_SESSION_COOKIE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_session_receive)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
        allow_reentry=True,
    )

    report_conv = ConversationHandler(
        entry_points=[CommandHandler("report", report_start)],
        states={
            WAIT_POST_ID: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_post)
            ],
            WAIT_REPORT_COUNT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_count)
            ],
            WAIT_REPORT_CATEGORY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_category)
            ],
            WAIT_SUBREDDIT_RULE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_subreddit_rule)
            ],
            WAIT_HARASSMENT_TARGET: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_harassment_target)
            ],
            WAIT_REPORT_LOOPS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, report_receive_loops)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", start_cmd))
    app.add_handler(CommandHandler("sessions", sessions_cmd))
    app.add_handler(CommandHandler("remove_session", remove_session_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(add_conv)
    app.add_handler(report_conv)

    print("[INFO] Bot started. Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()