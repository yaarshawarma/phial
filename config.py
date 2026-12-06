"""Your setup, read from config.json (kept off git), or config.example.json until you make one:
your name, where your course folders live, and each course's folder and suggested questions."""
import json, pathlib

ROOT = pathlib.Path(__file__).resolve().parent
_file = ROOT / "config.json" if (ROOT / "config.json").exists() else ROOT / "config.example.json"
CONFIG = json.loads(_file.read_text())
NAME = CONFIG.get("name") or "the student"
ABOUT = CONFIG.get("about", "")                       # e.g. "Fall 2026 finals, 2nd-year economics"
COURSES_ROOT = pathlib.Path(CONFIG["folder"]).expanduser()
COURSES = {code: c["folder"] for code, c in CONFIG["courses"].items()}      # short name -> folder in COURSES_ROOT
STARTERS = {code: c.get("starters", []) for code, c in CONFIG["courses"].items()}
# study pages you made elsewhere (e.g. Claude artifacts): {"title", "kind", "url", "file"}; "file" is a page in the
# course folder to open inside Phial, "url" its online copy. Top-level "pages" are for all courses.
PAGES = {code: c.get("pages", []) for code, c in CONFIG["courses"].items()}
SHARED_PAGES = CONFIG.get("pages", [])
MUSIC = CONFIG.get("music", "")                       # a YouTube video or playlist link to play while you focus
CALENDAR = CONFIG.get("calendar", "")                 # an Apple Calendar of study blocks to show and check off
STUDY_HOURS = CONFIG.get("study_hours", [8, 23])     # when a missed block may be moved to (start hour, end hour)
DAY_CAP = CONFIG.get("max_study_hours_per_day", 10)  # no day gets more study than this from moves
SHORTEST = CONFIG.get("shortest_catch_up_minutes", 45)  # a moved block is never cut into sessions shorter than this
IGNORE_CALENDARS = set(CONFIG.get("ignore_calendars", ["Birthdays", "Canadian Holidays", "US Holidays", "Holidays",
                                                       "Siri Suggestions", "Scheduled Reminders"]))
