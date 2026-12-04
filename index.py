# /// script
# requires-python = ">=3.12"
# dependencies = ["pypdf>=5", "python-docx>=1.1", "python-pptx>=1.0", "openpyxl>=3.1"]
# ///
"""Build Phial's library: a plain-text copy of every course file, with page and slide markers, so the tutor can
search all of a course at once and cite where each answer came from. A copy of the source files, rebuilt whole
and swapped in, never the originals edited.

    uv run index.py            # every course
    uv run index.py MATH 1010  # one course

Writes library/<course>/<same path>.txt plus library/<course>/CATALOG.md (every file, its pages, whether it has text).
Files whose text can't be read (scans, photos, handwritten notes) are listed in the catalog so the tutor opens the
original with Read, which sees PDFs and images.
"""
import pathlib, shutil, sys, time

from pypdf import PdfReader

from config import COURSES, COURSES_ROOT  # config.json (see config.example.json)
LIBRARY = pathlib.Path(__file__).resolve().parent / "library"
NOTES = pathlib.Path(__file__).resolve().parent / "notes"
IMAGES = {".png", ".jpg", ".jpeg", ".heic", ".webp"}
SKIP = {".zip", ".mov", ".mp4", ".mp3", ".m4a", ".ds_store", ".ics", ".ppt"}


def pdf_text(path):
    reader = PdfReader(path)
    pages = [f"--- page {i} ---\n{(page.extract_text() or '').strip()}" for i, page in enumerate(reader.pages, 1)]
    return "\n\n".join(pages), len(reader.pages)


def docx_text(path):
    import docx
    doc = docx.Document(path)
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts), None


def pptx_text(path):
    from pptx import Presentation
    deck = Presentation(path)
    slides = []
    for i, slide in enumerate(deck.slides, 1):
        lines = [shape.text_frame.text.strip() for shape in slide.shapes
                 if shape.has_text_frame and shape.text_frame.text.strip()]
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            lines.append("Notes: " + slide.notes_slide.notes_text_frame.text.strip())
        slides.append(f"--- slide {i} ---\n" + "\n".join(lines))
    return "\n\n".join(slides), len(deck.slides)


def xlsx_text(path):
    import openpyxl
    book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    parts = []
    for sheet in book.worksheets:
        parts.append(f"--- sheet {sheet.title} ---")
        for n, row in enumerate(sheet.iter_rows(values_only=True)):
            if n >= 200:
                parts.append("… (first 200 rows only)")
                break
            if any(v is not None for v in row):
                parts.append(" | ".join("" if v is None else str(v) for v in row))
    return "\n".join(parts), len(book.worksheets)


READERS = {".pdf": pdf_text, ".docx": docx_text, ".pptx": pptx_text, ".xlsx": xlsx_text,
           ".txt": lambda p: (p.read_text(errors="replace"), None), ".md": lambda p: (p.read_text(errors="replace"), None)}


def build(course):
    source = COURSES_ROOT / COURSES[course]
    building = LIBRARY / f".{course}.building"
    shutil.rmtree(building, ignore_errors=True)
    building.mkdir(parents=True)
    rows = []
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.name.startswith(".") or path.suffix.lower() in SKIP:
            continue
        rel = path.relative_to(source)
        kind = path.suffix.lower()
        if kind in IMAGES:
            rows.append((rel, "image", "", "open the original with Read"))
            continue
        reader = READERS.get(kind)
        if not reader:
            continue
        try:
            text, count = reader(path)
        except Exception as error:  # a broken file shouldn't stop the rest
            rows.append((rel, kind[1:], "", f"couldn't read ({type(error).__name__}): open the original"))
            continue
        words = len(text.split())
        out = building / f"{rel}.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"Source: {source / rel}\n\n{text}")
        thin = kind == ".pdf" and count and words < 15 * count
        rows.append((rel, kind[1:], count or "", "little or no text (scan?): open the original with Read" if thin
                     else f"{words:,} words"))
    notes = NOTES / course  # study notes copied from Claude artifacts: searchable, cited as _notes/<file>
    for path in sorted(notes.glob("*.md")) if notes.exists() else []:
        text = path.read_text()
        out = building / "_notes" / f"{path.name}.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"Source: {path}\n\n{text}")
        rows.append((pathlib.Path("_notes") / path.name, "notes", "", f"{len(text.split()):,} words (made with Claude: check against course files)"))
    lines = [f"# {course}: catalog", "", f"Originals: {source}", f"Text copies: library/{course}/<file>.txt",
             f"Built {time.strftime('%Y-%m-%d %H:%M')}", "", "| File | Type | Pages/slides | Text |", "|---|---|---|---|"]
    lines += [f"| {rel} | {kind} | {count} | {note} |" for rel, kind, count, note in rows]
    (building / "CATALOG.md").write_text("\n".join(lines) + "\n")
    final = LIBRARY / course
    old = LIBRARY / f".{course}.old"
    shutil.rmtree(old, ignore_errors=True)
    if final.exists():
        final.rename(old)
    building.rename(final)  # swapped in whole: the tutor never reads a half-built copy
    shutil.rmtree(old, ignore_errors=True)
    return len(rows)


if __name__ == "__main__":
    chosen = [" ".join(sys.argv[1:])] if len(sys.argv) > 1 else list(COURSES)
    shared = LIBRARY / "_shared"  # the READ ME and playbook that cover every course
    shared.mkdir(parents=True, exist_ok=True)
    for readme in COURSES_ROOT.glob("*.md"):  # notes at the top of the folder cover every course
        (shared / f"{readme.name}.txt").write_text(readme.read_text())
    for note in (NOTES / "_shared").glob("*.md") if (NOTES / "_shared").exists() else []:
        (shared / f"{note.name}.txt").write_text(f"Source: {note}\n\n{note.read_text()}")
    for playbook in COURSES_ROOT.glob("*.pdf"):
        (shared / f"{playbook.name}.txt").write_text(f"Source: {playbook}\n\n" + pdf_text(playbook)[0])
    for course in chosen:
        started = time.time()
        print(f"{course}: {build(course)} files in {time.time() - started:.0f}s", flush=True)
