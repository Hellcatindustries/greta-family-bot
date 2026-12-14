"""
Greta — the Fosterlang Household PA, a Telegram bot.

Message the bot in plain English and she works out where it belongs and files it:

    milk / dish soap ............... Shopping List (Notion)
    call the plumber / pay rego .... To-Do List (Notion)
    buy a boat / trip to Japan ..... Dreams In Motion (Notion)
    friday pizza / redo garden ..... Ideas Hub (Notion)
    hair appt Wed 12 July 11:30am .. Outlook calendar

She also keeps the household organised, checking the Notion board for you:
    • a morning rundown            (default 8am: overdue/due to-dos, shopping, calendar)
    • an afternoon nudge           (default 3pm)
    • a weekly planning message    (Sundays)
    • /plan — prioritised plan on demand
and reminds you about upcoming Outlook events:
    • a morning briefing            (default 8am)
    • a heads-up ~1 hour before     each event
    • an afternoon update           (default 3pm)
    • /agenda  — see what's coming, on demand

Environment variables (set in Railway):
    TELEGRAM_TOKEN     (required)  from @BotFather  (TELEGRAM_BOT_TOKEN also works)
    NOTION_TOKEN       (required)  Notion internal integration secret (ntn_...)
    ANTHROPIC_API_KEY  (optional)  enables smart routing to all sections
    BOT_NAME           (optional)  what the bot calls herself (default: Greta)
    ALLOWED_USER_ID    (optional)  comma-separated Telegram user IDs (also who gets reminders)
    CLASSIFIER_MODEL   (optional)  default: claude-haiku-4-5-20251001
    # Outlook calendar (Microsoft Graph, client-credentials):
    MS_CLIENT_ID, MS_CLIENT_SECRET, MS_TENANT_ID, MS_USER_EMAIL
    MS_CALENDAR_NAME   (optional)  use a named shared calendar (e.g. "Family"); created if missing
    MS_SHARE_WITH      (optional)  comma-separated emails to give edit access to that calendar
    TIMEZONE           (optional)  IANA tz (default: Australia/Sydney)
    MORNING_HOUR       (optional)  default 8    AFTERNOON_HOUR default 15
    STALE_DAYS         (optional)  flag to-dos open longer than this (default 7)
    WEEKLY_REVIEW_DAY  (optional)  0=Mon..6=Sun, day of the weekly planning message (default 6)
    PRE_EVENT_MIN      (optional)  minutes before an event to remind (default 60)
"""

import os
import re
import json
import logging
from datetime import datetime, timedelta, time as dtime

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

import httpx
import dateparser
from dateparser.search import search_dates
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger("greta")

# --- Configuration -----------------------------------------------------------

TELEGRAM_TOKEN = (
    os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or ""
).strip()
if not TELEGRAM_TOKEN:
    raise SystemExit("Set TELEGRAM_TOKEN (or TELEGRAM_BOT_TOKEN) in the environment.")

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "").strip()
if not NOTION_TOKEN:
    raise SystemExit("Set NOTION_TOKEN in the environment.")

NOTION_VERSION = "2022-06-28"

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
CLASSIFIER_MODEL = os.environ.get("CLASSIFIER_MODEL", "claude-haiku-4-5-20251001").strip()
SMART = bool(ANTHROPIC_API_KEY)


