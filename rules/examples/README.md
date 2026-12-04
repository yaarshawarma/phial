# Course rules

Put one file per course in `rules/`, named after the course's short name in `config.json` (for example
`rules/MATH 1010.md`). The tutor reads it at the start of every chat in that course. These two are examples.

- The `# ` title line: course name; a `(Prof. Name)` in it shows on the course page.
- `exam: YYYY-MM-DD HH:MM` drives the countdown and the review schedule (reviews stop the day before).
- `Final: …` is the one-line summary shown on the home and course pages.
- Everything else is for the tutor: what's on the final, where the past exams are, traps, how questions are marked,
  and any rule about AI (for example, "help with exam prep only, never the graded assignment").

Your own course files stay off git (`.gitignore`); only `tutor.md` and these examples are shared.
