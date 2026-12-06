# /// script
# requires-python = ">=3.12"
# dependencies = ["claude-agent-sdk==0.2.189", "starlette>=0.46", "uvicorn>=0.34"]
# ///
"""Phial: an exam tutor over your own course files, on your Mac, signed in with your Claude subscription (no API key,
nothing billed per use).

  chat page  ->  this server  ->  Claude (Agent SDK)  ->  Read/Grep/Glob over library/ (text copies) and the originals
                      |                                   + record_quiz (a tool of ours: quiz results into the store)
                      +-- SQLite (data/phial.db): chats, answers as replayable event logs, quiz results

    uv run server.py      # http://localhost:8790
"""
import asyncio, contextlib, datetime, json, os, pathlib, re, sqlite3, time, uuid

import uvicorn
from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                              PermissionResultAllow, PermissionResultDeny, ResultMessage, StreamEvent, SystemMessage,
                              TextBlock, ToolResultBlock, ToolUseBlock, UserMessage, create_sdk_mcp_server, tool)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from config import (ABOUT, CALENDAR, COURSES, COURSES_ROOT, DAY_CAP, IGNORE_CALENDARS, MUSIC, NAME, PAGES, SHARED_PAGES, SHORTEST,
                    STARTERS, STUDY_HOURS)

ROOT = pathlib.Path(__file__).resolve().parent
LIBRARY = ROOT / "library"
RULES = ROOT / "rules"
PORT = int(os.environ.get("PHIAL_PORT", "8790"))
MODEL = os.environ.get("PHIAL_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("PHIAL_EFFORT", "medium")
DB = ROOT / "data" / "phial.db"
# The bundled Claude Code is signed in as you, so without this it loads every claude.ai connector's
# tools into every turn (a large, useless share of the Max plan's limits), plus auto-memory and git notes.
AGENT_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
             "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1"}


# ---------- store ----------
def db() -> sqlite3.Connection:
    DB.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        create table if not exists chats (id text primary key, course text, title text, session_id text,
                                          created real, updated real);
        create table if not exists turns (id text primary key, chat_id text, question text, events text,
                                          status text, created real);
        create table if not exists quiz (id integer primary key, course text, topic text, correct integer,
                                         note text, at real);
        create table if not exists blocks (uid text primary key, title text, course text, start real, end real,
                                           notes text, status text, marked real);
        create table if not exists moves (id integer primary key, from_uid text, kind text, to_uid text,
                                          to_local text, prev text, note text, at real, undone real);
        create table if not exists ticks (key text primary key, status text, marked real);
        create table if not exists reworks (id integer primary key, text text, summary text, undo text, at real,
                                            undone real);
        create table if not exists pomodoros (id integer primary key, chat_id text, course text, kind text,
                                              minutes real, started real, ended real);
    """)
    if "confidence" not in {r[1] for r in conn.execute("pragma table_info(quiz)")}:
        conn.execute("alter table quiz add column confidence text")
    if "block_uid" not in [r[1] for r in conn.execute("pragma table_info(chats)")]:
        conn.execute("alter table chats add column block_uid text")  # the plan block a chat was started from
    return conn


# ---------- the review schedule (design/research.md, sections 2, 3 and 8) ----------
# Successive relearning: a topic is "secure" once it is answered right, without guessing, on SECURE_DAYS separate days.
# A miss makes it due again at once; a right answer brings it back after GAPS days (about 20-40% of a week, Cepeda 2008),
# never later than the day before that course's final. The schedule decides, not the student (Rawson et al. 2013).
SECURE_DAYS = 3
GAPS = {1: 1, 2: 2}


def review(course: str) -> dict:
    rows = db().execute("select topic, correct, confidence, note, at from quiz where course = ? order by at",
                        (course,)).fetchall()
    _, exam = course_rules(course)
    now = datetime.datetime.now()
    topics: dict[str, dict] = {}
    for r in rows:
        day = datetime.date.fromtimestamp(r["at"])
        t = topics.setdefault(r["topic"], {"topic": r["topic"], "right": 0, "wrong": 0, "days": set(), "last_at": 0,
                                            "last_ok": True, "confident_miss": False, "note": ""})
        t["last_at"], t["last_ok"] = r["at"], bool(r["correct"])
        if r["correct"]:
            t["right"] += 1
            if r["confidence"] != "guess":
                t["days"].add(day)  # a lucky guess doesn't count toward secure
        else:
            t["wrong"] += 1
            t["days"] = set()       # a miss starts the relearning over
            t["confident_miss"] = r["confidence"] == "sure"
            t["note"] = r["note"] or ""
    out = {"due": [], "later": [], "secure": []}
    for t in topics.values():
        streak = len(t["days"])
        if not t["last_ok"]:
            due = datetime.datetime.fromtimestamp(t["last_at"])  # due now
        elif streak >= SECURE_DAYS:
            out["secure"].append({"topic": t["topic"]})
            continue
        else:
            last = datetime.datetime.fromtimestamp(t["last_at"])
            due = datetime.datetime.combine(last.date() + datetime.timedelta(days=GAPS.get(streak, 1)), datetime.time(6))
            if exam:
                due = min(due, datetime.datetime.combine(exam.date() - datetime.timedelta(days=1), datetime.time(6)))
        item = {"topic": t["topic"], "right": t["right"], "wrong": t["wrong"], "streak": streak,
                "confident_miss": t["confident_miss"] and not t["last_ok"], "note": t["note"] if not t["last_ok"] else "",
                "due": due.isoformat(timespec="minutes")}
        (out["due"] if due <= now else out["later"]).append(item)
    # confident misses first (they're the misconceptions), then the most-missed
    out["due"].sort(key=lambda i: (not i["confident_miss"], -i["wrong"], i["streak"]))
    out["later"].sort(key=lambda i: i["due"])
    return out


def calibration(course: str | None = None) -> dict:
    """How often the student is right when sure, unsure or guessing (feedback on this reduces overconfidence)."""
    q = "select confidence, count(*) n, sum(correct) ok from quiz where confidence in ('sure','unsure','guess')"
    rows = db().execute(q + (" and course = ?" if course else "") + " group by confidence", (course,) if course else ()).fetchall()
    return {r["confidence"]: {"n": r["n"], "right": r["ok"]} for r in rows}


# ---------- the tutor's own tool ----------
def quiz_server(course: str):
    @tool("record_quiz", "Record the result of one question the student just answered (quiz, blurt point, mock exam question, "
          "pretest), so the review schedule brings it back at the right time. confidence is what the student said before "
          "seeing the answer: sure, unsure, guess, or unknown if they didn't say.",
          {"topic": str, "correct": bool, "confidence": str, "note": str})
    async def record_quiz(args):
        conf = str(args.get("confidence") or "unknown").lower().strip()
        conf = conf if conf in ("sure", "unsure", "guess") else "unknown"
        db_ = db()
        db_.execute("insert into quiz (course, topic, correct, confidence, note, at) values (?, ?, ?, ?, ?, ?)",
                    (course, args["topic"].strip()[:80], int(bool(args["correct"])), conf,
                     str(args.get("note", ""))[:300], time.time()))
        db_.commit()
        r = review(course)
        state = next((f"secure ({SECURE_DAYS} separate days right)" for i in r["secure"] if i["topic"] == args["topic"].strip()[:80]), None) \
            or next((f"due again {i['due']}" for i in r["later"] if i["topic"] == args["topic"].strip()[:80]), "due again now")
        return {"content": [{"type": "text", "text": f"Recorded. Schedule: {state}."}]}
    return create_sdk_mcp_server("study", tools=[record_quiz])


# ---------- what the tutor may read (checked as can_use_tool and before every tool) ----------
def _inside(path: pathlib.Path, folders) -> bool:
    return any(path == f or f in path.parents for f in folders)


def _target(tool_name: str, args: dict) -> pathlib.Path:
    raw = args.get("file_path") if tool_name == "Read" else args.get("path") or str(ROOT)
    path = pathlib.Path(os.path.expanduser(raw))
    return (path if path.is_absolute() else ROOT / path).resolve()


def guard_for(course: str):
    readable = [LIBRARY / course, LIBRARY / "_shared", (COURSES_ROOT / COURSES[course]).resolve(),
                (ROOT / "notes" / course).resolve(), (ROOT / "notes" / "_shared").resolve()]

    async def check(tool_name, args, _context):
        if tool_name == "mcp__study__record_quiz":
            return PermissionResultAllow()
        if tool_name in ("Read", "Grep", "Glob"):
            if _inside(_target(tool_name, args), readable):
                return PermissionResultAllow()
            return PermissionResultDeny(message=f"Only this course's files can be read: library/{course}/ "
                                                f"and {readable[2]}.")
        return PermissionResultDeny(message=f"{tool_name} isn't available here.")

    async def hook(data, _tool_use_id, context):
        decision = await check(data["tool_name"], data["tool_input"], context)
        if isinstance(decision, PermissionResultDeny):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": decision.message}}
        return {}
    return check, hook


# ---------- the study plan: blocks from an Apple Calendar (config.json "calendar"), checked off here ----------
# The calendar stays the place to plan; Phial copies it (JavaScript for Automation, a few seconds) and keeps only
# whether each block was done or missed, by the event's id, so moving a block in Calendar keeps its tick.
CAL_JS = """function run(argv) { const ev = Application("Calendar").calendars.byName(argv[0]).events;
  const id = ev.uid(), t = ev.summary(), s = ev.startDate(), e = ev.endDate(), d = ev.description();
  return JSON.stringify(id.map((u, i) => ({uid: u, title: t[i], start: s[i].getTime() / 1000, end: e[i].getTime() / 1000,
                                           notes: d[i] || ""}))); }"""
plan_state = {"synced": 0.0, "error": "", "task": None}


def block_course(title: str) -> str:
    return next((code for code in COURSES if code in title), "")


async def sync_plan() -> dict:
    if not CALENDAR:
        return {"ok": False, "error": 'No calendar set: add "calendar": "<name>" to config.json.'}
    proc = await asyncio.create_subprocess_exec("osascript", "-l", "JavaScript", "-e", CAL_JS, CALENDAR,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 90)
    except TimeoutError:
        proc.kill()
        out, err = b"", b"Calendar took too long to answer."
    if proc.returncode != 0 or not out:
        plan_state["error"] = err.decode().strip()[-300:] or "Calendar didn't answer."
        return {"ok": False, "error": plan_state["error"]}
    events = json.loads(out)
    conn = db()
    conn.executemany("""insert into blocks (uid, title, course, start, end, notes) values (?, ?, ?, ?, ?, ?)
                        on conflict(uid) do update set title = excluded.title, course = excluded.course,
                        start = excluded.start, end = excluded.end, notes = excluded.notes""",
                     [(e["uid"], e["title"], block_course(e["title"]), e["start"], e["end"], e["notes"]) for e in events])
    conn.execute(f"delete from blocks where uid not in ({','.join('?' * len(events))})", [e["uid"] for e in events])
    conn.commit()
    plan_state.update(synced=time.time(), error="")
    return {"ok": True, "blocks": len(events)}


def sync_soon():  # in the background, at most every ten minutes
    task = plan_state["task"]
    if CALENDAR and time.time() - plan_state["synced"] > 600 and not (task and not task.done()):
        plan_state["task"] = asyncio.create_task(sync_plan())


def plan_lines(course: str) -> str:
    now = datetime.datetime.now()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    rows = db().execute("select title, start, end, status from blocks where course = ? and start >= ? and start < ? "
                        "order by start", (course, day - 7 * 86400, day + 2 * 86400)).fetchall()
    if not rows:
        return ""
    def fmt(r):
        t = datetime.datetime.fromtimestamp(r["start"])
        return f"- {t:%a %b %d %H:%M}: {r['title'].removeprefix('STUDY · ').removeprefix(course + ' · ')[:220]}"
    behind = [fmt(r) for r in rows if r["end"] < now.timestamp() and r["status"] != "done"]
    ahead = [fmt(r) for r in rows if r["end"] >= now.timestamp()]
    return ("\n# Study plan (from their calendar)\n"
            + ("Missed or not ticked off this past week (fit these into practice when relevant):\n"
               + "\n".join(behind[-6:]) + "\n" if behind else "")
            + ("Next blocks:\n" + "\n".join(ahead[:3]) + "\n" if ahead else ""))


# ---------- missed blocks move to free time: before the work that depends on them, shorter or combined if need be ----
# When a block is ticked missed, Phial finds it a new place and writes it to the calendar:
#   * it must land before the course's final (the day before, or a few hours before if the final is tomorrow), and
#     before anything that builds on it: the course's next timed paper or mock, and any later block on the same
#     chapter or topic (learning comes before practising it);
#   * only in free time on every calendar (repeating classes and shifts included), within study hours, with a short
#     gap either side, never before a final on exam day, and without piling more than a day's limit of study;
#   * as soon as possible, since an early catch-up leaves room to review it again on a later day (spacing), while
#     avoiding late nights and a third block of the same course in one day (interleaving, sleep);
#   * at full length if it fits, else shorter (two thirds, then 45 minutes), else folded into the nearest suitable
#     block of the same course, which is lengthened if there is room after it; last, if `shortest_catch_up_minutes`
#     allows it, short sessions on up to three days.
# Every move can be undone, and ticking the original done afterwards undoes it.
HELPER = pathlib.Path(os.environ.get("PHIAL_CALENDAR_HELPER",
                                     pathlib.Path.home() / "Applications/Phial.app/Contents/MacOS/phial-calendar"))
Q = 900  # a quarter hour: slots start on the quarter


async def calendar_helper(*args: str, body: dict | None = None):
    if not HELPER.exists():
        raise RuntimeError("The calendar helper isn't built: run mac/build.sh.")
    proc = await asyncio.create_subprocess_exec(str(HELPER), *args, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(json.dumps(body or {}).encode()), 60)
    data = json.loads(out or b"{}") if out.strip() else {"error": err.decode()[-300:] or "no answer"}
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(data["error"])
    return data


def exam_minutes(course: str) -> int:
    rules = rules_text(course)
    line = (re.search(r"^Final: (.+)$", rules, re.M) or [None, rules])[1]
    if m := re.search(r"(\d+)\s*min", line):
        return int(m.group(1))
    if m := re.search(r"(\d+(?:\.\d+)?)\s*hours?", line):
        return int(float(m.group(1)) * 60)
    return 180


def topics(title: str) -> set[str]:
    """Chapter and topic labels a block names: 'Ch 11', 'Topic 7', 'Notes 3', 'App 10B'."""
    return {f"{k.lower()} {n.lower()}" for k, n in re.findall(r"\b(Ch|Chapter|Topic|Topics|Notes|App)\.?\s*(\d+[A-Z]?)", title, re.I)}


GENERIC = {"STUDY", "ECON", "ADMS", "LEARN", "DONE", "MOCK", "TIMED", "MARK", "REDO", "REVIEW", "CLASS", "LAST", "PRACTISE",
           "PRACTICE", "FINAL", "PREP", "EASY", "RESTART", "THEORY", "CASES", "SWEEP", "EXERCISE", "OUTPUT", "THIN", "TOPIC",
           "TOPICS", "NOTES", "CATCH", "WITH", "AND", "THE", "FOR", "ALL", "ANY", "NEW"}


def terms(title: str) -> set[str]:
    """Named methods in a block's heading, in capitals ('CAPM', 'GARCH', 'TVM', 'NPV'), to find practice on the same idea."""
    head = re.sub(r"^STUDY\s*·\s*[^·]*·\s*", "", title).split(":")[0]
    return {w for w in re.findall(r"\b[A-Z][A-Z0-9]{2,}\b", head) if w not in GENERIC}