def _int_env(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


_allowed_raw = (
    os.environ.get("ALLOWED_USER_IDS") or os.environ.get("ALLOWED_USER_ID", "")
).strip()
ALLOWED_USER_IDS = (
    {int(x) for x in _allowed_raw.replace(" ", "").split(",") if x} if _allowed_raw else None
)

MS_CLIENT_ID = os.environ.get("MS_CLIENT_ID", "").strip()
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET", "").strip()
MS_TENANT_ID = os.environ.get("MS_TENANT_ID", "").strip()
MS_USER_EMAIL = os.environ.get("MS_USER_EMAIL", "").strip()
TIMEZONE = os.environ.get("TIMEZONE", "Australia/Sydney").strip()
BOT_NAME = os.environ.get("BOT_NAME", "Greta").strip() or "Greta"
MS_CALENDAR_NAME = os.environ.get("MS_CALENDAR_NAME", "").strip()
MS_SHARE_WITH = [
    e.strip() for e in os.environ.get("MS_SHARE_WITH", "").split(",") if e.strip()
]
CAL_LABEL = MS_CALENDAR_NAME or "Outlook"
CALENDAR_ENABLED = all([MS_CLIENT_ID, MS_CLIENT_SECRET, MS_TENANT_ID, MS_USER_EMAIL])

MORNING_HOUR = _int_env("MORNING_HOUR", 8)
AFTERNOON_HOUR = _int_env("AFTERNOON_HOUR", 15)
PRE_EVENT_MIN = _int_env("PRE_EVENT_MIN", 60)
STALE_DAYS = _int_env("STALE_DAYS", 7)
WEEKLY_REVIEW_DAY = _int_env("WEEKLY_REVIEW_DAY", 6)  # 0=Mon ... 6=Sun
# Briefings need someone to message; the calendar is optional.
REMINDERS_ENABLED = bool(ALLOWED_USER_IDS)

LIST_TITLES = {
    "shopping": "Shopping List",
    "todo": "To-Do List",
    "dream": "Dreams In Motion",
    "idea": "Ideas Hub",
}
LIST_LABEL = dict(LIST_TITLES)
SECTIONS = set(LIST_TITLES) | {"calendar", "agenda", "list", "done", "plan"}
LIST_ALIASES = {
    "shop": "shopping", "shopping": "shopping", "groceries": "shopping",
    "todo": "todo", "todos": "todo", "to-do": "todo", "tasks": "todo",
    "dream": "dream", "dreams": "dream",
    "idea": "idea", "ideas": "idea",
}
LIST_NAME_RE = re.compile(r"\b(shopping|groceries|to-?dos?|tasks|dreams?|ideas?)\b", re.I)
LIST_QUERY_RE = re.compile(r"^(show|list|what'?s|whats|what is|what do we have|what do we need)\b", re.I)
AGENDA_RE = re.compile(
    r"^(agenda|schedule|what'?s on|whats on|what'?s happening|what have i got|what do i have)\b", re.I
)
PLAN_RE = re.compile(
    r"^(plan|organi[sz]e|review)( (us|the week|my week|our week|the board|everything|please))?\W*$"
    r"|^help me (get )?organi[sz]ed?\b|^what should (we|i) (do|focus)\b|^what needs (doing|attention)\b",
    re.I,
)
DONE_RE = re.compile(r"^(done|finished|completed|ticked off|tick off|got the|bought the)\s+(.+)$", re.I)

FILLER_PREFIXES = ("add ", "buy ", "get ", "grab ", "need ", "pick up ", "we need ")
TIME_RE = re.compile(r"\b(\d{1,2}\s*:\s*\d{2}\s*(am|pm)?|\d{1,2}\s*(am|pm))\b", re.I)
DURATION_RE = re.compile(r"for\s+(\d+)\s*(min|mins|minute|minutes|hour|hours|hr|hrs)", re.I)

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": NOTION_VERSION,
    "Content-Type": "application/json",
}

_db_ids: dict[str, str] = {}
_reminded: set[str] = set()


def _tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo(TIMEZONE)
        except Exception:  # pragma: no cover
            return None
    return None


def now_local() -> datetime:
    tz = _tz()
    return datetime.now(tz) if tz else datetime.now()


# --- Notion ------------------------------------------------------------------

async def resolve_databases() -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        for key, title in LIST_TITLES.items():
            try:
                resp = await client.post(
                    "https://api.notion.com/v1/search",
                    headers=NOTION_HEADERS,
                    json={"query": title, "filter": {"property": "object", "value": "database"}},
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                log.error("Notion search failed for '%s': %s", title, exc)
                continue
            for db in resp.json().get("results", []):
                db_title = "".join(t.get("plain_text", "") for t in db.get("title", [])).strip()
                if db_title.lower() == title.lower():
                    _db_ids[key] = db["id"]
                    log.info("Resolved '%s' -> %s", title, db["id"])
                    break
            else:
                log.warning("Could NOT find a Notion database titled '%s'.", title)


async def add_to_list(key: str, text: str) -> bool:
    db_id = _db_ids.get(key)
    if not db_id:
        await resolve_databases()
        db_id = _db_ids.get(key)
    if not db_id:
        return False
    payload = {
        "parent": {"database_id": db_id},
        "properties": {"Name": {"title": [{"text": {"content": text}}]}},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            "https://api.notion.com/v1/pages", headers=NOTION_HEADERS, json=payload
        )
    if resp.status_code >= 300:
        log.error("Notion create failed (%s): %s", resp.status_code, resp.text)
        return False
    return True


def _page_title(page) -> str:
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in prop.get("title", [])).strip()
    return ""


