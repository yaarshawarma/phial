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

from config import ABOUT, CALENDAR, COURSES, COURSES_ROOT, MUSIC, NAME, STARTERS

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
        create table if not exists pomodoros (id integer primary key, chat_id text, course text, kind text,
                                              minutes real, started real, ended real);
    """)
    if "confidence" not in {r[1] for r in conn.execute("pragma table_info(quiz)")}:
        conn.execute("alter table quiz add column confidence text")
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


def options(course: str, resume: str | None) -> ClaudeAgentOptions:
    check, hook = guard_for(course)
    return ClaudeAgentOptions(
        cwd=str(ROOT), setting_sources=[], env=AGENT_ENV,
        system_prompt={"type": "preset", "preset": "claude_code", "append": prompt(course)},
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
            client = ClaudeSDKClient(options(chat["course"], chat["session_id"]))
            try:
                await client.connect()
            except Exception:  # a session that can't be resumed: start fresh, the history still shows
                client = ClaudeSDKClient(options(chat["course"], None))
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
    return FileResponse(ROOT / "web" / "index.html")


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
                    "quizzed": quiz[0], "right": quiz[1], "chats": n_chats, "starters": STARTERS.get(code, [])})
    out.sort(key=lambda c: c["exam"] or "9")
    return JSONResponse(out)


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
                   "title": question[:60] or "New chat"}
        conn.execute("insert into chats values (?, ?, ?, null, ?, ?)",
                     (current["id"], current["course"], current["title"], time.time(), time.time()))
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
    if course not in COURSES:
        return Response(status_code=404)
    rel = request.path_params["path"]
    folder = (ROOT / "notes" / course if rel.startswith("_notes/") else COURSES_ROOT / COURSES[course]).resolve()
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
    return JSONResponse({"calendar": CALENDAR, "synced": plan_state["synced"], "error": plan_state["error"],
                         "blocks": [dict(r) for r in rows]})


async def plan_sync(_):
    return JSONResponse(await sync_plan())


async def plan_mark(request: Request):
    body = await request.json()
    status = body.get("status") if body.get("status") in ("done", "missed") else None
    conn = db()
    conn.execute("update blocks set status = ?, marked = ? where uid = ?", (status, time.time(), body.get("uid")))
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
    Route("/", page), Route("/c/{id}", page), Route("/course/{code}", page), Route("/plan", page),
    Route("/api/plan", plan), Route("/api/plan/sync", plan_sync, methods=["POST"]),
    Route("/api/plan/mark", plan_mark, methods=["POST"]),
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