def focus_of(title: str, course: str) -> str:
    rest = re.sub(r"^STUDY\s*·\s*", "", title, flags=re.I)
    return rest.split("·", 1)[1].strip() if "·" in rest else rest


def deadline(block, blocks: list, now: float) -> tuple[float, float, str]:
    """(preferred, hard) latest end for a catch-up, and why."""
    _, exam = course_rules(block["course"])
    if not exam:
        return now + 7 * 86400, now + 7 * 86400, "within a week"
    day_before = datetime.datetime.combine(exam.date() - datetime.timedelta(days=1), datetime.time(STUDY_HOURS[1]))
    hard = day_before.timestamp() if day_before.timestamp() - now > 6 * 3600 else exam.timestamp() - 3 * 3600
    why, preferred = "before the final", hard
    if block_method(block["title"], block["course"], block["start"]) in ("pretest_teach", "blurt"):
        # new material belongs before the exam-ready days (the last two before a final are for mocks and misses)
        ready = datetime.datetime.combine(exam.date() - datetime.timedelta(days=2), datetime.time(STUDY_HOURS[1])).timestamp()
        if ready - now > 6 * 3600:
            preferred, why = ready, "before your exam-ready days"
    mine = topics(block["title"])
    for b in blocks:
        if b["course"] != block["course"] or b["uid"] == block["uid"] or b["start"] <= now or b["start"] >= preferred:
            continue
        m = block_method(b["title"], b["course"], b["start"])
        if m == "mock":
            preferred, why = b["start"], f"before your {focus_of(b['title'], b['course']).split(':')[0].strip().lower()}"
            break
        if mine & topics(b["title"]):
            preferred, why = b["start"], "before you practise " + ", ".join(sorted(mine & topics(b["title"]))).title()
            break
    return preferred, hard, why


def study_close(t: float) -> float:
    """When study hours end on the day of `t` (a block that starts after midnight belongs to the night before)."""
    day = datetime.datetime.fromtimestamp(t)
    if day.hour < 5:
        day -= datetime.timedelta(days=1)
    return day.replace(hour=STUDY_HOURS[1] % 24, minute=0, second=0, microsecond=0).timestamp()


