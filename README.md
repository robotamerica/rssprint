# rssprint

A command-line utility that turns your RSS feeds into printable booklets and zines.

Pick articles from a terminal UI, fetch full text automatically, and get a print-ready HTML file with a cover, table of contents, and proper saddle-stitch imposition — ready to print, fold, and staple into a physical half-letter zine/book.

```
pip install readability-lxml Pillow
python3 rssprint.py
```

---

## What it does

1. Fetches your RSS/Atom feeds on launch
2. Shows a split-pane terminal UI — article list on the left, article preview on the right
3. You select articles to include
4. Fetches full text of each article via Mozilla Readability, including inline images (dithered B&W for print)
5. Generates a self-contained HTML file with cover, TOC, and paginated article pages
6. Opens it in your browser, ready to read or print

The output is a single `.html` file. No server, no dependencies at print time.

---

## Requirements

- Python 3.6+
- `readability-lxml` and `Pillow`, installed automatically on first run, or manually:

```bash
pip install readability-lxml Pillow
```

Works on macOS, Linux, and Termux (Android).

---

## Install

```bash
git clone https://github.com/robotamerica/rssprint.git ~/rssprint
pip install readability-lxml Pillow
python3 ~/rssprint/rssprint.py
```

Add an alias to run it from anywhere:

```bash
echo "alias rssprint='python3 ~/rssprint/rssprint.py'" >> ~/.zshrc
source ~/.zshrc
rssprint
```

---

## Configuration

Open `rssprint.py` and edit the top of the file:

```python
TITLE    = "RSSPrint"
SUBTITLE = "dispatches from the open web"
MAX_FEED = 10   # articles to fetch per feed

DEFAULT_FEEDS = [
    # {"name": "Feed Name", "url": "https://example.com/feed/"},
]
```

Leave `DEFAULT_FEEDS` empty and add feeds interactively using the feed manager (`f` key). Feeds are saved to `~/.config/rssprint/feeds.json` and persist between sessions.

---

## Terminal UI

A split-pane interface. Left pane: article list grouped by feed. Right pane: full article text, fetched in the background as you navigate.

```
 RSSPrint                                          3 selected
 Hackaday                    │ Using a Fiber Laser to Etch 0.1mm PCB Traces
 ▶ Using a Fiber Laser to E  │
 ● Heating a Woodshop With   │ Hackaday  ·  Tue, 24 Mar
 ○ US FCC Prohibits Appro…   │ ──────────────────────────────────────────────
 Schneier on Security        │ Creating PCBs at home is quite easy these
 ● Friday Squid Blogging…    │ days (vias not withstanding), but even the
 ○ Meta's AI Glasses and…    │ best DIY methods usually can't match the
                             │ resolution offered by commercial PCB
                             │ production lines...

  ↑/↓:move  spc:select  d:delete  a:all  n:none  f:feeds  ↵:print  q:quit
```

### Keybindings

| Key | Action |
|---|---|
| `↑` / `↓` or `j` / `k` | Move cursor |
| `Space` | Toggle article selected/deselected |
| `o` | Open current article in browser |
| `r` | Refresh all feeds |
| `d` | Delete article from this session |
| `a` | Select all articles |
| `n` | Deselect all articles |
| `t` | Cycle TUI theme (default → warm → cool) |
| `f` | Open feed manager |
| `Enter` | Build booklet from selected articles |
| `q` / `Esc` | Quit |
| `PgUp` / `PgDn` | Scroll list by page |
 
### Feed manager (`f`)
 
| Key | Action |
|---|---|
| `a` | Add a new feed (prompts for name then URL) |
| `d` | Delete highlighted feed |
| `j` / `k` | Move cursor |
| `q` | Return to article list |
 
Changes save immediately to `~/.config/rssprint/feeds.json`. When a feed is added, it is fetched immediately and its articles appear in the list without restarting. Substack feeds follow the pattern `publicationname.substack.com/feed`.

---

## HTML pre-print view

After pressing Enter, rssprint fetches full text and images, then opens a self-contained HTML file in your browser.

### Toolbar

```
RSSPrint  [Reading] [Spreads]  [Newspaper] [Zine] [Solarpunk]  [Normal] [Large]  [Print]
                                                                          Spreads: duplex · flip on SHORT edge · scale 100%
```

#### View modes

| Button | Description |
|---|---|
| Reading | Portrait pages in reading order — use for proofing on screen |
| Spreads | Imposed landscape sheets, two zine pages each — use this for printing |