DONE_WORDS = {"done", "complete", "completed", "finished"}


def _is_done(page) -> bool:
    for name, prop in (page.get("properties") or {}).items():
        kind = prop.get("type")
        if kind == "checkbox" and any(w in name.lower() for w in ("done", "complete")):
            if prop.get("checkbox"):
                return True
        elif kind in ("status", "select"):
            val = (prop.get(kind) or {}).get("name", "")
            if val.lower() in DONE_WORDS:
                return True
    return False


def _due_date(page):
    dates = []
    for name, prop in (page.get("properties") or {}).items():
        if prop.get("type") == "date" and (prop.get("date") or {}).get("start"):
            dates.append((0 if "due" in name.lower() else 1, prop["date"]["start"][:10]))
    if not dates:
        return None
    try:
        return datetime.strptime(min(dates)[1], "%Y-%m-%d").date()
    except ValueError:
        return None


def _created(page):
    try:
        return datetime.fromisoformat(page["created_time"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None


async def list_items_full(key: str, limit: int = 100):
    """Open items as dicts (id, title, created, due), oldest first; None if unreachable."""
    db_id = _db_ids.get(key)
    if not db_id:
        await resolve_databases()
        db_id = _db_ids.get(key)
    if not db_id:
        return None
    payload = {
        "page_size": limit,
        "sorts": [{"timestamp": "created_time", "direction": "ascending"}],
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"https://api.notion.com/v1/databases/{db_id}/query",
            headers=NOTION_HEADERS,
            json=payload,
        )
    if resp.status_code >= 300:
        log.error("Notion query failed (%s): %s", resp.status_code, resp.text)
        return None
    items = []
    for page in resp.json().get("results", []):
        title = _page_title(page)
        if title and not _is_done(page):
            items.append(
                {"id": page["id"], "title": title, "created": _created(page), "due": _due_date(page)}
            )
    return items


async def list_items(key: str, limit: int = 100):
    """Return [(page_id, title)] for open items in a list, or None if unreachable."""
    full = await list_items_full(key, limit)
    if full is None:
        return None
    return [(i["id"], i["title"]) for i in full]


def _match_item(items, query: str):
    q = query.strip().lower()
    for pid, title in items:
        if title.lower() == q:
            return pid, title
    for pid, title in items:
        if q in title.lower() or title.lower() in q:
            return pid, title
    return None


async def complete_item(keys, query: str):
    """Archive the first item matching `query` across lists `keys`. -> (title, key) or None."""
    for key in keys:
        items = await list_items(key)
        if not items:
            continue
        hit = _match_item(items, query)
        if not hit:
            continue
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.patch(
                f"https://api.notion.com/v1/pages/{hit[0]}",
                headers=NOTION_HEADERS,
                json={"archived": True},
            )
        if resp.status_code >= 300:
            log.error("Notion archive failed (%s): %s", resp.status_code, resp.text)
            continue
        return hit[1], key
    return None


# --- Microsoft Graph (Outlook calendar) --------------------------------------

async def graph_token() -> str:
    url = f"https://login.microsoftonline.com/{MS_TENANT_ID}/oauth2/v2.0/token"
    data = {
        "client_id": MS_CLIENT_ID,
        "client_secret": MS_CLIENT_SECRET,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(url, data=data)
        r.raise_for_status()
        return r.json()["access_token"]


_calendar_base = None


async def calendar_base(token: str) -> str:
    """Graph URL prefix for the family calendar (named calendar, or the primary one)."""
    global _calendar_base
    if _calendar_base:
        return _calendar_base
    user = f"https://graph.microsoft.com/v1.0/users/{MS_USER_EMAIL}"
    if not MS_CALENDAR_NAME:
        _calendar_base = user
        return _calendar_base
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{user}/calendars", headers=headers, params={"$top": "100"})
        if r.status_code >= 300:
            log.error("Graph list calendars failed (%s): %s", r.status_code, r.text)
            return user
        cal = next(
            (c for c in r.json().get("value", []) if c.get("name", "").lower() == MS_CALENDAR_NAME.lower()),
            None,
        )
        if cal is None:
            r = await client.post(f"{user}/calendars", headers=headers, json={"name": MS_CALENDAR_NAME})
            if r.status_code >= 300:
                log.error("Graph create calendar failed (%s): %s", r.status_code, r.text)
                return user
            cal = r.json()
            log.info("Created shared calendar '%s'", MS_CALENDAR_NAME)
        base = f"{user}/calendars/{cal['id']}"
        for email in MS_SHARE_WITH:
            pr = await client.post(
                f"{base}/calendarPermissions",
                headers=headers,
                json={
                    "emailAddress": {"name": email, "address": email},
                    "isInsideOrganization": True,
                    "isRemovable": True,
                    "role": "write",
                },
            )
            if pr.status_code >= 300:
                log.warning("Sharing calendar with %s failed (%s): %s", email, pr.status_code, pr.text)
            else:
                log.info("Shared '%s' calendar with %s (can edit)", MS_CALENDAR_NAME, email)
    _calendar_base = base
    return base


async def create_event(subject, start_dt, end_dt):
    try:
        token = await graph_token()
    except Exception as exc:  # noqa: BLE001
        log.error("Graph token error: %s", exc)
        return False, "couldn't sign in to Microsoft"
    url = f"{await calendar_base(token)}/events"
    body = {
        "subject": subject,
        "start": {"dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": TIMEZONE},
        "end": {"dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": TIMEZONE},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=body,
        )
    if r.status_code >= 300:
        log.error("Graph create event failed (%s): %s", r.status_code, r.text)
        if r.status_code in (401, 403):
            return False, "the app needs Calendars.ReadWrite permission in Azure"
        return False, "Microsoft rejected the event"
    return True, "ok"


async def list_events(start_dt, end_dt):
    """Return Outlook events between two datetimes (tz-aware), soonest first."""
    try:
        token = await graph_token()
    except Exception as exc:  # noqa: BLE001
        log.error("Graph token error (list): %s", exc)
        return []
    url = f"{await calendar_base(token)}/calendarView"
    params = {
        "startDateTime": start_dt.isoformat(),
        "endDateTime": end_dt.isoformat(),
        "$orderby": "start/dateTime",
        "$top": "50",
    }
    headers = {"Authorization": f"Bearer {token}", "Prefer": f'outlook.timezone="{TIMEZONE}"'}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(url, headers=headers, params=params)
    if r.status_code >= 300:
        log.error("Graph list events failed (%s): %s", r.status_code, r.text)
        return []
    return r.json().get("value", [])


def _event_start(ev):
    s = (ev.get("start", {}) or {}).get("dateTime", "")[:19]
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def parse_event_from_text(text: str):
    """Fallback date parser -> (subject, start_dt, end_dt) or None."""
    dur_min = 60
    m = DURATION_RE.search(text)
    if m:
        n = int(m.group(1))
        dur_min = n * 60 if m.group(2).lower().startswith(("h", "hr")) else n
    text_wo_dur = DURATION_RE.sub(" ", text)
    found = search_dates(
        text_wo_dur,
        languages=["en"],
        settings={"PREFER_DATES_FROM": "future", "RETURN_AS_TIMEZONE_AWARE": False},
    )
    if not found:
        return None
    phrase, start_dt = found[-1]
    subject = strip_filler(text_wo_dur.replace(phrase, " "))
    subject = re.sub(r"\b(on|at|the)\b", " ", subject, flags=re.I)
    subject = re.sub(r"\s+", " ", subject).strip(" ,.-")
    return (subject or "Appointment", start_dt, start_dt + timedelta(minutes=dur_min))


# --- AI classifier -----------------------------------------------------------

CLASSIFY_SYSTEM = (
    "You are {name}, a family household assistant and personal assistant. Read the user's message and put it "
    "in exactly ONE section, with a cleaned short title.\n\n"
    "Sections:\n"
    "- shopping: groceries/household items to buy (milk, dish soap, batteries)\n"
    "- todo: tasks, chores, errands, reminders to do (call plumber, pay rego, mow lawn)\n"
    "- dream: big long-term family goals/aspirations (buy a boat, trip to Japan, get married)\n"
    "- idea: fun ideas or suggestions to consider (pizza night, redo the garden, weekend away)\n"
    "- calendar: an appointment/event with a specific date and time (hair appt Wed 11:30am)\n"
    "- agenda: a question about what is coming up on the calendar (what's on today / this week)\n"
    "- list: a request to see a list's contents (what's on the shopping list); set list_section to "
    "shopping|todo|dream|idea, or null for all lists\n"
    "- plan: asks for help getting organised, a plan, priorities, or a review of the whole board\n"
    "- done: the user says something is finished or bought and should be ticked off; "
    "title is the item\n\n"
    'Return ONLY minified JSON: {{"section":"shopping|todo|dream|idea|calendar|agenda|list|done|plan",'
    '"list_section":"shopping|todo|dream|idea|null",'
    '"title":"short cleaned title","start":"YYYY-MM-DDTHH:MM or null",'
    '"duration_min":integer or null}}\n'
    "Strip filler like 'add', 'remember to', 'we need to'. For calendar resolve the "
    "date/time to local ISO and default duration to 60 unless stated. "
    "Today is {today} ({tz})."
)


async def classify(text: str):
    system = CLASSIFY_SYSTEM.format(name=BOT_NAME, today=now_local().strftime("%A %Y-%m-%d %H:%M"), tz=TIMEZONE)
    body = {
        "model": CLASSIFIER_MODEL,
        "max_tokens": 200,
        "system": system,
        "messages": [{"role": "user", "content": text}],
    }
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
            r.raise_for_status()
            content = r.json()["content"][0]["text"]
        match = re.search(r"\{.*\}", content, re.S)
        data = json.loads(match.group(0)) if match else None
        if data and data.get("section") in SECTIONS:
            return data
    except Exception as exc:  # noqa: BLE001
        log.error("Classifier error: %s", exc)
    return None


# --- Helpers -----------------------------------------------------------------

def authorized(update: Update) -> bool:
    if ALLOWED_USER_IDS is None:
        return True
    user = update.effective_user
    return bool(user and user.id in ALLOWED_USER_IDS)


def strip_filler(text: str) -> str:
    lowered = text.lower()
    for prefix in FILLER_PREFIXES:
        if lowered.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def fmt(dt) -> str:
    return dt.strftime("%a %d %b, %I:%M %p").replace(" 0", " ")


def _clock(dt) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def format_agenda(header: str, events) -> str:
    if not events:
        return header + "\n\nNothing on the calendar — enjoy the breathing room. 🎉"
    lines = [header]
    current_day = None
    for ev in events:
        dt = _event_start(ev)
        if dt is None:
            continue
        day = dt.strftime("%A %d %b")
        if day != current_day:
            lines.append(f"\n📅 {day}")
            current_day = day
        lines.append(f"  • {_clock(dt)} — {ev.get('subject', '(no title)')}")
    return "\n".join(lines)


async def file_to_list(update: Update, key: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        await update.message.reply_text("Give me something to add, e.g. milk")
        return
    if await add_to_list(key, text):
        await update.message.reply_text(f"Added “{text}” to {LIST_LABEL[key]} ✅")
    else:
        await update.message.reply_text(
            f"Couldn't reach {LIST_LABEL[key]} in Notion — check {BOT_NAME} is connected to the hub page."
        )


async def file_to_calendar(update: Update, subject, start_dt, end_dt) -> None:
    ok, msg = await create_event(subject or "Appointment", start_dt, end_dt)
    if ok:
        await update.message.reply_text(
            f"📅 Added “{subject}” to the {CAL_LABEL} calendar\n{fmt(start_dt)} – {_clock(end_dt)}"
        )
    else:
        await update.message.reply_text(f"Couldn't add that to the calendar — {msg}.")


async def route_calendar(update: Update, text, data=None) -> None:
    if not CALENDAR_ENABLED:
        await file_to_list(update, "todo", (data or {}).get("title") or strip_filler(text))
        return
    start_dt = end_dt = subject = None
    if data and data.get("start"):
        try:
            start_dt = datetime.fromisoformat(data["start"])
        except Exception:  # noqa: BLE001
            start_dt = dateparser.parse(data["start"])
        if start_dt:
            dur = int(data.get("duration_min") or 60)
            end_dt = start_dt + timedelta(minutes=dur)
            subject = data.get("title")
    if start_dt is None:
        parsed = parse_event_from_text(text)
        if not parsed:
            await update.message.reply_text(
                "I couldn't work out the date/time. Try e.g. “hair appt Wed 12 July 11:30am for 30 min”."
            )
            return
        subject, start_dt, end_dt = parsed
    await file_to_calendar(update, subject, start_dt, end_dt)


# --- Reminders (scheduled jobs) ----------------------------------------------

async def _broadcast(context, text):
    for uid in (ALLOWED_USER_IDS or set()):
        try:
            await context.bot.send_message(chat_id=uid, text=text)
        except Exception as exc:  # noqa: BLE001
            log.error("Reminder send to %s failed: %s", uid, exc)


async def gather_board():
    """Open items from every list; unreachable lists come back as []."""
    board = {}
    for key in LIST_TITLES:
        board[key] = await list_items_full(key) or []
    return board


def board_sections(board, today, morning: bool):
    """Lines describing what needs attention on the Notion board."""
    todos = board.get("todo", [])
    overdue = [i for i in todos if i["due"] and i["due"] < today]
    due_today = [i for i in todos if i["due"] == today]
    soon = [i for i in todos if i["due"] and today < i["due"] <= today + timedelta(days=3)]
    cutoff = datetime.now().astimezone() - timedelta(days=STALE_DAYS)
    stale = [
        i for i in todos
        if not i["due"] and i["created"] and i["created"] < cutoff
    ]
    lines = []
    if overdue:
        lines.append("🔴 Overdue:")
        lines += [f"  • {i['title']} (was due {i['due'].strftime('%a %d %b')})" for i in overdue[:5]]
    if due_today:
        lines.append("🟠 Due today:")
        lines += [f"  • {i['title']}" for i in due_today[:5]]
    if morning and soon:
        lines.append("🟡 Coming up this week:")
        lines += [f"  • {i['title']} ({i['due'].strftime('%a')})" for i in soon[:5]]
    if stale:
        lines.append(f"🕸 Still hanging around ({STALE_DAYS}+ days):")
        lines += [f"  • {i['title']}" for i in stale[:3]]
    if morning:
        shopping = board.get("shopping", [])
        if shopping:
            names = ", ".join(i["title"] for i in shopping[:8])
            more = f" +{len(shopping) - 8} more" if len(shopping) > 8 else ""
            lines.append(f"🛒 Shopping ({len(shopping)}): {names}{more}")
        open_todos = len(todos) - len(overdue) - len(due_today)
        if open_todos > 0:
            lines.append(f"📝 {open_todos} other to-do(s) open — /list todo")
    return lines


async def build_briefing(header: str, morning: bool) -> str:
    now = now_local()
    parts = [header]
    if CALENDAR_ENABLED:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) if morning else now
        events = await list_events(start, start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2))
        cal = format_agenda("", events).strip()
        if events:
            parts.append(cal)
    lines = board_sections(await gather_board(), now.date(), morning)
    if lines:
        parts.append("\n".join(lines))
    return "\n\n".join(parts) if len(parts) > 1 else ""


async def morning_briefing(context):
    text = await build_briefing(f"☀️ Good morning! {BOT_NAME} here with today's rundown.", True)
    await _broadcast(context, text or f"☀️ Good morning! Nothing on the board — enjoy the calm. 🎉")
    if now_local().weekday() == WEEKLY_REVIEW_DAY:
        await weekly_review(context)


async def afternoon_update(context):
    text = await build_briefing("👋 Afternoon check-in — what still needs doing:", False)
    if text:
        await _broadcast(context, text)


async def plan_with_ai(summary: str) -> str:
    system = (
        f"You are {BOT_NAME}, a warm, practical family personal assistant. Given the family's "
        "calendar and Notion lists, write a short prioritised plan: what to tackle first, what "
        "can wait, and one gentle suggestion to stay organised. Plain text, under 150 words, "
        "no markdown headings."
    )
    body = {
        "model": CLASSIFIER_MODEL,
        "max_tokens": 400,
        "system": system,
        "messages": [{"role": "user", "content": summary}],
    }
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
            r.raise_for_status()
            return r.json()["content"][0]["text"].strip()
    except Exception as exc:  # noqa: BLE001
        log.error("Plan error: %s", exc)
        return ""


async def build_review(header: str, days: int) -> str:
    now = now_local()
    parts = [header]
    if CALENDAR_ENABLED:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        events = await list_events(start, start + timedelta(days=days))
        if events:
            parts.append(format_agenda("", events).strip())
    board = await gather_board()
    lines = board_sections(board, now.date(), True)
    if lines:
        parts.append("\n".join(lines))
    ideas = board.get("idea", [])
    if ideas:
        parts.append("💡 Ideas parked: " + ", ".join(i["title"] for i in ideas[:5]))
    text = "\n\n".join(parts)
    if SMART and len(parts) > 1:
        plan = await plan_with_ai(text)
        if plan:
            text += f"\n\n🧭 {BOT_NAME}'s suggestion:\n{plan}"
    return text if len(parts) > 1 else ""


async def weekly_review(context):
    text = await build_review(f"🗓 Weekly planning from {BOT_NAME} — the week ahead:", 7)
    if text:
        await _broadcast(context, text)


async def send_plan(update: Update) -> None:
    text = await build_review(f"🧭 {BOT_NAME}'s plan:", 3)
    await update.message.reply_text(text or "Everything's clear — nothing needs your attention. 🎉")


async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if authorized(update):
        await send_plan(update)


async def check_upcoming(context):
    now = now_local()
    events = await list_events(now, now + timedelta(minutes=PRE_EVENT_MIN + 5))
    now_naive = now.replace(tzinfo=None)
    for ev in events:
        dt = _event_start(ev)
        if dt is None:
            continue
        mins = (dt - now_naive).total_seconds() / 60
        eid = ev.get("id", "")
        if 0 <= mins <= PRE_EVENT_MIN and eid and eid not in _reminded:
            _reminded.add(eid)
            await _broadcast(
                context,
                f"⏰ Coming up in ~{int(round(mins))} min: {ev.get('subject', '(event)')} at {_clock(dt)}",
            )


# --- Command handlers --------------------------------------------------------

async def cmd_shop(u, c):
    if authorized(u): await file_to_list(u, "shopping", " ".join(c.args))
async def cmd_todo(u, c):
    if authorized(u): await file_to_list(u, "todo", " ".join(c.args))
async def cmd_dream(u, c):
    if authorized(u): await file_to_list(u, "dream", " ".join(c.args))
async def cmd_idea(u, c):
    if authorized(u): await file_to_list(u, "idea", " ".join(c.args))
async def cmd_cal(u, c):
    if authorized(u): await route_calendar(u, " ".join(c.args))


async def send_agenda(update: Update) -> None:
    if not CALENDAR_ENABLED:
        await update.message.reply_text("The calendar isn't switched on yet.")
        return
    now = now_local()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    events = await list_events(start, start + timedelta(days=3))
    await update.message.reply_text(format_agenda("📅 Here's your agenda:", events))


async def cmd_agenda(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if authorized(update):
        await send_agenda(update)


def format_list(key: str, items) -> str:
    if items is None:
        return f"Couldn't reach {LIST_LABEL[key]} in Notion — check {BOT_NAME} is connected to the hub page."
    if not items:
        return f"{LIST_LABEL[key]}: all clear ✨"
    lines = [f"{LIST_LABEL[key]} ({len(items)}):"]
    lines += [f"  • {title}" for _, title in items]
    return "\n".join(lines)


async def send_lists(update: Update, key=None) -> None:
    keys = [key] if key else list(LIST_TITLES)
    parts = [format_list(k, await list_items(k)) for k in keys]
    await update.message.reply_text("\n\n".join(parts))


async def do_done(update: Update, query: str, key=None) -> None:
    query = (query or "").strip()
    if not query:
        await update.message.reply_text("Tell me what's done, e.g. /done milk")
        return
    keys = [key] if key else ["shopping", "todo", "idea", "dream"]
    hit = await complete_item(keys, query)
    if hit:
        await update.message.reply_text(f"Ticked off “{hit[0]}” from {LIST_LABEL[hit[1]]} ✔️")
    else:
        await update.message.reply_text(f"I couldn't find “{query}” on your lists.")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    arg = " ".join(context.args).strip().lower()
    key = LIST_ALIASES.get(arg) if arg else None
    if arg and key is None:
        await update.message.reply_text("Which list? shopping, todo, dreams or ideas.")
        return
    await send_lists(update, key)


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if authorized(update):
        await do_done(update, " ".join(context.args))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    await update.message.reply_text(
        f"Hi, I'm {BOT_NAME}, your family PA 👋 Just message me in plain English and I'll file it in the right place:\n\n"
        "• “milk” → Shopping\n"
        "• “call the plumber” → To-Do\n"
        "• “trip to Japan” → Dreams\n"
        "• “friday pizza night” → Ideas\n"
        "• “dentist Tuesday 2pm for 30 min” → Outlook calendar\n\n"
        "Ask me things too:\n"
        "• “what's on today?” or /agenda → your calendar\n"
        "• “what's on the shopping list?” or /list [shopping|todo|dreams|ideas]\n"
        "• “done milk” or /done milk → tick it off\n"
        "• /plan → I check the whole board and calendar and tell you what to tackle first\n\n"
        "I keep an eye on the Notion board for you: a morning rundown (overdue and due to-dos, shopping, "
        "calendar), an afternoon nudge, and a weekly planning message. I'll also give a heads-up before calendar events.\n"
        "• force a section: /shop /todo /dream /idea /cal"
    )


def quick_intent(text: str):
    """Keyword fallback for questions and tick-offs when the AI classifier is off."""
    if PLAN_RE.match(text):
        return {"section": "plan"}
    m = DONE_RE.match(text)
    if m:
        return {"section": "done", "title": m.group(2).strip()}
    if LIST_QUERY_RE.match(text) and LIST_NAME_RE.search(text):
        name = LIST_NAME_RE.search(text).group(1).lower().replace("to-do", "todo")
        return {"section": "list", "list_section": LIST_ALIASES.get(name)}
    if AGENDA_RE.match(text):
        return {"section": "agenda"}
    return None


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text(f"Sorry — you're not on {BOT_NAME}'s guest list. 🙈")
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    data = quick_intent(text)
    if data is None and SMART:
        data = await classify(text)
    section = data.get("section") if data else None

    if section is None:
        section = "calendar" if (CALENDAR_ENABLED and TIME_RE.search(text)) else "shopping"

    if section == "agenda":
        await send_agenda(update)
        return
    if section == "plan":
        await send_plan(update)
        return
    if section == "list":
        key = LIST_ALIASES.get(str((data or {}).get("list_section") or "").lower())
        await send_lists(update, key)
        return
    if section == "done":
        await do_done(update, (data or {}).get("title") or text)
        return
    if section == "calendar":
        await route_calendar(update, text, data)
        return

    title = (data or {}).get("title") if data else None
    if not title:
        title = strip_filler(text) if section == "shopping" else text
    await file_to_list(update, section, title)


# --- Startup -----------------------------------------------------------------

async def post_init(app: Application) -> None:
    log.info("%s starting up — resolving Notion databases…", BOT_NAME)
    await resolve_databases()
    log.info(
        "Smart routing: %s | Calendar: %s | Reminders: %s",
        SMART, CALENDAR_ENABLED, REMINDERS_ENABLED,
    )
    if CALENDAR_ENABLED and MS_CALENDAR_NAME:
        try:
            await calendar_base(await graph_token())
        except Exception as exc:  # noqa: BLE001
            log.error("Could not set up the shared calendar: %s", exc)


def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["shop", "shopping"], cmd_shop))
    app.add_handler(CommandHandler("todo", cmd_todo))
    app.add_handler(CommandHandler("dream", cmd_dream))
    app.add_handler(CommandHandler("idea", cmd_idea))
    app.add_handler(CommandHandler(["cal", "appt", "event", "calendar"], cmd_cal))
    app.add_handler(CommandHandler(["agenda", "today", "upcoming"], cmd_agenda))
    app.add_handler(CommandHandler(["list", "lists", "show"], cmd_list))
    app.add_handler(CommandHandler(["done", "tick"], cmd_done))
    app.add_handler(CommandHandler(["plan", "organise", "organize", "review"], cmd_plan))
    app.add_handler(CommandHandler(["help", "start"], cmd_help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    if REMINDERS_ENABLED and app.job_queue is not None:
        tz = _tz()
        app.job_queue.run_daily(morning_briefing, time=dtime(MORNING_HOUR, 0, tzinfo=tz))
        app.job_queue.run_daily(afternoon_update, time=dtime(AFTERNOON_HOUR, 0, tzinfo=tz))
        if CALENDAR_ENABLED:
            app.job_queue.run_repeating(check_upcoming, interval=900, first=120)
        log.info(
            "Briefings on: morning %02d:00, afternoon %02d:00, %d-min pre-event.",
            MORNING_HOUR, AFTERNOON_HOUR, PRE_EVENT_MIN,
        )

    log.info("%s is listening for messages.", BOT_NAME)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