def free_slots(busy: list[tuple[float, float]], start: float, end: float, length: float, load: dict,
               same_course: dict) -> list[tuple[float, float]]:
    """Every start time (on the quarter) where `length` fits in free time, best first."""
    gap = 10 * 60
    out = []
    t = (int(start) // Q + 1) * Q
    while t + length <= end:
        day = datetime.datetime.fromtimestamp(t)
        open_, close = (day.replace(hour=STUDY_HOURS[0], minute=0, second=0),
                        day.replace(hour=STUDY_HOURS[1] % 24, minute=0, second=0))
        if day < open_:
            t = open_.timestamp(); continue
        if t + length > close.timestamp():
            t = (open_ + datetime.timedelta(days=1)).timestamp(); continue
        clash = next((e for s0, e in busy if s0 - gap < t + length and e + gap > t), None)
        if clash:
            t = ((int(clash + gap) + Q - 1) // Q) * Q; continue
        key = day.date().isoformat()
        if load.get(key, 0) + length <= DAY_CAP * 3600:
            hours_later = (t - start) / 3600
            late = 4 if day.hour >= 21 else 0                       # late slots only when nothing earlier is free
            stacked = 6 if same_course.get(key, 0) >= 2 else 0      # a third block of one course in a day
            out.append((hours_later + late + stacked, t))
        t += Q
    return [(t, t + length) for _, t in sorted(out)]


async def reschedule(uid: str, dry: bool = False) -> dict:
    """Move a missed block; with dry, only say where it would go."""
    conn = db()
    block = conn.execute("select * from blocks where uid = ?", (uid,)).fetchone()
    if not block or not block["course"]:
        return {"kind": "none", "note": "Only course study blocks are moved."}
    if not dry and conn.execute("select 1 from moves where from_uid = ? and undone is null", (uid,)).fetchone():
        return {"kind": "none", "note": "Already moved."}
    now = time.time()
    _, exam = course_rules(block["course"])
    end_window = (exam.timestamp() if exam else now + 14 * 86400)
    events = await calendar_helper("events", str(int(now)), str(int(end_window + 86400)))
    busy = [(e["start"], e["end"]) for e in events
            if not e["allDay"] and not e["free"] and e["calendar"] not in IGNORE_CALENDARS]
    for code in COURSES:                                           # finals: busy, and no study before one that day
        _, ex = course_rules(code)
        if ex and ex.timestamp() > now:
            day_open = ex.replace(hour=0, minute=0).timestamp()
            busy.append((day_open, ex.timestamp() + exam_minutes(code) * 60 + 1800))
    blocks = [dict(r) for r in conn.execute("select * from blocks where start > ? order by start", (now - 86400,))]
    load, same = {}, {}
    for e in events:
        if e["calendar"] == CALENDAR and not e["allDay"]:
            key = datetime.datetime.fromtimestamp(e["start"]).date().isoformat()
            load[key] = load.get(key, 0) + e["end"] - e["start"]
            if block["course"] in e["title"]:
                same[key] = same.get(key, 0) + 1
    preferred, hard, why = deadline(block, blocks, now)
    if dry == "debug":
        days = {}
        for d in range(7):
            day = datetime.datetime.fromtimestamp(now).date() + datetime.timedelta(days=d)
            o = datetime.datetime.combine(day, datetime.time(STUDY_HOURS[0])).timestamp()
            c = datetime.datetime.combine(day, datetime.time(STUDY_HOURS[1])).timestamp()
            spans = sorted((max(a, o), min(b, c)) for a, b in busy if b > o and a < c)
            free, t = [], max(o, now)
            for a, b in spans:
                if a > t: free.append(round((a - t) / 3600, 2))
                t = max(t, b)
            if c > t: free.append(round((c - t) / 3600, 2))
            days[day.isoformat()] = {"study_h": round(load.get(day.isoformat(), 0) / 3600, 1), "free_gaps_h": free}
        fs = [e for e in events if e["calendar"] == CALENDAR][:3]
        return {"preferred": preferred, "hard": hard, "why": why, "days": days,
                "helper_ids": [(e["id"], e["local"], e["title"][:40]) for e in fs],
                "block_uids": [(b["uid"], b["title"][:40]) for b in blocks if b["start"] > now][:3]}
    full = block["end"] - block["start"]
    focus = focus_of(block["title"], block["course"])
    missed_at = datetime.datetime.fromtimestamp(block["start"]).strftime("%a %b %d %-I:%M %p")
    start_from = now + 1800

    def single(limit, length):
        slots = free_slots(busy, start_from, limit, length, load, same)
        return [slots[0]] if slots else None

    def split(limit, total, partial=False):
        """Two or three sessions of 45–90 min on different days if possible (spacing), adding up to `total`. partial:
        the last resort, the shortest sessions allowed on up to three days, covering as much as they can."""
        for chunk in ((SHORTEST * 60,) if partial else (90 * 60, 60 * 60, 45 * 60)):
            picked, days, extra = [], set(), dict(load)
            for s0, e0 in free_slots(busy, start_from, limit, chunk, extra, same):
                day = datetime.datetime.fromtimestamp(s0).date()
                if day in days or any(a0 - 600 < e0 and b0 + 600 > s0 for a0, b0 in picked):
                    continue
                picked.append((s0, e0)); days.add(day)
                if sum(e - s for s, e in picked) >= total or len(picked) == 3:
                    break
            if picked and (partial or len(picked) >= 2 and sum(e - s for s, e in picked) >= total * 0.95):
                return sorted(picked)
        return None

    family = {"pretest_teach": "learn", "blurt": "learn", "mixed": "practice", "redo": "practice", "review": "practice",
              "mock": "mock"}
    mine_method = block_method(block["title"], block["course"], block["start"])
    mine_family = family[mine_method]
    others_busy = lambda b: [(s0, e0) for s0, e0 in busy if not (abs(s0 - b["start"]) < 60 and abs(e0 - b["end"]) < 60)]
    room_after = lambda b: (b["end"] + 1800 <= study_close(b["start"])
                             and not any(s0 - 600 < b["end"] + 1800 and e0 + 600 > b["end"] for s0, e0 in others_busy(b)))

    def related(limit, strict):
        """A later block of this course the catch-up can join. strict: it covers the same chapter or topic. Otherwise one
        of the same kind of work (learning with learning, practice with practice), preferring one with room after it
        to grow. A timed paper is never joined to anything, and nothing is joined to one."""
        if mine_family == "mock":
            return None
        mine = topics(block["title"])
        pool = [b for b in blocks
                if b["course"] == block["course"] and b["uid"] != uid and start_from < b["start"] < limit
                and "CATCH-UP" not in b["title"] and "[+ " not in b["title"]
                and family[block_method(b["title"], b["course"], b["start"])] != "mock"]
        if strict:
            return next((b for b in pool if mine & topics(b["title"])), None)
        same = [b for b in pool if family[block_method(b["title"], b["course"], b["start"])] == mine_family][:5]
        if mine_family == "learn":  # learning can also ride on a practice block of the course
            same += [b for b in pool if b not in same][:3]
        return next((b for b in same if room_after(b)), None)  # joining unrelated work only if it can grow to fit

    def practice_block(limit):
        """A practice block of this course (mixed questions, redo, review; not a timed paper, and not a class you attend)
        to take a missed topic as questions: one on the same topic first, else the next one with nothing folded in yet.
        A block takes at most two folded topics."""
        pool = [b for b in blocks
                if b["course"] == block["course"] and b["uid"] != uid and start_from < b["start"] < limit
                and b["title"].startswith("STUDY") and "CATCH-UP" not in b["title"] and b["title"].count("[+ ") < 2
                and family[block_method(b["title"], b["course"], b["start"])] == "practice"]
        mine = topics(block["title"]) | terms(block["title"])
        return (next((b for b in pool if mine & (topics(b["title"].split("[+ ")[0]) | terms(b["title"].split("[+ ")[0]))), None)
                or next((b for b in pool if "[+ " not in b["title"]), None))

    two_thirds = max(SHORTEST * 60, round(full * 2 / 3 / Q) * Q)
    if mine_family == "mock":  # a timed paper stays whole if it can, else a half paper, never split or joined
        plans = [("new", preferred, why, lambda: single(preferred, full)),
                 ("new", hard, "before the final", lambda: single(hard, full)),
                 ("shorter", hard, "before the final", lambda: single(hard, two_thirds) if two_thirds < full else None),
                 ("shorter", hard, "before the final (as a half paper)", lambda: single(hard, max(60 * 60, round(full / 2 / Q) * Q)))]
    else:
        plans = [  # in order of preference: whole, spaced, joined to the same topic, joined to the same kind of work,
                   # then later or smaller
            ("new", preferred, why, lambda: single(preferred, full)),
            ("split", preferred, why, lambda: split(preferred, full) if full > 75 * 60 else None),
            ("combined", preferred, why, lambda: related(preferred, strict=True)),
            ("combined", preferred, why, lambda: related(preferred, strict=False)),
            ("new", hard, "before the final", lambda: single(hard, full)),
            ("split", hard, "before the final", lambda: split(hard, full) if full > 75 * 60 else None),
            # rather than squeeze it in short, earlier material goes into practice as questions (retrieval, interleaving)
            ("practice", hard, "before the final", lambda: practice_block(hard)),
            ("shorter", hard, "before the final", lambda: single(hard, two_thirds) if two_thirds < full else None),
            ("combined", hard, "before the final", lambda: related(hard, strict=False)),
            ("shorter", hard, "before the final", lambda: single(hard, 45 * 60) if full > 45 * 60 else None),
            ("split", hard, "before the final", lambda: split(hard, full, partial=True) if SHORTEST < 45 else None),
        ]
    for kind, limit, reason, find in plans:
        found = find()
        if not found:
            continue
        if kind in ("combined", "practice"):
            joined = await combine(block, found, reason, focus, missed_at, events, busy, now, dry, kind == "practice")
            if joined:
                return joined
            continue
        parts = found
        total = sum(e - s for s, e in parts)
        short = total < full * 0.95
        when = "; ".join(f"{datetime.datetime.fromtimestamp(s0):%a %b %d, %-I:%M %p} ({int((e0 - s0) / 60)} min)"
                         for s0, e0 in parts)
        note = (f"{'Split into ' + str(len(parts)) + ' sessions' if len(parts) > 1 else 'Moved'}"
                f"{', ' + str(int(total / 60)) + ' of ' + str(int(full / 60)) + ' min' if short else ''}: {when}, {reason}.")
        if dry:
            return {"kind": kind, "note": note, "parts": parts}
        made_ids = []
        for i, (s0, e0) in enumerate(parts, 1):
            label = (f" (part {i} of {len(parts)})" if len(parts) > 1 else "") + (f" ({int(total / 60)} of {int(full / 60)} min)" if short and len(parts) == 1 else "")
            title = f"STUDY · {block['course']} · CATCH-UP{label}: {focus}"
            notes = (f"Moved here by Phial: you missed this on {missed_at}. Placed in free time {reason}"
                     + (", split across days so it's spaced" if len(parts) > 1 else "")
                     + (", shortened to fit" if short else "") + "." + (f"\n\n{block['notes']}" if block["notes"] else ""))
            made = await calendar_helper("add", body={"calendar": CALENDAR, "title": title, "start": s0, "end": e0,
                                                      "notes": notes, "alert": 10})
            conn.execute("insert or replace into blocks (uid, title, course, start, end, notes) values (?, ?, ?, ?, ?, ?)",
                         (made["id"], title, block["course"], s0, e0, notes))
            conn.execute("insert into moves (from_uid, kind, to_uid, to_local, note, at) values (?, ?, ?, ?, ?, ?)",
                         (uid, kind, made["id"], made["local"], note, now))
            made_ids.append(made["id"])
        conn.commit()
        return {"kind": kind, "note": note, "to": made_ids, "parts": parts}
    return {"kind": "none", "note": "No free time or related block left before the final, so it stays in your reviews "
                                    "and the tutor brings it up."}


async def combine(block, b, reason, focus, missed_at, events, busy, now, dry, practice=False) -> dict:
    """Join a missed block to a later one of the same course: lengthen it if there's room after, and add the task.
    practice: fold it into a practice block as questions instead, with no extra time."""
    conn = db()
    local = next((e["local"] for e in events  # Calendar's scripting and EventKit name events differently: match by what they are
                  if e["calendar"] == CALENDAR and e["title"] == b["title"] and abs(e["start"] - b["start"]) < 60), None)
    if not local:
        return None
    others = [(s0, e0) for s0, e0 in busy if not (abs(s0 - b["start"]) < 60 and abs(e0 - b["end"]) < 60)]
    extra = 0 if practice else next((n for n in (60 * 60, 45 * 60, 30 * 60) if b["end"] + n <= study_close(b["start"])  # never past study hours
                  and not any(s0 - 600 < b["end"] + n and e0 + 600 > b["end"] for s0, e0 in others)), 0)
    when = f"{datetime.datetime.fromtimestamp(b['start']):%a %b %d, %-I:%M %p}"
    what = focus_of(b['title'], b['course']).split(':')[0].strip()
    if practice:
        note = (f"Folded into your {when} {block['course']} practice ({what}) as mixed questions, {reason}; "
                f"no extra time, since earlier material is fine to cover in practice.")
    else:
        note = (f"Joined to your {when} {block['course']} block ({what}), {reason}"
                + (f", which is {int(extra / 60)} min longer now." if extra else "; there was no room to lengthen it."))
    if dry:
        return {"kind": "practice" if practice else "combined", "note": note}
    title = f"{b['title']}  [+ {'in practice' if practice else 'catch-up'}: {focus.split(':')[0].strip()}]"
    notes = ((f"Also practise here, as mixed questions (missed {missed_at}, folded in by Phial): {focus}\n\n" if practice
              else f"Catch-up joined by Phial (missed {missed_at}): {focus}\n\n") + (b["notes"] or ""))
    await calendar_helper("update", body={"local": local, "title": title, "notes": notes, "end": b["end"] + extra})
    conn.execute("update blocks set title = ?, notes = ?, end = ? where uid = ?", (title, notes, b["end"] + extra, b["uid"]))
    conn.execute("insert into moves (from_uid, kind, to_uid, to_local, prev, note, at) values (?, ?, ?, ?, ?, ?, ?)",
                 (block["uid"], "combined", b["uid"], local,  # undone the same way as a join
                  json.dumps({"title": b["title"], "notes": b["notes"], "end": b["end"]}), note, now))
    conn.commit()
    return {"kind": "practice" if practice else "combined", "note": note, "to": [b["uid"]]}


async def undo_move(uid: str) -> dict:
    conn = db()
    moves = conn.execute("select * from moves where from_uid = ? and undone is null order by id desc", (uid,)).fetchall()
    for move in moves:
        if move["kind"] == "combined":
            prev = json.loads(move["prev"])
            with contextlib.suppress(RuntimeError):  # the joined block may have been moved or deleted since
                await calendar_helper("update", body={"local": move["to_local"], **prev})
            conn.execute("update blocks set title = ?, notes = ?, end = ? where uid = ?",
                         (prev["title"], prev["notes"], prev["end"], move["to_uid"]))
        else:
            try:
                await calendar_helper("delete", body={"local": move["to_local"]})
            except RuntimeError:
                pass  # already deleted in Calendar
            conn.execute("delete from blocks where uid = ?", (move["to_uid"],))
        conn.execute("update moves set undone = ? where id = ?", (time.time(), move["id"]))
    conn.commit()
    return {"ok": bool(moves)}


# ---------- reworking the plan: say what changed, Phial rebuilds every study block from now to the last final ----------
# The model sees the student's message, every final (date, format, coverage), the last few days' blocks and ticks, the
# blocks still to come and all busy time on every calendar. It proposes the whole plan from now on: blocks to keep
# (moved or retitled if need be), blocks to drop and new ones, plus corrected ticks for past blocks. Phial checks the
# proposal against the calendar (free time, finals, the day's limit) and asks again once if it breaks a rule. Nothing
# is written until the student presses Apply, and an applied rework can be undone in one step.
REWORK_RULES = """You rebuild a university student's finals study calendar after their plans changed. Reply with one
JSON object and nothing else (no prose, no code fence).

What to do:
- Treat the student's message as the truth about what they did and what changed. Correct the ticks of past blocks to
  match it ("done", "missed", or null for not ticked): a block they say they did is done; one they didn't do is missed.
- Then plan every study block from now until the last final so that everything that still matters gets covered before
  each final: what was missed, what's left of each course's coverage, timed practice papers, marking and redoing
  misses, and a light review before each final. Don't repeat what they've already done well; earlier or lighter
  material can be folded into a practice block rather than given its own.
- Keep the existing future blocks that still make sense (put their uid in "keep"; you may change their times, title or
  notes) and drop the ones that no longer do (leave them out). Add new blocks where needed ("keep": "").
- Never lose material: drop a block only if what it covers is done or is covered by another block in your plan. If
  time is short, merge it into another block of the same course and say so in that block's title and notes. Check
  each course's rules for what the final weighs (homework, in-class exercises, past papers) and make sure each part
  has time in proportion to its weight.
- Follow the learning research: spread a course across days (spacing), mix courses within a day (no more than two
  blocks of one course in a day unless its final is the next day), practise with real past papers and timed mocks as
  a final gets close, mark and redo a mock soon after it, nothing new the day before a final (only review), on the
  day of a final at most a short light review before it, and no late nights before a final.
- Rules you must keep: blocks only in the free time listed (keep 10 minutes clear of anything else), within study
  hours, no more than the day's limit of study, each block 30 to 180 minutes (a timed mock may match the final's
  length), every block of a course ends at least an hour before that course's final starts, and nothing starts
  before the earliest start time given.
- Titles look like the existing ones: "STUDY · <COURSE CODE> · <KIND IN CAPITALS>: <the specific task>" (kinds such as
  LEARN, PRACTISE, TIMED MOCK, MARK + REDO, REVIEW, LIGHT). Notes say exactly what to do and with which files, reusing
  the wording of the existing blocks' notes where it still applies. Keep notes under 500 characters.

JSON shape:
{"summary": "2-4 short sentences to the student (you, your) on what changed and why",
 "status": [{"uid": "<past block uid>", "status": "done" | "missed" | null}],
 "blocks": [{"keep": "<uid of an existing future block, or empty>", "course": "<course code>",
             "start": "YYYY-MM-DD HH:MM", "end": "YYYY-MM-DD HH:MM", "title": "...", "notes": "..."}]}
"status" lists only past blocks whose tick should change. "blocks" is the complete list of study blocks from now on."""
REWORKS: dict[str, dict] = {}
SAVED = ROOT / "data" / "reworks"   # a ready proposal survives a restart of the server


def saved_job(rid: str) -> dict | None:
    if rid not in REWORKS and re.fullmatch(r"[0-9a-f]{12}", rid) and (SAVED / f"{rid}.json").exists():
        REWORKS[rid] = json.loads((SAVED / f"{rid}.json").read_text())
    return REWORKS.get(rid)


def save_job(job: dict):
    SAVED.mkdir(parents=True, exist_ok=True)
    (SAVED / f"{job['id']}.json").write_text(json.dumps({k: v for k, v in job.items() if k != "task"}))


def _when(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).strftime("%a %b %d %H:%M")


async def plan_world() -> dict:
    """Everything a rework needs: finals, busy time, and the plan's blocks around now."""
    now = time.time()
    exams = {c: e for c in COURSES if (e := course_rules(c)[1]) and e.timestamp() > now}
    finals = {c: (e.timestamp(), e.timestamp() + exam_minutes(c) * 60) for c, e in exams.items()}
    until = max((e for _, e in finals.values()), default=now + 14 * 86400)
    events = await calendar_helper("events", str(int(now - 3 * 86400)), str(int(until + 86400)))
    busy = sorted((e["start"], e["end"], e["title"]) for e in events
                  if not e["allDay"] and not e["free"] and e["calendar"] not in IGNORE_CALENDARS and e["end"] > now
                  and (e["calendar"] != CALENDAR or not e["title"].startswith("STUDY")))
    busy += [(s, e, f"{c} FINAL") for c, (s, e) in finals.items()]
    conn = db()
    study = [dict(r) for r in conn.execute("select * from blocks where course != '' and title like 'STUDY%' "
                                           "and end > ? order by start", (now - 3 * 86400,))]
    past = [b for b in study if b["start"] < now]          # one under way counts as past: it stays where it is
    ahead = [b for b in study if b["start"] >= now]
    busy += [(b["start"], b["end"], "study block under way") for b in past if b["end"] > now]
    return {"now": now, "finals": finals, "until": until, "events": events, "busy": sorted(busy),
            "past": past, "ahead": ahead}


def rework_brief(w: dict, text: str) -> str:
    now = w["now"]
    lines = [f"Now: {_when(now)} ({datetime.datetime.fromtimestamp(now):%Y-%m-%d %H:%M}). Earliest start for a new "
             f"block: {datetime.datetime.fromtimestamp(now + 1800):%Y-%m-%d %H:%M}.",
             f"Study hours: {STUDY_HOURS[0]:02d}:00 to {STUDY_HOURS[1] % 24:02d}:00, unless the student's message says "
             f"otherwise. Day's limit: {DAY_CAP} hours of study.", "", "# What the student says changed", text.strip(), "",
             "# Finals"]
    for c, (s, e) in sorted(w["finals"].items(), key=lambda x: x[1]):
        r = review(c)
        lines.append(f"## {c}: final {_when(s)} to {datetime.datetime.fromtimestamp(e):%H:%M}")
        lines.append(course_rules(c)[0].strip()[:1800])
        if r["due"]:
            lines.append("Quiz topics due for review: " + ", ".join(i["topic"] for i in r["due"][:12]))
        lines.append("")
    lines.append("# Past study blocks (last 3 days) and their ticks")
    for b in w["past"]:
        lines.append(f"- uid {b['uid']} | {_when(b['start'])}-{datetime.datetime.fromtimestamp(b['end']):%H:%M} | "
                     f"{b['status'] or 'not ticked'} | {b['title'][:200]}")
    lines += ["", "# Future study blocks now in the calendar"]
    for b in w["ahead"]:
        lines.append(f"- uid {b['uid']} | {_when(b['start'])}-{datetime.datetime.fromtimestamp(b['end']):%H:%M} | "
                     f"{b['title'][:220]}\n  notes: {(b['notes'] or '').replace(chr(10), ' ')[:350]}")
    lines += ["", "# Busy (no study here): other calendars, classes, shifts, finals"]
    for s, e, t in w["busy"]:
        lines.append(f"- {_when(s)}-{datetime.datetime.fromtimestamp(e):%a %H:%M} {t[:50]}")
    return "\n".join(lines)


def _parse_plan(raw: str) -> dict:
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("the answer had no plan in it")
    plan = json.loads(raw[start:end + 1])
    for b in plan.get("blocks", []):
        b["s"] = datetime.datetime.strptime(b["start"].strip(), "%Y-%m-%d %H:%M").timestamp()
        b["e"] = datetime.datetime.strptime(b["end"].strip(), "%Y-%m-%d %H:%M").timestamp()
    plan["blocks"].sort(key=lambda b: b["s"])
    return plan


def check_plan(plan: dict, w: dict) -> tuple[list[str], list[str]]:
    """(rules broken, softer worries) for a proposed plan."""
    hard, soft = [], []
    ahead = {b["uid"] for b in w["ahead"]}
    past = {b["uid"] for b in w["past"]}
    load: dict[str, float] = {}
    kept = set()
    for b in plan["blocks"]:
        name = f"{b['start']} {b['title'][:60]}"
        if b["course"] not in COURSES:
            hard.append(f"{name}: unknown course {b['course']}")
        if b["e"] <= b["s"]:
            hard.append(f"{name}: ends before it starts")
        if b["s"] < w["now"] + 900:
            hard.append(f"{name}: starts in the past or right now")
        if b.get("keep"):
            if b["keep"] not in ahead:
                hard.append(f"{name}: keep {b['keep']} isn't a future block")
            elif b["keep"] in kept:
                hard.append(f"{name}: block {b['keep']} kept twice")
            kept.add(b["keep"])
        if b["course"] in w["finals"] and b["e"] > w["finals"][b["course"]][0] - 3600:
            hard.append(f"{name}: ends less than an hour before (or after) the {b['course']} final")
        for s, e, t in w["busy"]:
            if s - 600 < b["e"] and e + 600 > b["s"]:
                hard.append(f"{name}: overlaps (or is within 10 min of) busy time {_when(s)} {t[:40]}")
                break
        day = datetime.datetime.fromtimestamp(b["s"] - 5 * 3600).date().isoformat()   # after midnight counts as the night before
        load[day] = load.get(day, 0) + b["e"] - b["s"]
        hour = datetime.datetime.fromtimestamp(b["s"]).hour
        end_dt = datetime.datetime.fromtimestamp(b["e"])
        if hour < STUDY_HOURS[0] or end_dt.hour + end_dt.minute / 60 > STUDY_HOURS[1] or end_dt.date() > datetime.datetime.fromtimestamp(b["s"]).date():
            soft.append(f"{name}: outside study hours")
        if not 30 * 60 <= b["e"] - b["s"] <= 4 * 3600:
            soft.append(f"{name}: {int((b['e'] - b['s']) / 60)} min long")
    for a, b in zip(plan["blocks"], plan["blocks"][1:]):
        if b["s"] < a["e"] + 600:
            hard.append(f"{b['start']} {b['title'][:50]}: overlaps or is within 10 min of {a['start']} {a['title'][:50]}")
    for day, sec in load.items():
        if sec > DAY_CAP * 3600 + 60:
            hard.append(f"{day}: {sec / 3600:.1f} h of study, over the {DAY_CAP} h limit")
    for s in plan.get("status", []):
        if s.get("uid") not in past:
            hard.append(f"status for {s.get('uid')}: not one of the past blocks")
    return hard, soft


async def ask_model(system: str, message: str) -> str:
    opts = ClaudeAgentOptions(cwd=str(ROOT), setting_sources=[], env=AGENT_ENV, system_prompt=system, tools=[],
                              allowed_tools=[], strict_mcp_config=True, max_turns=1, model=MODEL, effort=EFFORT,
                              max_buffer_size=64 * 2**20)
    text = ""
    async with ClaudeSDKClient(opts) as client:
        await client.query(message)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                text += "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    return text


async def run_rework(job: dict):
    try:
        job["stage"] = "Reading your calendar"
        w = await plan_world()
        brief = rework_brief(w, job["text"])
        job["stage"] = "Planning (this takes a minute or two)"
        raw = await ask_model(REWORK_RULES, brief)
        plan = _parse_plan(raw)
        hard, soft = check_plan(plan, w)
        if hard:
            job["stage"] = "Fixing a few clashes"
            raw = await ask_model(REWORK_RULES, brief + "\n\n# Your previous plan\n" + raw + "\n\n# It breaks these rules: "
                                  "fix them and send the whole plan again\n" + "\n".join("- " + h for h in hard[:40]))
            plan = _parse_plan(raw)
            hard, soft = check_plan(plan, w)
        before = {b["uid"]: b for b in w["ahead"]}
        changes = []
        for b in plan["blocks"]:
            old = before.get(b.get("keep") or "")
            kind = "new" if not old else ("same" if abs(old["start"] - b["s"]) < 60 and abs(old["end"] - b["e"]) < 60
                                          and old["title"] == b["title"] else "changed")
            changes.append({**b, "kind": kind, "was": {"start": old["start"], "end": old["end"], "title": old["title"]} if old else None})
        dropped = [b for u, b in before.items() if u not in {x.get("keep") for x in plan["blocks"]}]
        past = {b["uid"]: b for b in w["past"]}
        ticks = [{"uid": s["uid"], "status": s.get("status"), "title": past[s["uid"]]["title"],
                  "start": past[s["uid"]]["start"], "was": past[s["uid"]]["status"]}
                 for s in plan.get("status", []) if s.get("uid") in past and s.get("status") != past[s["uid"]]["status"]]
        job.update(status="ready", stage="", summary=plan.get("summary", ""), blocks=changes, dropped=dropped,
                   ticks=ticks, problems=hard, worries=soft)
        save_job(job)
    except Exception as error:
        job.update(status="error", error=str(error)[:500])


async def apply_rework(job: dict) -> dict:
    """Write a proposal to the calendar, keeping what's needed to undo it."""
    conn = db()
    now = time.time()
    events = await calendar_helper("events", str(int(now - 3 * 86400)), str(int(max([b["e"] for b in job["blocks"]] + [now]) + 86400)))
    rows = {r["uid"]: dict(r) for r in conn.execute("select * from blocks")}
    def local_of(row):
        return next((e["local"] for e in events if e["calendar"] == CALENDAR and e["title"] == row["title"]
                     and abs(e["start"] - row["start"]) < 60), None)
    undo = {"ticks": [], "added": [], "deleted": [], "updated": [], "moves": [], "markers": []}
    failed = []
    for t in job["ticks"]:
        undo["ticks"].append([t["uid"], rows.get(t["uid"], {}).get("status")])
        conn.execute("update blocks set status = ?, marked = ? where uid = ?", (t["status"], now, t["uid"]))
    for b in job["dropped"]:
        row = rows.get(b["uid"])
        local = row and local_of(row)
        if not local:
            failed.append(f"couldn't find {b['title'][:50]} in Calendar"); continue
        await calendar_helper("delete", body={"local": local})
        conn.execute("delete from blocks where uid = ?", (b["uid"],))
        undo["deleted"].append({k: row[k] for k in ("title", "start", "end", "notes", "course")})
    for b in job["blocks"]:
        if b["kind"] == "same":
            continue
        notes = b.get("notes", "")
        if b["kind"] == "changed":
            row = rows.get(b["keep"])
            local = row and local_of(row)
            if not local:
                failed.append(f"couldn't find {row['title'][:50] if row else b['keep']} in Calendar"); continue
            await calendar_helper("update", body={"local": local, "title": b["title"], "notes": notes, "start": b["s"], "end": b["e"]})
            conn.execute("update blocks set title = ?, notes = ?, start = ?, end = ? where uid = ?",
                         (b["title"], notes, b["s"], b["e"], b["keep"]))
            undo["updated"].append({"local": local, "title": row["title"], "notes": row["notes"] or "",
                                    "start": row["start"], "end": row["end"]})
        else:
            made = await calendar_helper("add", body={"calendar": CALENDAR, "title": b["title"], "start": b["s"],
                                                      "end": b["e"], "notes": notes, "alert": 10})
            conn.execute("insert or replace into blocks (uid, title, course, start, end, notes) values (?, ?, ?, ?, ?, ?)",
                         (made["id"], b["title"], b["course"], b["s"], b["e"], notes))
            undo["added"].append(made["local"])
    # the rework has placed every missed block, so none waits to be moved; earlier single moves are folded into it
    for m in conn.execute("select id from moves where undone is null").fetchall():
        undo["moves"].append(m["id"])
    conn.execute("update moves set undone = ? where undone is null", (now,))
    for r in conn.execute("select uid from blocks where status = 'missed' and course != '' and end < ?", (now,)).fetchall():
        cur = conn.execute("insert into moves (from_uid, kind, note, at) values (?, 'rework', ?, ?)",
                           (r["uid"], "Covered by your reworked plan.", now))
        undo["markers"].append(cur.lastrowid)
    cur = conn.execute("insert into reworks (text, summary, undo, at) values (?, ?, ?, ?)",
                       (job["text"], job.get("summary", ""), json.dumps(undo), now))
    conn.commit()
    plan_state["task"] = asyncio.create_task(sync_plan())
    return {"ok": True, "id": cur.lastrowid, "failed": failed}


async def undo_rework(rid: int) -> dict:
    conn = db()
    row = conn.execute("select * from reworks where id = ? and undone is null", (rid,)).fetchone()
    if not row:
        return {"ok": False}
    u = json.loads(row["undo"])
    for local in u["added"]:
        with contextlib.suppress(RuntimeError):
            await calendar_helper("delete", body={"local": local})
    for x in u["updated"]:
        with contextlib.suppress(RuntimeError):
            await calendar_helper("update", body=x)
    for x in u["deleted"]:
        await calendar_helper("add", body={"calendar": CALENDAR, "title": x["title"], "start": x["start"],
                                           "end": x["end"], "notes": x["notes"] or "", "alert": 10})
    for uid, status in u["ticks"]:
        conn.execute("update blocks set status = ? where uid = ?", (status, uid))
    if u["markers"]:
        conn.execute(f"delete from moves where id in ({','.join('?' * len(u['markers']))})", u["markers"])
    if u["moves"]:
        conn.execute(f"update moves set undone = null where id in ({','.join('?' * len(u['moves']))})", u["moves"])
    conn.execute("update reworks set undone = ? where id = ?", (time.time(), rid))
    conn.commit()
    await sync_plan()
    return {"ok": True}


async def plan_rework(request: Request):
    body = await request.json()
    if not (body.get("text") or "").strip():
        return JSONResponse({"error": "Say what changed first."}, status_code=400)
    job = {"id": uuid.uuid4().hex[:12], "text": body["text"], "status": "working", "stage": "Starting"}
    REWORKS[job["id"]] = job
    job["task"] = asyncio.create_task(run_rework(job))
    return JSONResponse({"id": job["id"]})


async def plan_rework_get(request: Request):
    job = saved_job(request.path_params["id"])
    if not job:
        return JSONResponse({"status": "error", "error": "That proposal has expired: ask again."}, status_code=404)
    return JSONResponse({k: v for k, v in job.items() if k != "task"})


async def plan_rework_apply(request: Request):
    job = saved_job(request.path_params["id"])
    if not job or job.get("status") != "ready":
        return JSONResponse({"ok": False, "error": "Nothing ready to apply."}, status_code=400)
    try:
        out = await apply_rework(job)
    except Exception as error:
        return JSONResponse({"ok": False, "error": str(error)[:300]}, status_code=500)
    job["status"] = "applied"
    save_job(job)
    return JSONResponse(out)


async def plan_rework_undo(request: Request):
    return JSONResponse(await undo_rework(int(request.path_params["id"])))


# ---------- editing a block by hand: move, resize, rename, delete or add, straight into Calendar ----------
async def _local(row) -> str | None:
    events = await calendar_helper("events", str(int(row["start"] - 120)), str(int(row["end"] + 120)))
    return next((e["local"] for e in events if e["calendar"] == CALENDAR and e["title"] == row["title"]
                 and abs(e["start"] - row["start"]) < 60), None)


async def plan_edit(request: Request):
    body = await request.json()
    conn = db()
    row = conn.execute("select * from blocks where uid = ?", (body.get("uid"),)).fetchone()
    if not row and body.get("was"):  # a block just added gets Calendar's own id when the plan is next read
        row = conn.execute("select * from blocks where title = ? and abs(start - ?) < 60",
                           (body["was"].get("title"), body["was"].get("start", 0))).fetchone()
    if not row:
        return JSONResponse({"ok": False, "error": "No such block: try Sync."}, status_code=404)
    prev = {"uid": row["uid"], "title": row["title"], "notes": row["notes"] or "", "start": row["start"], "end": row["end"]}
    try:
        local = await _local(row)
        if not local:
            return JSONResponse({"ok": False, "error": "Couldn't find it in Calendar: try Sync."}, status_code=404)
        if body.get("delete"):
            await calendar_helper("delete", body={"local": local})
            conn.execute("delete from blocks where uid = ?", (row["uid"],))
        else:
            new = {k: body[k] for k in ("title", "notes", "start", "end") if k in body}
            if new.get("end", row["end"]) <= new.get("start", row["start"]):
                return JSONResponse({"ok": False, "error": "A block has to end after it starts."}, status_code=400)
            await calendar_helper("update", body={"local": local, **new})
            conn.execute(f"update blocks set {', '.join(k + ' = ?' for k in new)} where uid = ?", [*new.values(), row["uid"]])
    except RuntimeError as error:
        return JSONResponse({"ok": False, "error": str(error)}, status_code=500)
    conn.commit()
    return JSONResponse({"ok": True, "prev": {**prev, "course": row["course"]}})


async def plan_add(request: Request):
    body = await request.json()
    course = body.get("course") if body.get("course") in COURSES else ""
    title = body.get("title") or (f"STUDY · {course} · " + (body.get("task") or "Study").strip() if course else "STUDY · " + (body.get("task") or "Study"))
    start, end = float(body["start"]), float(body["end"])
    if end <= start:
        return JSONResponse({"ok": False, "error": "A block has to end after it starts."}, status_code=400)
    try:
        made = await calendar_helper("add", body={"calendar": CALENDAR, "title": title, "start": start, "end": end,
                                                  "notes": body.get("notes", ""), "alert": 10})
    except RuntimeError as error:
        return JSONResponse({"ok": False, "error": str(error)}, status_code=500)
    conn = db()
    conn.execute("insert or replace into blocks (uid, title, course, start, end, notes) values (?, ?, ?, ?, ?, ?)",
                 (made["id"], title, block_course(title), start, end, body.get("notes", "")))
    conn.commit()
    plan_state["task"] = asyncio.create_task(sync_plan())
    return JSONResponse({"ok": True, "uid": made["id"], "title": title})


# ---------- the path: one research-backed order for the day, shared by Home, the plan, courses and chats ----------
# design/research.md has the evidence. A course's phase comes from the days left to its final; each calendar block
# gets the study method that fits its kind of work and that phase; the day opens with a short retrieval warm-up and
# closes with a free-recall blurt. Chats started from a step stay linked to its block.
METHODS = {
    "pretest_teach": ("Pretest, then Teach me",
                      "Three quick questions before any explanation (pretesting, g = 0.54), then one worked example "
                      "that fades into your own attempt (worked examples, Salden et al. 2010).",
                      "Pretest me on this block's topic, then teach me it: worked example, then faded, then on my own"),
    "mixed": ("Mixed practice",
              "Questions from across the block, unlabelled, so you pick the method yourself (interleaving: 38% to 61%, "
              "Rohrer et al. 2019). Attempt first, hints only when stuck (Bastani et al. 2025).",
              "Mixed practice on this block: one question at a time, real exam-style questions, I try first"),
    "mock": ("Mock exam",
             "A timed paper in the final's format, graded only at the end: practice testing is the strongest "
             "technique there is (Dunlosky et al. 2013; Adesope et al. 2017).",
             "Mock exam for this block, timed, graded at the end"),
    "redo": ("Review misses",
             "Redo what you got wrong from a blank page until it's right, and again on later days (successive "
             "relearning: about a letter grade, Rawson et al. 2013).",
             "Review: my due topics and this block's misses, one at a time until each is right"),
    "blurt": ("Watch, then blurt",
              "Right after new material, write all you remember with notes closed, then check it "
              "(free recall is practice testing; rereading barely helps, Dunlosky et al. 2013).",
              "Blurt: what this block covered"),
    "review": ("Review due",
               "Only what's due, by retrieval: misses and topics not yet secure, brought back on separate days "
               "(successive relearning, Rawson et al. 2013). On exam day it's all you do, then sleep (Okano et al. 2019).",
               "Review: my due topics"),
}
PHASES = [  # (most days left, name, what the phase is for)
    (0, "Exam day", "review only: what's due, then rest"),
    (2, "Exam-ready", "mock exams and misses; nothing new"),
    (7, "Practise", "mixed practice and reviews across the whole course"),
    (10 ** 6, "Learn", "pretest and worked examples for what's left, with reviews of what you've learned"),
]


def phase(course: str, on: datetime.datetime | None = None) -> dict:
    """Where a course stands on a day (today by default), from the days left to its final."""
    _, exam = course_rules(course)
    on = on or datetime.datetime.now()
    if not exam or exam < on:
        return {"name": "Done", "why": "this final is written", "days": None}
    days = (exam.date() - on.date()).days
    name, why = next((n, w) for most, n, w in PHASES if days <= most)
    return {"name": name, "why": why, "days": days}


def block_method(title: str, course: str, start: float | None = None) -> str:
    """The method for a block: from its heading (the words before the first colon), else from the course's phase
    on the block's day."""
    on = datetime.datetime.fromtimestamp(start) if start else None
    ph = phase(course, on)["name"] if course else "Learn"
    if ph == "Exam day": return "review"          # on the day: only what's due, then rest
    rest = re.sub(r"^STUDY\s*·\s*", "", title, flags=re.I)
    rest = rest.split("·", 1)[1] if "·" in rest else rest
    rest = re.sub(r"^\s*CATCH-UP[^:]*:\s*", "", rest, flags=re.I)  # a catch-up keeps the method of what it replaces
    head = rest.split(":", 1)[0].upper()
    if any(k in head for k in ("MARK", "REDO", "MISSES")): return "redo"
    if any(k in head for k in ("TIMED", "MOCK", "PRACTICE FINAL", "PRACTICE MIDTERM", "PAST FINAL", "SAMPLE FINAL")):
        return "mock"
    if any(k in head for k in ("LEARN", "NOTES", "TOPICS", "RESTART")): return "pretest_teach"
    if any(k in head for k in ("LECTURES", "WATCH", "RECORDED")): return "blurt"
    if any(k in head for k in ("PRACTI", "PROBLEM", "EXERCISE", "MIXED", "SWEEP", "HOMEWORK", "EOC", "QUESTION",
                               " SET", "THEORY", "CASE")):
        return "mixed"
    if any(k in head for k in ("REVIEW", "FINAL PREP", "FINAL PASS", "LIGHT", "SHEET")): return "review"
    return {"Learn": "pretest_teach", "Practise": "mixed", "Exam-ready": "mixed"}.get(ph, "review")


def path_for(day: datetime.date) -> list[dict]:
    start = datetime.datetime.combine(day, datetime.time())
    conn = db()
    rows = conn.execute("select * from blocks where start >= ? and start < ? order by start",
                        (start.timestamp(), start.timestamp() + 86400)).fetchall()
    chats = {}
    for c in conn.execute("select id, block_uid, title from chats where block_uid is not null order by updated desc"):
        chats.setdefault(c["block_uid"], []).append({"id": c["id"], "title": c["title"]})
    ticks = {r["key"]: r["status"] for r in conn.execute("select key, status from ticks")}
    steps = []
    # warm-up: the course with the most due, soonest final first; ticks itself once 3 answers are recorded today
    due = sorted(((len(review(c)["due"]), phase(c)["days"] if phase(c)["days"] is not None else 999, c) for c in COURSES),
                 key=lambda x: (-x[0], x[1]))
    first = next((r["course"] for r in rows if r["course"]), None)
    warm = next((c for n, _, c in due if n), first) or next(iter(COURSES), "")
    key = f"warmup:{day.isoformat()}"
    answered = conn.execute("select count(*) from quiz where at >= ? and at < ?",
                            (start.timestamp(), start.timestamp() + 86400)).fetchone()[0]
    when = (rows[0]["start"] - 900) if rows else start.timestamp() + 9 * 3600
    steps.append({"key": key, "kind": "warmup", "course": warm, "start": when, "end": when + 600,
                  "task": "Warm-up: 10 minutes of retrieval on what's due before anything new",
                  "method": "review", "status": ticks.get(key) or ("done" if answered >= 3 else None)})
    for r in rows:
        steps.append({"key": r["uid"], "kind": "block", "course": r["course"], "start": r["start"], "end": r["end"],
                      "task": r["title"], "notes": r["notes"], "method": block_method(r["title"], r["course"], r["start"]),
                      "status": r["status"], "chats": chats.get(r["uid"], [])})
    key = f"close:{day.isoformat()}"
    when = max([r["end"] for r in rows] or [start.timestamp() + 21 * 3600])
    steps.append({"key": key, "kind": "close", "course": rows[-1]["course"] if rows else warm, "start": when,
                  "end": when + 300, "task": "Close the day: two minutes blurting what you studied today, then sleep",
                  "method": "blurt", "status": ticks.get(key)})
    for i, st in enumerate(steps):
        label, why, send = METHODS[st["method"]]
        st.update(n=i + 1, label=label, why=why, send=send)
    now = time.time()
    open_steps = [st for st in steps if not st["status"]]
    current = next((st for st in open_steps if st["end"] > now), open_steps[0] if open_steps else None)
    if current:
        current["current"] = True
    return steps


def step_prompt(block_uid: str | None) -> str:
    if not block_uid:
        return ""
    r = db().execute("select * from blocks where uid = ?", (block_uid,)).fetchone()
    if not r:
        return ""
    label, why, _ = METHODS[block_method(r["title"], r["course"], r["start"])]
    ph = phase(r["course"], datetime.datetime.fromtimestamp(r["start"])) if r["course"] else {"name": "", "why": ""}
    t0, t1 = datetime.datetime.fromtimestamp(r["start"]), datetime.datetime.fromtimestamp(r["end"])
    done = re.search(r"DONE:\s*(.+)$", r["title"].split("  [+ ")[0])
    return (f"\n# This chat is a step on {NAME}'s study path\n"
            f"Plan block {t0:%a %b %d %H:%M}-{t1:%H:%M} ({int((r['end'] - r['start']) / 60)} min): {r['title']}\n"
            + (f"Notes: {r['notes']}\n" if r["notes"] else "")
            + f"Phase: {ph['name']} ({ph['why']}).\nMethod for this step: {label}. Why: {why}\n"
            f"Run the block with that method, using the files the block names. "
            + (f"Its finish line: {done.group(1)}. " if done else "")
            + "When they reach the finish line, say so in one line and tell them to tick the block done "
              "(the ✓ Done button above the chat); if time runs out first, say what's left so they can tick it missed "
              "and it comes back in their reviews.\n")


# ---------- the prompt, in layers: rules, then the course, then where the student stands ----------
def rules_text(course: str) -> str:
    """rules/<course>.md: the final's date (an `exam:` line), format and traps. See rules/examples/."""
    path = RULES / f"{course}.md"
    return path.read_text() if path.exists() else f"# {course}\n(No rules/{course}.md yet: ask about the final's format.)\n"


def course_rules(course: str) -> tuple[str, datetime.datetime | None]:
    text = rules_text(course)
    found = re.search(r"^exam: (\S+ \S+)$", text, re.M)
    exam = datetime.datetime.fromisoformat(found.group(1)) if found else None
    return re.sub(r"^exam: .*\n", "", text, flags=re.M), exam


def prompt(course: str) -> str:
    rules, exam = course_rules(course)
    now = datetime.datetime.now()
    when = f"Today is {now:%A %b %d, %Y, %H:%M}." + (
        f" The {course} final is in {(exam - now).days} days and {(exam - now).seconds // 3600} hours." if exam and exam > now else "")
    r, cal = review(course), calibration(course)
    def line(i):
        bits = [f"{i['wrong']} wrong, {i['right']} right", f"right on {i['streak']} of {SECURE_DAYS} days"]
        if i.get("confident_miss"): bits.append("CONFIDENT MISS: they were sure and wrong; fix the misconception")
        if i.get("note"): bits.append("last mistake: " + i["note"])
        return f"- {i['topic']} ({'; '.join(bits)})"
    due = "\n".join(line(i) for i in r["due"]) or "- nothing due"
    later = "\n".join(f"- {i['topic']} (next {i['due'][:10]})" for i in r["later"]) or "- none"
    secure = ", ".join(i["topic"] for i in r["secure"]) or "none yet"
    cal_text = "; ".join(f"{k}: {v['right']}/{v['n']} right" for k, v in cal.items()) or "no confidence ratings yet"
    who = f"The student is {NAME}" + (f" ({ABOUT})" if ABOUT else "") + "."
    return (f"{(RULES / 'tutor.md').read_text()}\n\n# This chat: {course}\n{who} {when}\n\n{rules}\n"
            f"Files: the originals are in `{COURSES_ROOT / COURSES[course]}`; their text copies and catalog in "
            f"`{LIBRARY / course}` (start with CATALOG.md). `{LIBRARY / '_shared'}` has notes that cover "
            f"every course.\n\n# {NAME}'s review schedule in {course}\nDue now (review these first):\n{due}\n"
            f"Coming back later (don't drill yet unless asked):\n{later}\nSecure: {secure}\n"
            f"Calibration (right when sure/unsure/guessing): {cal_text}\n" + plan_lines(course))


def options(course: str, resume: str | None, block_uid: str | None = None) -> ClaudeAgentOptions:
    check, hook = guard_for(course)
    return ClaudeAgentOptions(
        cwd=str(ROOT), setting_sources=[], env=AGENT_ENV,
        system_prompt={"type": "preset", "preset": "claude_code", "append": prompt(course) + step_prompt(block_uid)},
        tools=["Read", "Grep", "Glob"], allowed_tools=["mcp__study__record_quiz"],
        mcp_servers={"study": quiz_server(course)}, strict_mcp_config=True,
        permission_mode="default", can_use_tool=check, hooks={"PreToolUse": [HookMatcher(hooks=[hook])]},
        include_partial_messages=True, max_buffer_size=64 * 2**20, max_turns=30,
        thinking={"type": "adaptive", "display": "summarized"}, model=MODEL, effort=EFFORT, resume=resume)


# ---------- answers: each runs as a task of its own with a replayable event log  ----------
class Run:
    def __init__(self, turn_id: str):
        self.turn_id, self.events, self.changed, self.finished = turn_id, [], asyncio.Event(), False

    def add(self, event: dict):
        self.events.append(event)
        self.changed.set()

    async def follow(self):
        sent = 0
        while True:
            while sent < len(self.events):
                yield self.events[sent]
                sent += 1
            if self.finished:
                return
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 15)
            except asyncio.TimeoutError:
                yield None  # keepalive


RUNS: dict[str, Run] = {}       # chat id -> the answer being written
AGENTS: dict[str, ClaudeSDKClient] = {}  # chat id -> its connected tutor (one per open chat)


def _step(block: ToolUseBlock) -> dict:
    args = block.input or {}
    if block.name == "Read":
        name = pathlib.Path(args.get("file_path", "")).name.removesuffix(".txt")
        pages = f" (from line {args['offset']})" if args.get("offset") else ""
        return {"label": f"Read {name}{pages}", "kind": "read"}
    if block.name == "Grep":
        return {"label": f"Searched for “{args.get('pattern', '')}”", "kind": "search"}
    if block.name == "Glob":
        return {"label": f"Listed files {args.get('pattern', '')}", "kind": "search"}
    if block.name.endswith("record_quiz"):
        return {"label": f"Recorded: {args.get('topic', '')} ({'right' if args.get('correct') else 'missed'})",
                "kind": "quiz"}
    return {"label": block.name, "kind": "other"}


async def answer(chat: dict, run: Run, question: str):
    started, steps, status = time.monotonic(), 0, "done"
    try:
        client = AGENTS.get(chat["id"])
        if client is None:
            client = ClaudeSDKClient(options(chat["course"], chat["session_id"], chat.get("block_uid")))
            try:
                await client.connect()
            except Exception:  # a session that can't be resumed: start fresh, the history still shows
                client = ClaudeSDKClient(options(chat["course"], None, chat.get("block_uid")))
                await client.connect()
            AGENTS[chat["id"]] = client
        await client.query(question)
        async for msg in client.receive_response():
            if isinstance(msg, SystemMessage) and msg.subtype == "init" and msg.data.get("session_id"):
                conn = db()
                conn.execute("update chats set session_id = ? where id = ?", (msg.data["session_id"], chat["id"]))
                conn.commit()
            elif isinstance(msg, StreamEvent) and not msg.parent_tool_use_id:
                event = msg.event
                if event.get("type") == "content_block_start" and event.get("content_block", {}).get("type") == "text":
                    run.add({"type": "text_start"})
                elif event.get("type") == "content_block_delta":
                    delta = event.get("delta", {})
                    if delta.get("type") == "text_delta":
                        run.add({"type": "text", "text": delta["text"]})
                    elif delta.get("type") == "thinking_delta":
                        run.add({"type": "thinking", "text": delta.get("thinking", "")})
            elif isinstance(msg, AssistantMessage) and not msg.parent_tool_use_id:
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        steps += 1
                        run.add({"type": "tool", "id": block.id, **_step(block)})
            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock):
                        run.add({"type": "tool_done", "id": block.tool_use_id, "error": bool(block.is_error)})
            elif isinstance(msg, ResultMessage):
                if msg.is_error:
                    status = "error"
                    run.add({"type": "error", "message": msg.result or "The answer failed. Ask again."})
                if msg.session_id:
                    conn = db()
                    conn.execute("update chats set session_id = ? where id = ?", (msg.session_id, chat["id"]))
                    conn.commit()
    except Exception as error:  # e.g. the Max plan's usage limit, or Claude Code not signed in
        status = "error"
        AGENTS.pop(chat["id"], None)
        run.add({"type": "error", "message": f"{type(error).__name__}: {error}"})
    finally:
        run.add({"type": "done", "seconds": round(time.monotonic() - started), "steps": steps, "outcome": status})
        conn = db()
        conn.execute("update turns set events = ?, status = ? where id = ?",
                     (json.dumps(run.events), status, run.turn_id))
        conn.execute("update chats set updated = ? where id = ?", (time.time(), chat["id"]))
        conn.commit()
        run.finished = True
        run.changed.set()
        RUNS.pop(chat["id"], None)