#### Typography styles

All styles print black on white.

| Style | Body | Display / Cover | Character |
|---|---|---|---|
| Newspaper | Georgia, Times | Courier New | Classical broadsheet — indented paragraphs, dense, traditional |
| Zine | DM Sans | Bebas Neue | Modern editorial — bold geometric cover, all-caps headers, thick rules |
| Solarpunk | Source Serif 4 | Space Mono | Literary — generous leading, dashed rules, organic feel |

Zine and Solarpunk load fonts from Google Fonts on selection. Falls back to system fonts offline. Switching styles repaginates automatically so text always fits correctly.

#### Font size

| Button | Effect |
|---|---|
| Normal | Default body sizes (10–11.5px depending on style) |
| Large | +2px on body text across all styles |

---

## Pagination

Articles are paginated using a live browser measurement engine. A hidden off-screen probe element mirrors exact page dimensions. Each block of content is tested before being committed — if it fits, it is added to the current page; if not, a new page opens with a continuation header.

Supported content types: paragraphs, `h2`/`h3` subheadings, bullet and numbered lists, blockquotes, tables (split row-by-row if oversized), and inline images (dithered B&W).

- Each article always starts on a fresh page
- No content is truncated or dropped
- Continuation pages show a dotted rule and `Article Title (cont.)`
- Changing style or font size repaginates immediately

---

## Booklet printing

rssprint uses saddle-stitch imposition — the same method used for stapled booklets, magazines, and zines.

### How saddle-stitch works

A booklet is made from sheets folded in half. Each sheet holds 4 pages. Pages are rearranged so that after folding and stapling, they fall into the correct reading sequence.

For an 8-page booklet on 2 sheets:

```
Sheet 1 front:  [page 8] [page 1]
Sheet 1 back:   [page 2] [page 7]
Sheet 2 front:  [page 6] [page 3]
Sheet 2 back:   [page 4] [page 5]  ← centerfold: only consecutive pair
```

The Spreads view shows each imposed sheet with a file page number and centerfold label. This is what the printer will output.

### How to print a booklet

1. Click **Spreads** in the toolbar
2. Click **Print**
3. In the print dialog:
   - Paper size: **Letter (8.5 × 11 in)**
   - Orientation: **Landscape**
   - Margins: **None**
   - Scale: **100%** — do not use "fit to page"
   - Two-sided printing: **On**
   - Flip on: **Short edge**
4. Print all sheets
5. Stack sheets in order (sheet 1 on top)
6. Fold the entire stack down the middle along the short edge
7. Staple twice along the spine with a long-reach stapler

The finished booklet is half-letter size (5.5 × 8.5 in).

> **Why short edge?** The zine pages are portrait (5.5 × 8.5 in) printed two-up on a landscape sheet. Duplex flip-on-short-edge keeps the page orientation correct when the sheet is turned over. Long edge would rotate the back side 180°.

### Verifying before printing

Open Spreads view and check that file page 1 shows your back cover on the left half and your cover on the right half. That is the outermost sheet of the booklet and confirms imposition is correct.

For a zero-paper test: fold a blank sheet, number the panels 1–4 in reading order, unfold, and compare positions to the Spreads view.

### Reading view printing

For individual portrait pages rather than a booklet:

1. Click **Reading** in the toolbar
2. Click **Print**
3. Print dialog: Letter, Portrait, no margins, 100% scale, single-sided

---

## Rich content

rssprint extracts and renders beyond plain paragraphs:

| Element | Rendered as |
|---|---|
| `<h2>`, `<h3>` | Section headings with bottom rule |
| `<ul>`, `<ol>` | Bulleted / numbered lists |
| `<blockquote>` | Indented with left border rule, italic |
| `<table>` | Grid with inverted header row; splits across pages row-by-row if needed |
| `<img>` | Fetched, scaled, Floyd-Steinberg dithered to 1-bit B&W, embedded as base64 PNG |

---

## Output

The HTML file is saved to your temp directory and opened automatically:

```
/tmp/rssprint_YYYYMMDD_HHMMSS.html
```

Fully self-contained — all article text and images are baked in. No internet connection needed to view or print after generation (except for Zine/Solarpunk Google Fonts).

---

## Credits

Built with Python stdlib `curses` and Mozilla's Readability algorithm via [readability-lxml](https://github.com/buriy/python-readability). Image dithering via [Pillow](https://python-pillow.org). Typography inspired by newspaper and zine print traditions.

---

## License

The Unlicense
