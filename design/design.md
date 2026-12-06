# Phial design system: "Lantern Deep"

An original look, inspired by the hand-inked, melancholy-underground mood of 2D metroidvania interfaces (the reference studied: interfaceingame.com's Hollow Knight screens). We borrow the *mood and grammar*, never the game's assets: no characters, names, logos, glyphs, maps, music or screenshots.

## What we took from the reference
- **Near-black, blue-tinted darkness**, lit from above by a cold mist, darker at the edges (vignette). Light is rare and precious.
- **Pale bone-white ink** for everything that matters: thin strokes, hairline frames, scrollwork that curls at the ends.
- **Ornament as punctuation**, not decoration everywhere: a flourish above and below a panel title, corner curls on framed panels, a small diamond between items. The middle of the screen stays calm.
- **Engraved-capitals titles**, widely letter-spaced, small; centered menus where the selected item gets two small pointers either side.
- **Text sits straight on the dark**, no boxes behind it. Frames are lines, not fills.
- **Quiet motion**: drifting dust motes, a slow breathing glow, nothing bouncy.

## Tokens
| Role | Value |
|---|---|
| Abyss (page) | `#07090d` |
| Deep (panels, sidebar) | `#0c1118` |
| Mist (top light) | `#2a4256` at 35% → transparent, radial from top-centre |
| Ink (primary text, ornaments) | `#e8e4d8` (bone white, warm) |
| Ash (secondary text) | `#8f969c` |
| Shade (hairlines) | `#e8e4d8` at 18% |
| Spirit (the one accent: progress, focus, links) | `#a9d6e5` (pale cold cyan), glow at 35% |
| Ember (warnings, weak topics, exam ≤ 3 days) | `#d9a066` |
| Blight (errors) | `#c4685e` |
- **Fonts:** titles and labels in **Cinzel** (engraved capitals, 0.18em tracking, 11–15px, uppercase only); reading text in **Crimson Pro** 17px/1.65; numbers in timers in Cinzel with tabular figures; code in **JetBrains Mono** 13px.
- **Shape:** corners are square (0–2px). Frames are 1px Shade lines with ornamental corner curls (SVG). No pills.
- **Spacing:** 8px grid; generous margins; the reading column is 720px max.
- **Depth:** no drop shadows. Depth comes from darkness, mist and glow on Spirit elements only.

### "Lantern Day" (light, the default)
The same engraving on warm paper. `html[data-theme="light"]` swaps the tokens; the sidebar's Dark mode / Light mode row
switches and remembers it (`localStorage "phial.theme"`). Mist, fireflies and dust are off on paper; the grain stays faint.

| Role | Value |
|---|---|
| Abyss (page) | `#f4f0e6` |
| Deep (panels, sidebar) | `#ebe5d7` |
| Ink | `#1f252d` |
| Ash / Dim | `#4a525c` / `#626a73` |
| Spirit | `#1d6a85` (deep sea blue) |
| Ember | `#9a5410` |
| Blight | `#a3392e` |

Course hues get deeper versions on paper (`HUES_LIGHT`), in the same order. Colours come from variables
(`--ink-rgb`, `--spirit-rgb`, `--ember-rgb`, `--panel`, `--blkbase` …), never hard-coded, so both themes stay in step.

## Components
- **Course list (sidebar):** a centered menu. Course code in Cinzel, days-to-exam in Spirit (Ember when ≤ 3 days), selected course flanked by `❯ … ❮`-style ink pointers (our own SVG). Weak topics in Ember italics beneath.
- **Panel titles:** Cinzel caps between two scroll flourishes (`design/ornaments.svg`).
- **Messages:** your question right-aligned in Ash italics with a thin left rule; answers in Ink, full width; the work trace as a quiet Ash line with a diamond bullet.
- **Source links:** small Cinzel caps with a hairline underline and a `◆` mark, not chips.
- **Focus vessel (pomodoro):** a round glass vessel that fills with Spirit light as the focus session runs, drains during a break. Completed sessions show as small diamond seals beneath it (fill = done). Lives at the top of the sidebar like a HUD.
- **Composer:** a single hairline under the input, ornament at its ends; "Ask" and "Quiz" as Cinzel caps text buttons.

## Pages and navigation
- **Home (`/`):** greeting and date, the next final as a big Spirit countdown with "Study" and "Quiz me", today's focus and quiz numbers, "The road to the finals" (one hairline with a diamond per exam: date, format, weak topics, days left), and recent chats.
- **Course (`/course/<code>`):** exam date, format, professor and weak topics, then "Start with" questions as ruled rows. **Chat (`/c/<id>`):** a compact course title, then the conversation.
- **The path:** today's steps on one hairline with a diamond each (filled Spirit when done, Ember when missed, glowing on the current step): time, course · method, the task, why the method, and Start/Continue with the two ticks. It sits on Home; a course page shows its phase and next step; a chat started from a step shows that step in a bar above it.
- **Study plan (`/plan`):** a week of calendar blocks on an hour grid, like a desk calendar. Each block is a hairline frame with a left rule: Ink coming up, Spirit done, Ember missed, a dashed Ember rule for past and not ticked; finals in Ember. Clicking one opens a side panel with the full task, notes, the two ticks and "Study this with Phial". Home lists today's blocks with the same ticks.
- **Sidebar, left-aligned:** Home, Study plan (with blocks left today), Courses (code, days left, name), Past chats (only this course's while inside one; "Show all"), the focus timer pinned at the bottom. A top bar carries breadcrumbs (Home ◆ course ◆ chat) and "+ New chat".
- Plain words for labels: "Past chats", not themed jargon. Secondary text is `#a3a9ae`, tertiary `#6f767c`; no text below 11px.

## Banned (don't drift back to these)
- Inter, Space Grotesk, SF/system UI fonts for headings; any font not listed above.
- Purple or blue-to-purple gradients; neon; glassmorphism; blur.
- Rounded cards, pill buttons, chip clouds, multi-card grids of equal boxes.
- Emoji as UI; generic icon sets.
- Filled buttons with bright backgrounds (the only filled thing is the focus vessel's light).
- Pure #000 or pure #fff.