def _stream(run: Run) -> StreamingResponse:
    async def body():
        async for event in run.follow():
            yield ": keepalive\n\n" if event is None else f"data: {json.dumps(event)}\n\n"
    return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---------- routes ----------
async def page(_):
    return FileResponse(ROOT / "web" / "index.html", headers={"Cache-Control": "no-cache"})  # always the latest after an update


async def courses(_):
    out = []
    for code in COURSES:
        _, exam = course_rules(code)
        catalog = (LIBRARY / code / "CATALOG.md")
        files = catalog.read_text().count("\n| ") - 1 if catalog.exists() else 0
        text = rules_text(code)
        final = re.search(r"^Final: (.+)$", text, re.M)
        prof = re.search(r"^# .*\((Prof\. [^,)]+)", text, re.M)
        conn = db()
        quiz = conn.execute("select count(*), coalesce(sum(correct), 0) from quiz where course = ?", (code,)).fetchone()
        n_chats = conn.execute("select count(*) from chats where course = ?", (code,)).fetchone()[0]
        out.append({"code": code, "name": COURSES[code].removeprefix(code).strip(),
                    "exam": exam.isoformat() if exam else None, "files": files, "review": (rv := review(code)), "weak": rv["due"][:5],
                    "final": final.group(1) if final else "", "prof": prof.group(1) if prof else "",
                    "quizzed": quiz[0], "right": quiz[1], "chats": n_chats, "starters": STARTERS.get(code, []),
                    "pages": study_pages(code)})
    out.sort(key=lambda c: c["exam"] or "9")
    return JSONResponse(out)


