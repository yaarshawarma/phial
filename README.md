# Phial

An exam tutor over your own course files. It runs on your Mac, uses your Claude subscription through the
Claude Agent SDK (no API key, nothing billed per use), and reads only the course you're studying: slides, notes,
past exams. Answers come with the steps it took and sources you can click, opening the PDF at the page.

It is built around what the research says works for exams (see [design/research.md](design/research.md)):
retrieval practice instead of rereading, a review schedule that brings topics back over separate days until they
are secure, mixed quizzes, confidence ratings, attempt-first hints, and timed mock exams. A focus timer ends each
session with a two-minute recall, and can play a YouTube video or playlist of your choice while you focus
(`"music"` in `config.json`; it pauses for rests, with Off and Mute next to the timer).

Study pages you made elsewhere (review hubs, notes, practice sets) sit under Study pages and on each course page.
List them as `"pages"` in `config.json`, per course or for all courses: a page saved in the course folder (`"file"`)
opens inside Phial and works offline, and `"url"` links its online copy.

If you plan study blocks in Apple Calendar, name that calendar in `config.json` (`"calendar"`). Phial shows them
as a week view (and today's on Home), where you tick each block done or missed and open it to see the full task or
study it with the tutor. The tutor is told which blocks you're behind on.

Everything follows one **path** (see [design/research.md](design/research.md), section 12): each day runs warm-up
retrieval, then each planned block with the study method that fits it and the course's phase (Learn, Practise,
Exam-ready, exam day), then a two-minute blurt. Home shows today's path, each course shows its phase and next step,
and a chat started from a step shows that step above it, so ticking it done anywhere ticks it everywhere.

**Missed a block?** Tick it missed and Phial moves it into free time on your calendar (it reads every calendar,
repeating classes and shifts included, through a small EventKit helper in the Mac app). It lands before the final and
before whatever builds on it (the course's next mock, or a later block on the same chapter), with new material kept
out of the last two days. It stays whole if it fits, else it's split across days or joined to a related block of
the same course (lengthened if there's room). If none of that fits, it's folded into one of the course's practice
blocks as mixed questions, a block on the same topic first, rather than squeezed in short. Each move says why and can be undone; ticking the original
done later undoes it. `study_hours`, `max_study_hours_per_day` and `shortest_catch_up_minutes` (45 by default; below that, a block
with no room left gets short sessions on up to three days) in `config.json` set the limits. Calendar stays where you plan; Phial
re-reads it every ten minutes or when you press Sync (the first time, macOS asks to let Phial read Calendar).

**Day went off-plan?** Press **Rework plan** on the study plan and say what happened in your own words ("today I only did
Ch 7, 8 and 11"). The tutor corrects your ticks and re-plans every study block from now to your last final around your
free time, each final's weight and the research (spacing, mixing courses, mocks near the end, nothing new the day before),
without losing material: what doesn't get its own block is merged into one that says so. Phial checks the plan against
your calendar, shows it before and after, and writes it only when you press Apply; one Undo puts the old plan back.
For small changes, drag a block in the week view to move it, drag its bottom edge to resize it, double-click empty
time to add one, or delete it from its panel; each change goes straight to Calendar with Undo.

## Set up
You need macOS, [uv](https://docs.astral.sh/uv/) and a signed-in [Claude Code](https://claude.com/claude-code)
(Phial uses its login).

1. Copy `config.example.json` to `config.json` and fill in your name, the folder that holds your courses, and each
   course's subfolder and suggested questions.
2. Add a rules file per course in `rules/` (see [rules/examples](rules/examples)): exam date, format, coverage, traps.
3. Copy the course files to text and start the server:

```bash
uv run index.py      # reads PDF, Word, PowerPoint, Excel and Markdown into library/; re-run after adding files
uv run server.py     # http://localhost:8790
```

Don't set `ANTHROPIC_API_KEY`: Phial refuses to start if it is set, so it always uses your subscription.
`PHIAL_PORT`, `PHIAL_MODEL` and `PHIAL_EFFORT` change the port, model and effort.

## The Mac app
`mac/build.sh` builds `~/Applications/Phial.app` (`--dock` also pins it to the Dock). The app starts the server,
restarts it if it stops, shows the timer on its Dock icon and stops the server when you quit. It needs only the
Command Line Tools' `swiftc`, not Xcode.

## What's where
| Path | What it is |
|---|---|
| `config.py`, `config.example.json` | Your name, course folders and suggested questions (`config.json` stays off git). |
| `index.py` | Copies each course folder into `library/<course>/` as text with page and slide markers, plus a `CATALOG.md` of every file. Scans and photos are listed so the tutor opens the originals. Notes in `notes/<course>/` are copied in too. |
| `rules/tutor.md` | How the tutor teaches, grades, cites sources and runs each study mode. |
| `rules/<course>.md` | Each final's date, format and coverage (yours stay off git; see `rules/examples/`). |
| `server.py` | The web server and the agent: the prompt in layers (tutor rules, course rules, review schedule), a guard so it reads only that course's files, a `record_quiz` tool, and answers kept as replayable event logs in `data/phial.db`. |
| `web/` | The page: home, course and chat views, the focus timer, maths with KaTeX. Fonts and libraries are in `web/vendor/`, so it works offline. |
| `mac/` | The Dock app (`Phial.swift`), its icon (`icon.swift`) and `build.sh`. |
| `design/` | The "Lantern Deep" design system and the research summary. |

## Licences
KaTeX and marked (MIT), and Cinzel, Crimson Pro and JetBrains Mono (SIL Open Font License) are included in
`web/vendor/` under their own licences.