def study_pages(code: str | None) -> list[dict]:
    """A course's study pages (or the all-course ones), each with a local link if its file is in the course folder."""
    out = []
    for p in (PAGES.get(code, []) if code else SHARED_PAGES):
        f, local = p.get("file"), None
        if f:
            base = COURSES_ROOT / COURSES[code] if code else COURSES_ROOT
            path = (base / f).resolve()
            if _inside(path, [base.resolve()]) and path.is_file():
                local = f"/files/{code}/{f}" if code else f"/files/_all/{f}"
        out.append({"title": p.get("title", "Study page"), "kind": p.get("kind", ""), "url": p.get("url", ""), "local": local})
    return out


async def pages(_):
    return JSONResponse({"shared": study_pages(None), "courses": {c: study_pages(c) for c in COURSES}})


async def stats(_):
    return JSONResponse({"calibration": calibration(), "name": NAME if NAME != "the student" else "",
                         "music": MUSIC})


async def chats(_):
    rows = db().execute("select id, course, title, updated from chats order by updated desc limit 100").fetchall()
    return JSONResponse([dict(r) for r in rows])


async def chat(request: Request):
    chat_id = request.path_params["id"]
    conn = db()
    found = conn.execute("select * from chats where id = ?", (chat_id,)).fetchone()
    if not found:
        return JSONResponse({"error": "no such chat"}, 404)
    turns = conn.execute("select id, question, events, status from turns where chat_id = ? order by created",
                         (chat_id,)).fetchall()
    return JSONResponse({**dict(found), "live": chat_id in RUNS,
                         "turns": [{**dict(t), "events": json.loads(t["events"] or "[]")} for t in turns]})


async def ask(request: Request):
    body = await request.json()
    question = (body.get("question") or "").strip()
    conn = db()
    if body.get("chat_id"):
        found = conn.execute("select * from chats where id = ?", (body["chat_id"],)).fetchone()
        if not found:
            return JSONResponse({"error": "no such chat"}, 404)
        current = dict(found)
    else:
        if body.get("course") not in COURSES:
            return JSONResponse({"error": "pick a course"}, 400)
        current = {"id": uuid.uuid4().hex[:12], "course": body["course"], "session_id": None,
                   "title": (body.get("title") or question)[:60] or "New chat", "block_uid": body.get("block_uid")}
        conn.execute("insert into chats (id, course, title, session_id, created, updated, block_uid) "
                     "values (?, ?, ?, null, ?, ?, ?)", (current["id"], current["course"], current["title"],
                                                         time.time(), time.time(), current["block_uid"]))
    if not question:
        return JSONResponse({"error": "ask something"}, 400)
    if current["id"] in RUNS:
        return JSONResponse({"error": "still answering the last question"}, 409)
    turn_id = uuid.uuid4().hex[:12]
    conn.execute("insert into turns values (?, ?, ?, '[]', 'streaming', ?)", (turn_id, current["id"], question, time.time()))
    conn.commit()
    run = RUNS[current["id"]] = Run(turn_id)
    run.add({"type": "chat", "chat_id": current["id"], "course": current["course"], "turn_id": turn_id})
    asyncio.create_task(answer(current, run, question))
    return _stream(run)


async def live(request: Request):
    run = RUNS.get(request.path_params["id"])
    return _stream(run) if run else JSONResponse({"live": False})


async def stop(request: Request):
    client = AGENTS.get(request.path_params["id"])
    if client and request.path_params["id"] in RUNS:
        await client.interrupt()
    return JSONResponse({"ok": True})


async def delete_chat(request: Request):
    chat_id = request.path_params["id"]
    client = AGENTS.pop(chat_id, None)
    if client:
        await client.disconnect()
    conn = db()
    conn.execute("delete from turns where chat_id = ?", (chat_id,))
    conn.execute("delete from chats where id = ?", (chat_id,))
    conn.commit()
    return JSONResponse({"ok": True})


async def course_file(request: Request):
    """An original course file, for source links (a PDF opens at its page with #page=N)."""
    course = request.path_params["course"]
    if course not in COURSES and course != "_all":   # _all: a study page in the folder above the courses
        return Response(status_code=404)
    rel = request.path_params["path"]
    folder = (COURSES_ROOT if course == "_all" else ROOT / "notes" / course if rel.startswith("_notes/")
              else COURSES_ROOT / COURSES[course]).resolve()
    path = (folder / rel.removeprefix("_notes/")).resolve()
    if not _inside(path, [folder]) or not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, content_disposition_type="inline")


def _focus_counts(course: str | None, chat_id: str | None) -> dict:
    """Finished focus sessions: in this chat, in this course today, and across all courses today."""
    midnight = datetime.datetime.combine(datetime.date.today(), datetime.time()).timestamp()
    conn, base = db(), "select count(*) from pomodoros where kind = 'focus'"
    return {"chat": conn.execute(base + " and chat_id = ?", (chat_id or "",)).fetchone()[0],
            "course_today": conn.execute(base + " and course = ? and ended >= ?", (course or "", midnight)).fetchone()[0],
            "today": conn.execute(base + " and ended >= ?", (midnight,)).fetchone()[0],
            "minutes_today": round(conn.execute("select coalesce(sum(minutes), 0) from pomodoros where kind = 'focus'"
                                                " and ended >= ?", (midnight,)).fetchone()[0])}


async def focus(request: Request):
    """GET: the seal counts. POST: one finished session (the timer runs in the page; the store keeps the record)."""
    if request.method == "POST":
        body = await request.json()
        if body.get("kind") not in ("focus", "break") or body.get("course") not in COURSES:
            return JSONResponse({"error": "bad session"}, 400)
        conn = db()
        conn.execute("insert into pomodoros (chat_id, course, kind, minutes, started, ended) values (?, ?, ?, ?, ?, ?)",
                     (body.get("chat_id") or "", body["course"], body["kind"], float(body.get("minutes") or 0),
                      float(body.get("started") or time.time()), time.time()))
        conn.commit()
        return JSONResponse(_focus_counts(body["course"], body.get("chat_id")))
    return JSONResponse(_focus_counts(request.query_params.get("course"), request.query_params.get("chat_id")))


async def plan(request: Request):
    q = request.query_params
    sync_soon()
    rows = db().execute("select * from blocks where start < ? and end > ? order by start",
                        (float(q.get("to", 9e12)), float(q.get("from", 0)))).fetchall()
    chats = {}
    for c in db().execute("select id, block_uid, title from chats where block_uid is not null order by updated desc"):
        chats.setdefault(c["block_uid"], []).append({"id": c["id"], "title": c["title"]})
    moved = {r["from_uid"]: dict(r) for r in db().execute("select * from moves where undone is null")}
    out = []
    for r in rows:
        m = block_method(r["title"], r["course"], r["start"])
        out.append({**dict(r), "method": m, "label": METHODS[m][0], "why": METHODS[m][1], "send": METHODS[m][2],
                    "chats": chats.get(r["uid"], []),
                    "move": (moved.get(r["uid"]) or {}).get("note")})
    unmoved = db().execute("select count(*) from blocks where status = 'missed' and course != '' and end < ? and uid not in "
                           "(select from_uid from moves where undone is null)", (time.time(),)).fetchone()[0]
    return JSONResponse({"calendar": CALENDAR, "synced": plan_state["synced"], "error": plan_state["error"],
                         "unmoved": unmoved, "blocks": out, "phases": {c: phase(c) for c in COURSES}})


async def plan_sync(_):
    return JSONResponse(await sync_plan())


async def plan_mark(request: Request):
    body = await request.json()
    status = body.get("status") if body.get("status") in ("done", "missed") else None
    conn = db()
    conn.execute("update blocks set status = ?, marked = ? where uid = ?", (status, time.time(), body.get("uid")))
    conn.commit()
    move = None
    try:
        if status == "missed" and body.get("move", True):
            move = await reschedule(body.get("uid"))
            if move.get("kind") not in ("none", "error"):
                plan_state["task"] = asyncio.create_task(sync_plan())  # the calendar's own ids for the new blocks
        elif status != "missed":
            if (await undo_move(body.get("uid")))["ok"]:  # done after all, or cleared: the catch-up isn't needed
                plan_state["task"] = asyncio.create_task(sync_plan())
    except Exception as error:  # the tick still counts; say why it couldn't be moved
        move = {"kind": "error", "note": f"Couldn't move it: {error}"}
    return JSONResponse({"ok": True, "status": status, "move": move})


async def plan_propose(request: Request):
    try:
        return JSONResponse(await reschedule(request.query_params["uid"], dry=request.query_params.get("debug") or True))
    except Exception as error:
        return JSONResponse({"kind": "error", "note": str(error)})


async def plan_move_missed(_):
    """Move every missed block that hasn't been moved yet, oldest first (each move sees the ones before it)."""
    conn = db()
    rows = conn.execute("select uid from blocks where status = 'missed' and course != '' and uid not in "
                        "(select from_uid from moves where undone is null) order by start").fetchall()
    results = []
    for r in rows:
        try:
            results.append({"uid": r["uid"], **(await reschedule(r["uid"]))})
        except Exception as error:
            results.append({"uid": r["uid"], "kind": "error", "note": str(error)})
    if any(x["kind"] not in ("none", "error") for x in results):
        await sync_plan()
    return JSONResponse({"results": results})


async def plan_undo(request: Request):
    body = await request.json()
    return JSONResponse(await undo_move(body.get("uid")))


async def path(request: Request):
    day = request.query_params.get("day")
    day = datetime.date.fromisoformat(day) if day else datetime.date.today()
    sync_soon()
    return JSONResponse({"day": day.isoformat(), "steps": path_for(day),
                         "phases": {c: phase(c) for c in COURSES}, "calendar": CALENDAR})


async def tick(request: Request):  # warm-up and close-the-day steps (calendar blocks use /api/plan/mark)
    body = await request.json()
    status = body.get("status") if body.get("status") in ("done", "missed") else None
    conn = db()
    conn.execute("insert into ticks values (?, ?, ?) on conflict(key) do update set status = excluded.status, "
                 "marked = excluded.marked", (body.get("key"), status, time.time()))
    conn.commit()
    return JSONResponse({"ok": True, "status": status})


@contextlib.asynccontextmanager
async def lifespan(_app):
    conn = db()  # answers cut off by a restart say so
    conn.execute("update turns set status = 'interrupted' where status = 'streaming'")
    conn.commit()
    sync_soon()
    yield


app = Starlette(routes=[
    Route("/", page), Route("/c/{id}", page), Route("/course/{code}", page), Route("/plan", page), Route("/pages", page), Route("/pages/{rest:path}", page), Route("/api/pages", pages),
    Route("/api/plan", plan), Route("/api/plan/sync", plan_sync, methods=["POST"]),
    Route("/api/plan/mark", plan_mark, methods=["POST"]), Route("/api/plan/undo", plan_undo, methods=["POST"]),
    Route("/api/plan/propose", plan_propose), Route("/api/plan/move-missed", plan_move_missed, methods=["POST"]), Route("/api/path", path),
    Route("/api/path/tick", tick, methods=["POST"]),
    Route("/api/plan/rework", plan_rework, methods=["POST"]), Route("/api/plan/rework/{id}", plan_rework_get),
    Route("/api/plan/rework/{id}/apply", plan_rework_apply, methods=["POST"]),
    Route("/api/plan/rework/{id}/undo", plan_rework_undo, methods=["POST"]),
    Route("/api/plan/edit", plan_edit, methods=["POST"]), Route("/api/plan/add", plan_add, methods=["POST"]),
    Route("/api/courses", courses), Route("/api/chats", chats), Route("/api/chats/{id}", chat),
    Route("/api/chats/{id}", delete_chat, methods=["DELETE"]),
    Route("/api/ask", ask, methods=["POST"]), Route("/api/chats/{id}/live", live),
    Route("/api/chats/{id}/stop", stop, methods=["POST"]),
    Route("/api/focus", focus, methods=["GET", "POST"]), Route("/api/stats", stats),
    Route("/files/{course}/{path:path}", course_file),
    # KaTeX, marked and the fonts, kept in the project so the app works with no internet
    Mount("/vendor", StaticFiles(directory=ROOT / "web" / "vendor")),
], lifespan=lifespan)

if __name__ == "__main__":
    if os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("ANTHROPIC_API_KEY is set: Phial would bill it. Unset it to use your Claude subscription.")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
