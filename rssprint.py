#!/usr/bin/env python3
"""
rssprint — RSS feed picker → printable booklet HTML
Single-file Python script. No shell required.

Install:
    pip install readability-lxml Pillow
    python3 rssprint.py

Config: edit the FEEDS and settings below, or use the feed manager (f key).
Persistent feed config: ~/.config/rssprint/feeds.json
"""

# ── CONFIG ────────────────────────────────────────────────────────────────────
TITLE    = "RSSPrint"
SUBTITLE = "dispatches from the open web"
MAX_FEED = 10   # articles to fetch per feed

DEFAULT_FEEDS = [
    # Add your feeds here, or leave empty and use the feed manager (f key).
    # {"name": "Feed Name", "url": "https://example.com/feed/"},
]
# ─────────────────────────────────────────────────────────────────────────────

import sys, os, json, curses, tempfile, threading, re, html, textwrap
import subprocess, platform, io, base64
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

NS_ATOM    = 'http://www.w3.org/2005/Atom'
NS_CONTENT = 'http://purl.org/rss/1.0/modules/content/'
UA         = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'

DATE_DISPLAY = datetime.now().strftime("%A, %B %-d, %Y") \
               if platform.system() != 'Windows' \
               else datetime.now().strftime("%A, %B %d, %Y").replace(' 0', ' ')
ISSUE_NO = f"No. {datetime.now().strftime('%Y%m%d')}"

CONFIG_DIR = Path.home() / ".config" / "rssprint"
FEEDS_FILE = CONFIG_DIR / "feeds.json"
TMPDIR     = Path(tempfile.gettempdir())

# max image width in the page column (points at 96dpi, 5.5in page - 1in margins = 4.5in)
IMG_MAX_WIDTH_PX  = 432   # 4.5in * 96dpi
IMG_MAX_HEIGHT_PX = 200   # cap height so images don't eat full pages


def ensure_deps():
    for pkg, import_name in [('readability-lxml', 'readability'), ('Pillow', 'PIL')]:
        try:
            __import__(import_name)
        except ImportError:
            print(f"Installing {pkg}...")
            subprocess.run([sys.executable, "-m", "pip", "install",
                            pkg, "--quiet", "--break-system-packages"],
                           capture_output=True)
            try:
                __import__(import_name)
            except ImportError:
                subprocess.run([sys.executable, "-m", "pip", "install",
                                pkg, "--quiet"], capture_output=True)


def open_file(path):
    s = platform.system()
    try:
        if s == "Darwin":
            subprocess.Popen(["open", str(path)])
        elif "TERMUX_VERSION" in os.environ:
            import shutil
            dst = Path("/sdcard/Download") / path.name
            shutil.copy(str(path), str(dst))
            subprocess.Popen(["termux-open", str(dst)])
        elif s == "Windows":
            os.startfile(str(path))
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        print(f"Could not open browser: {e}\nOpen manually: {path}")


def load_feeds():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not FEEDS_FILE.exists():
        with open(FEEDS_FILE, 'w') as f:
            json.dump(DEFAULT_FEEDS, f, indent=2)
    with open(FEEDS_FILE) as f:
        return json.load(f)


def save_feeds(feeds):
    with open(FEEDS_FILE, 'w') as f:
        json.dump(feeds, f, indent=2, ensure_ascii=False)


def strip_tags(s):
    s = html.unescape(s or '')
    s = re.sub(r'<[^>]+>', '', s)
    return re.sub(r'\s+', ' ', s).strip()


def fmtdate(s):
    s = (s or '').strip()
    if 'T' in s:
        return s[:10]
    return s[:16].strip().rstrip(',')


def fetch_bytes(url, timeout=15):
    req = Request(url, headers={'User-Agent': UA,
                                'Accept': 'text/html,application/xhtml+xml,*/*'})
    with urlopen(req, timeout=timeout) as r:
        return r.read()


# ── IMAGE DITHERING ───────────────────────────────────────────────────────────

def fetch_and_dither_image(url, max_w=IMG_MAX_WIDTH_PX, max_h=IMG_MAX_HEIGHT_PX):
    """
    Fetch an image URL, convert to Floyd-Steinberg dithered B&W,
    return a base64 PNG data URI string, or None on failure.
    Respects max_w/max_h — scales down proportionally before dithering.
    """
    try:
        from PIL import Image as PILImage
        data = fetch_bytes(url, timeout=10)
        img  = PILImage.open(io.BytesIO(data)).convert('RGB')

        # scale down to fit within max bounds, preserve aspect ratio
        w, h = img.size
        scale = min(max_w / w, max_h / h, 1.0)
        if scale < 1.0:
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            img = img.resize((nw, nh), PILImage.LANCZOS)

        # grayscale → Floyd-Steinberg dither to 1-bit
        grey    = img.convert('L')
        dithered = grey.convert('1', dither=PILImage.FLOYDSTEINBERG)

        # encode as PNG data URI
        buf = io.BytesIO()
        dithered.save(buf, format='PNG', optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        w_out, h_out = dithered.size
        return f'data:image/png;base64,{b64}', w_out, h_out
    except Exception as e:
        sys.stderr.write(f'image dither err [{url[:60]}]: {e}\n')
        return None, 0, 0


# ── CONTENT EXTRACTION ────────────────────────────────────────────────────────

def extract_content(html_str, base_url='', fetch_images=True):
    """
    Parse readability HTML into a list of typed content blocks:
      {'type': 'p',          'text': str}
      {'type': 'ul'|'ol',   'items': [str, ...]}
      {'type': 'blockquote', 'text': str}
      {'type': 'heading',    'level': 'h2'|'h3'|..., 'text': str}
      {'type': 'table',      'rows': [[str, ...], ...]}
      {'type': 'img',        'src': str, 'alt': str,
                             'data_uri': str|None, 'w': int, 'h': int}

    Images are fetched and dithered when fetch_images=True.
    """
    if not html_str:
        return []

    blocks = []
    body   = re.sub(r'\s+', ' ', html_str)

    TAG_PAT = re.compile(
        r'<(p|ul|ol|blockquote|h[2-6]|table|figure)(\s[^>]*)?>(.*?)<\/\1>'
        r'|<img(\s[^>]*)?\s*\/?>',
        re.IGNORECASE | re.DOTALL
    )

    for m in TAG_PAT.finditer(body):
        tag       = (m.group(1) or '').lower()
        attrs_str = (m.group(2) or m.group(4) or '').strip()
        inner     = m.group(3) or ''

        if tag == 'p':
            text = strip_tags(inner)
            if len(text) > 20:
                blocks.append({'type': 'p', 'text': text})

        elif tag in ('ul', 'ol'):
            items = re.findall(r'<li[^>]*>(.*?)<\/li>', inner, re.IGNORECASE | re.DOTALL)
            texts = [strip_tags(i) for i in items if strip_tags(i)]
            if texts:
                blocks.append({'type': tag, 'items': texts})

        elif tag == 'blockquote':
            text = strip_tags(inner)
            if len(text) > 10:
                blocks.append({'type': 'blockquote', 'text': text})

        elif tag and re.match(r'^h[2-6]$', tag):
            text = strip_tags(inner)
            if text:
                blocks.append({'type': 'heading', 'level': tag, 'text': text})

        elif tag == 'table':
            rows_raw = re.findall(r'<tr[^>]*>(.*?)<\/tr>', inner, re.IGNORECASE | re.DOTALL)
            table_data = []
            for row in rows_raw:
                cells = re.findall(r'<t[hd][^>]*>(.*?)<\/t[hd]>', row, re.IGNORECASE | re.DOTALL)
                row_texts = [strip_tags(c) for c in cells]
                if any(row_texts):
                    table_data.append(row_texts)
            if table_data:
                blocks.append({'type': 'table', 'rows': table_data})

        elif tag == 'figure':
            # extract img from inside figure
            img_m = re.search(r'<img(\s[^>]*)?\s*\/?>', inner, re.IGNORECASE)
            if img_m:
                ia = img_m.group(1) or ''
                src_m = re.search(r'src=["\']([^"\']+)["\']', ia, re.IGNORECASE)
                alt_m = re.search(r'alt=["\']([^"\']*)["\']', ia, re.IGNORECASE)
                if src_m:
                    src = src_m.group(1)
                    alt = alt_m.group(1) if alt_m else ''
                    if src and not src.startswith('data:'):
                        if base_url and not src.startswith('http'):
                            src = urljoin(base_url, src)
                        blocks.append({'type': 'img', 'src': src, 'alt': alt,
                                       'data_uri': None, 'w': 0, 'h': 0})

        elif not tag:
            # standalone <img>
            src_m = re.search(r'src=["\']([^"\']+)["\']', attrs_str, re.IGNORECASE)
            alt_m = re.search(r'alt=["\']([^"\']*)["\']', attrs_str, re.IGNORECASE)
            if src_m:
                src = src_m.group(1)
                alt = alt_m.group(1) if alt_m else ''
                if src and not src.startswith('data:'):
                    if base_url and not src.startswith('http'):
                        src = urljoin(base_url, src)
                    blocks.append({'type': 'img', 'src': src, 'alt': alt,
                                   'data_uri': None, 'w': 0, 'h': 0})

    # fallback
    if not blocks:
        paras = re.findall(r'(?is)<p[^>]*>(.*?)</p>', html_str)
        for p in paras:
            t = strip_tags(p)
            if len(t) > 30:
                blocks.append({'type': 'p', 'text': t})
        if not blocks:
            t = strip_tags(html_str)
            if t:
                blocks.append({'type': 'p', 'text': t})

    # dither images in-place
    if fetch_images:
        for block in blocks:
            if block['type'] == 'img' and block['data_uri'] is None:
                uri, w, h = fetch_and_dither_image(block['src'])
                block['data_uri'] = uri
                block['w'] = w
                block['h'] = h

    return blocks


# ── FEED PARSING ─────────────────────────────────────────────────────────────

def parse_feed(name, url):
    try:
        data = fetch_bytes(url)
        root = ET.fromstring(data)
    except Exception as e:
        sys.stderr.write(f'feed err [{name}]: {e}\n')
        return []
    tag = root.tag.split('}')[-1] if '}' in root.tag else root.tag
    items = []
    if tag == 'rss':
        for item in root.findall('.//item')[:MAX_FEED]:
            cenc = item.find(f'{{{NS_CONTENT}}}encoded')
            raw  = cenc.text if cenc is not None and cenc.text \
                   else item.findtext('description', '')
            link = (item.findtext('link', '') or '').strip()
            items.append({
                'feed':     name,
                'title':    strip_tags(item.findtext('title', '')),
                'link':     link,
                'date':     fmtdate(item.findtext('pubDate', '')),
                'blocks':   extract_content(raw, link, fetch_images=False),
            })
    elif tag == 'feed':
        A = f'{{{NS_ATOM}}}'
        for e in root.findall(f'{A}entry')[:MAX_FEED]:
            lel  = e.find(f'{A}link')
            raw  = e.findtext(f'{A}content', '') or e.findtext(f'{A}summary', '')
            link = lel.get('href', '') if lel is not None else ''
            items.append({
                'feed':   name,
                'title':  strip_tags(e.findtext(f'{A}title', '')),
                'link':   link,
                'date':   fmtdate(e.findtext(f'{A}published', '') or
                                  e.findtext(f'{A}updated', '')),
                'blocks': extract_content(raw, link, fetch_images=False),
            })
    return items


def fetch_fulltext(url):
    """Returns a list of typed content blocks via readability."""
    try:
        from readability import Document
        raw = fetch_bytes(url).decode('utf-8', errors='replace')
        doc = Document(raw)
        return extract_content(doc.summary(), url, fetch_images=True)
    except Exception as e:
        sys.stderr.write(f'readability err: {e}\n')
        return []


# ── TUI ───────────────────────────────────────────────────────────────────────

def input_box(stdscr, prompt, y, x, width, pair=1):
    buf = []
    try:
        curses.curs_set(1)
        stdscr.timeout(-1)
        def redraw():
            display = (prompt + ''.join(buf))[:width]
            padded  = display + ' ' * (width - len(display))
            stdscr.attron(curses.color_pair(pair))
            try: stdscr.addstr(y, x, padded[:width])
            except: pass
            stdscr.attroff(curses.color_pair(pair))
            cx = min(x + len(prompt) + len(buf), x + width - 1)
            try: stdscr.move(y, cx)
            except: pass
            stdscr.refresh()
        redraw()
        while True:
            key = stdscr.getch()
            if key in (10, 13, curses.KEY_ENTER):
                return ''.join(buf).strip()
            elif key == 27:
                return ''
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                if buf: buf.pop()
            elif 32 <= key <= 126:
                if len(buf) < width - len(prompt) - 2:
                    buf.append(chr(key))
            redraw()
    finally:
        curses.curs_set(0)
        stdscr.timeout(-1)


def feed_manager_screen(stdscr, feeds, fetch_fn=None):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_BLACK,  curses.COLOR_WHITE)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    curses.init_pair(5, curses.COLOR_CYAN,   -1)

    cursor    = 0
    mode      = 'list'
    new_name  = ''
    flash     = ''
    added_new = False

    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        try: stdscr.addstr(0, 0, ' RSSPrint  ·  Feed Manager '.ljust(w))
        except: pass
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        if mode == 'list':
            stdscr.attron(curses.A_DIM)
            try:
                stdscr.addstr(2, 4, 'NAME'.ljust(28) + 'URL')
                stdscr.addstr(3, 2, '─' * (w - 4))
            except: pass
            stdscr.attroff(curses.A_DIM)
            for i, feed in enumerate(feeds):
                y    = 4 + i
                mark = '▶' if i == cursor else ' '
                name = feed['name'][:26]
                url  = feed['url'][:max(10, w - 36)]
                line = f' {mark}  {name:<27} {url}'
                if i == cursor:
                    stdscr.attron(curses.color_pair(1))
                    try: stdscr.addstr(y, 0, line[:w].ljust(w))
                    except: pass
                    stdscr.attroff(curses.color_pair(1))
                else:
                    try: stdscr.addstr(y, 0, line[:w])
                    except: pass
            if not feeds:
                try: stdscr.addstr(4, 4, '(no feeds — press a to add one)')
                except: pass
            if flash:
                stdscr.attron(curses.color_pair(3))
                try: stdscr.addstr(h - 2, 2, flash[:w - 4].ljust(w - 4))
                except: pass
                stdscr.attroff(curses.color_pair(3))
                flash = ''
            stdscr.attron(curses.color_pair(5))
            try: stdscr.addstr(h - 1, 0, '  a:add  d:delete  j/k:move  q:back '.ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(5))
            stdscr.refresh()
            key = stdscr.getch()
            if key in (ord('q'), ord('Q'), 27):
                return feeds, added_new
            elif key in (curses.KEY_UP, ord('k')):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, ord('j')):
                cursor = min(max(0, len(feeds) - 1), cursor + 1)
            elif key in (ord('d'), ord('D')):
                if feeds:
                    removed = feeds.pop(cursor)
                    cursor  = min(cursor, max(0, len(feeds) - 1))
                    save_feeds(feeds)
                    flash = f'✓ Removed: {removed["name"]}'
            elif key in (ord('a'), ord('A')):
                mode = 'add_name'

        elif mode == 'add_name':
            try:
                stdscr.addstr(2, 2, 'New feed name:')
                stdscr.addstr(3, 2, '─' * min(50, w - 4))
            except: pass
            stdscr.attron(curses.color_pair(5))
            try: stdscr.addstr(h - 1, 0, '  Type name · Enter to confirm · Esc to cancel '.ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(5))
            stdscr.refresh()
            result = input_box(stdscr, '  Name: ', 5, 2, min(50, w - 4))
            if result:
                new_name = result
                mode = 'add_url'
            else:
                mode  = 'list'
                flash = 'Cancelled.'

        elif mode == 'add_url':
            try:
                stdscr.addstr(2, 2, f'Adding: {new_name}')
                stdscr.addstr(3, 2, '─' * min(60, w - 4))
                stdscr.addstr(4, 2, 'Tip: Substack → publicationname.substack.com/feed')
            except: pass
            stdscr.attron(curses.color_pair(5))
            try: stdscr.addstr(h - 1, 0, '  Paste URL · Enter to confirm · Esc to cancel '.ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(5))
            stdscr.refresh()
            result = input_box(stdscr, '  URL:  ', 6, 2, w - 6)
            if result:
                if not result.startswith('http'):
                    result = 'https://' + result
                feeds.append({'name': new_name, 'url': result})
                save_feeds(feeds)
                added_new = True
                flash  = f'✓ Added: {new_name}  — fetching…'
                cursor = len(feeds) - 1
                if fetch_fn:
                    new_items = fetch_fn(new_name, result)
                    flash = f'✓ Added: {new_name}  ({len(new_items)} articles)'
            else:
                flash = 'Cancelled.'
            mode = 'list'

    return feeds


def blocks_to_preview(blocks):
    """Flatten blocks to plain text lines for the TUI preview pane."""
    lines = []
    for b in blocks:
        t = b.get('type', '')
        if t == 'p':
            lines.append(b['text'])
        elif t in ('ul', 'ol'):
            for i, item in enumerate(b['items']):
                prefix = f'{i+1}.' if t == 'ol' else '•'
                lines.append(f'{prefix} {item}')
        elif t == 'blockquote':
            lines.append(f'❝ {b["text"]}')
        elif t == 'heading':
            lines.append(f'── {b["text"]}')
        elif t == 'table':
            for row in b['rows'][:3]:
                lines.append('  │ ' + ' │ '.join(row[:4]))
        elif t == 'img':
            lines.append(f'[image: {b.get("alt","") or b.get("src","")[:40]}]')
    return lines


def main_tui(stdscr, all_items, feeds):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_BLACK,  curses.COLOR_WHITE)
    curses.init_pair(2, curses.COLOR_WHITE,  -1)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    curses.init_pair(4, curses.COLOR_GREEN,  -1)
    curses.init_pair(5, curses.COLOR_CYAN,   -1)
    curses.init_pair(6, curses.COLOR_RED,    -1)

    fetch_cache  = {}
    fetch_lock   = threading.Lock()
    fetch_active = [None]

    def bg_fetch(url, fallback_blocks):
        blocks = fetch_fulltext(url)
        with fetch_lock:
            fetch_cache[url] = blocks if blocks else fallback_blocks
        if fetch_active[0] == url:
            fetch_active[0] = None

    def get_blocks(item):
        url = item.get('link', '')
        with fetch_lock:
            if url in fetch_cache:
                return fetch_cache[url], True
        if fetch_active[0] != url:
            fetch_active[0] = url
            threading.Thread(target=bg_fetch,
                             args=(url, item.get('blocks', [])),
                             daemon=True).start()
        return item.get('blocks', []) or [{'type': 'p', 'text': 'Fetching...'}], False

    def rebuild_rows(items):
        rows, last = [], None
        for item in items:
            if item['feed'] != last:
                rows.append({'type': 'header', 'feed': item['feed']})
                last = item['feed']
            rows.append({'type': 'item', 'item': item, 'selected': False})
        return rows

    items  = list(all_items)
    rows   = rebuild_rows(items)
    theme  = 0   # 0=default 1=warm 2=cool

    def _apply_theme(s, t):
        curses.start_color()
        curses.use_default_colors()
        if t == 0:   # default: white-on-black header, yellow flash, cyan bar
            curses.init_pair(1, curses.COLOR_BLACK,  curses.COLOR_WHITE)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_GREEN,  -1)
            curses.init_pair(5, curses.COLOR_CYAN,   -1)
            curses.init_pair(6, curses.COLOR_RED,    -1)
        elif t == 1: # warm: black-on-yellow header, magenta flash, yellow bar
            curses.init_pair(1, curses.COLOR_BLACK,  curses.COLOR_YELLOW)
            curses.init_pair(3, curses.COLOR_MAGENTA,-1)
            curses.init_pair(4, curses.COLOR_YELLOW, -1)
            curses.init_pair(5, curses.COLOR_YELLOW, -1)
            curses.init_pair(6, curses.COLOR_RED,    -1)
        elif t == 2: # cool: black-on-cyan header, green flash, green bar
            curses.init_pair(1, curses.COLOR_BLACK,  curses.COLOR_CYAN)
            curses.init_pair(3, curses.COLOR_GREEN,  -1)
            curses.init_pair(4, curses.COLOR_CYAN,   -1)
            curses.init_pair(5, curses.COLOR_GREEN,  -1)
            curses.init_pair(6, curses.COLOR_RED,    -1)
        s.clearok(True)

    _apply_theme(stdscr, theme)
    cursor = next((i for i, r in enumerate(rows) if r['type'] == 'item'), 0)
    offset = 0
    flash  = ''

    while True:
        h, w   = stdscr.getmaxyx()
        LIST_W = max(28, min(44, w * 2 // 5))
        READ_W = w - LIST_W - 1
        DIV    = LIST_W
        LIST_H = h - 3

        stdscr.erase()

        sel_n = sum(1 for r in rows if r['type'] == 'item' and r['selected'])
        brand = ' RSSPrint'
        cnt   = f' {sel_n} selected '
        bar   = brand + ' ' * max(0, w - len(brand) - len(cnt)) + cnt
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        try: stdscr.addstr(0, 0, bar[:w].ljust(w))
        except: pass
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)

        if cursor < offset:            offset = cursor
        if cursor >= offset + LIST_H:  offset = cursor - LIST_H + 1

        for sy, ri in enumerate(range(offset, min(offset + LIST_H, len(rows)))):
            if sy >= LIST_H: break
            row = rows[ri]
            y   = sy + 1
            if row['type'] == 'header':
                stdscr.attron(curses.color_pair(3) | curses.A_BOLD)
                try: stdscr.addstr(y, 0, f' {row["feed"]}'[:LIST_W].ljust(LIST_W))
                except: pass
                stdscr.attroff(curses.color_pair(3) | curses.A_BOLD)
            else:
                is_cur  = (ri == cursor)
                checked = row['selected']
                mark    = '▶' if is_cur else ('●' if checked else '○')
                t       = row['item']['title'][:LIST_W - 5]
                line    = f' {mark} {t}'[:LIST_W].ljust(LIST_W)
                if is_cur:
                    stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
                    try: stdscr.addstr(y, 0, line)
                    except: pass
                    stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)
                elif checked:
                    stdscr.attron(curses.color_pair(4))
                    try: stdscr.addstr(y, 0, line)
                    except: pass
                    stdscr.attroff(curses.color_pair(4))
                else:
                    try: stdscr.addstr(y, 0, line)
                    except: pass

        stdscr.attron(curses.A_DIM)
        for y in range(1, h - 2):
            try: stdscr.addstr(y, DIV, '│')
            except: pass
        stdscr.attroff(curses.A_DIM)

        cur_row = rows[cursor] if cursor < len(rows) else None
        if cur_row and cur_row['type'] == 'item' and READ_W > 12:
            item   = cur_row['item']
            rx, rw = DIV + 2, max(10, READ_W - 3)
            ry     = 1
            stdscr.attron(curses.A_BOLD)
            for tl in textwrap.wrap(item['title'], rw)[:4]:
                if ry >= h - 3: break
                try: stdscr.addstr(ry, rx, tl[:rw])
                except: pass
                ry += 1
            stdscr.attroff(curses.A_BOLD)
            ry += 1
            stdscr.attron(curses.A_DIM)
            try: stdscr.addstr(ry, rx, f'{item["feed"]}  ·  {item["date"]}'[:rw])
            except: pass
            stdscr.attroff(curses.A_DIM)
            ry += 1
            stdscr.attron(curses.A_DIM)
            try: stdscr.addstr(ry, rx, '─' * min(rw, 60))
            except: pass
            stdscr.attroff(curses.A_DIM)
            ry += 1
            blocks, is_full = get_blocks(item)
            preview_lines   = blocks_to_preview(blocks)
            for line in preview_lines:
                if ry >= h - 2: break
                for bl in textwrap.wrap(line, rw):
                    if ry >= h - 2: break
                    try: stdscr.addstr(ry, rx, bl[:rw])
                    except: pass
                    ry += 1
                ry += 1
            if not is_full:
                stdscr.attron(curses.A_DIM)
                try: stdscr.addstr(h - 3, rx, '↻ fetching...')
                except: pass
                stdscr.attroff(curses.A_DIM)

        if flash:
            stdscr.attron(curses.color_pair(3))
            try: stdscr.addstr(h - 2, 0, f'  {flash}'[:w].ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(3))
            flash = ''

        kb = '  ↑/↓:move  spc:select  d:delete  a:all  n:none  o:open  r:refresh  f:feeds  t:theme  ↵:print  q:quit'
        stdscr.attron(curses.color_pair(5))
        try: stdscr.addstr(h - 1, 0, kb[:w].ljust(w))
        except: pass
        stdscr.attroff(curses.color_pair(5))

        stdscr.refresh()
        stdscr.timeout(400)
        key = stdscr.getch()
        stdscr.timeout(-1)

        if key == -1: continue
        elif key in (ord('q'), ord('Q'), 27): return None
        elif key in (curses.KEY_UP, ord('k')):
            nxt = cursor - 1
            while nxt >= 0 and rows[nxt]['type'] == 'header': nxt -= 1
            if nxt >= 0: cursor = nxt
        elif key in (curses.KEY_DOWN, ord('j')):
            nxt = cursor + 1
            while nxt < len(rows) and rows[nxt]['type'] == 'header': nxt += 1
            if nxt < len(rows): cursor = nxt
        elif key == curses.KEY_PPAGE:
            nxt = max(0, cursor - LIST_H)
            while nxt > 0 and rows[nxt]['type'] == 'header': nxt -= 1
            cursor = nxt
        elif key == curses.KEY_NPAGE:
            nxt = min(len(rows) - 1, cursor + LIST_H)
            while nxt < len(rows) - 1 and rows[nxt]['type'] == 'header': nxt += 1
            cursor = nxt
        elif key == ord(' '):
            if rows[cursor]['type'] == 'item':
                rows[cursor]['selected'] = not rows[cursor]['selected']
        elif key in (ord('d'), ord('D')):
            if rows[cursor]['type'] == 'item':
                title = rows[cursor]['item']['title']
                rows.pop(cursor)
                if cursor > 0 and rows[cursor - 1]['type'] == 'header':
                    at_end = cursor >= len(rows) or rows[cursor]['type'] == 'header'
                    if at_end:
                        rows.pop(cursor - 1)
                        cursor = max(0, cursor - 1)
                cursor = min(cursor, max(0, len(rows) - 1))
                while cursor < len(rows) and rows[cursor]['type'] == 'header': cursor += 1
                if cursor >= len(rows): cursor = max(0, len(rows) - 1)
                while cursor > 0 and rows[cursor]['type'] == 'header': cursor -= 1
                flash = f'Deleted: {title[:50]}'
        elif key in (ord('a'), ord('A')):
            for r in rows:
                if r['type'] == 'item': r['selected'] = True
        elif key in (ord('n'), ord('N')):
            for r in rows:
                if r['type'] == 'item': r['selected'] = False
        elif key in (ord('o'), ord('O')):
            cur_row = rows[cursor] if cursor < len(rows) else None
            if cur_row and cur_row['type'] == 'item':
                link = cur_row['item'].get('link', '')
                if link:
                    open_file(link)
                    flash = f'↗ Opened in browser'
        elif key in (ord('r'), ord('R')):
            flash = '↻ Refreshing all feeds…'
            stdscr.attron(curses.color_pair(3))
            try: stdscr.addstr(h - 2, 0, f'  {flash}'[:w].ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(3))
            stdscr.refresh()
            items = []
            for feed in feeds:
                items.extend(parse_feed(feed['name'], feed['url']))
            rows = rebuild_rows(items)
            cursor = min(cursor, max(0, len(rows) - 1))
            while cursor > 0 and rows[cursor]['type'] == 'header': cursor -= 1
            flash = f'↻ Refreshed — {len(items)} articles'
        elif key in (ord('t'), ord('T')):
            theme = (theme + 1) % 3
            _apply_theme(stdscr, theme)
        elif key in (ord('f'), ord('F')):
            stdscr.timeout(-1)
            curses.curs_set(0)
            stdscr.clear()
            stdscr.refresh()
            feeds, added_new = feed_manager_screen(stdscr, feeds,
                fetch_fn=lambda name, url: parse_feed(name, url))
            curses.curs_set(0)
            curses.noecho()
            stdscr.clearok(True)
            stdscr.clear()
            # rebuild items: keep existing, add newly fetched for added feeds
            feed_names_set = {f['name'] for f in feeds}
            items = [i for i in items if i['feed'] in feed_names_set]
            if added_new:
                # fetch any feeds whose articles aren't in items yet
                existing_feeds = {i['feed'] for i in items}
                for feed in feeds:
                    if feed['name'] not in existing_feeds:
                        new_items = parse_feed(feed['name'], feed['url'])
                        items.extend(new_items)
                        flash = f'↻ Loaded {len(new_items)} articles from {feed["name"]}'
            rows  = rebuild_rows(items)
            cursor = min(cursor, max(0, len(rows) - 1))
            while cursor > 0 and rows[cursor]['type'] == 'header': cursor -= 1
        elif key in (10, 13, curses.KEY_ENTER):
            sel = [r['item'] for r in rows if r['type'] == 'item' and r['selected']]
            if sel: return sel
            stdscr.attron(curses.color_pair(6) | curses.A_BOLD)
            try: stdscr.addstr(h - 1, 0, '  ✗ Select at least one article first!'.ljust(w))
            except: pass
            stdscr.attroff(curses.color_pair(6) | curses.A_BOLD)
            stdscr.refresh()
            curses.napms(800)


# ── HTML BUILD ───────────────────────────────────────────────────────────────
#
# Two views:
#   READING VIEW  — individual 5.5×8.5in pages in reading order.
#   SPREADS VIEW  — zine imposition, portrait 8.5×11in sheets, two pages each.
#                   Print duplex, flip on SHORT edge, scale 100%.
#                   Imposition: file page 1 = [back-cover | cover],
#                   file page 2 = [p(n-1) | p2], ..., last = centerfold.

def build_html(selected, outfile):
    import json as _json, html as _html
    feed_names = list(dict.fromkeys(a['feed'] for a in selected))
    cfg        = _json.dumps({"title": TITLE, "subtitle": SUBTITLE,
                               "date": DATE_DISPLAY, "issue": ISSUE_NO})
    articles   = _json.dumps(selected, ensure_ascii=False)
    feeds_json = _json.dumps(feed_names, ensure_ascii=False)

    CSS = """
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --paper:#fff;--ink:#000;--muted:#555;--faint:#bbb;
  --body-font:Georgia,'Times New Roman',Times,serif;
  --mono-font:'Courier New',Courier,monospace;
  --cover-font:'Courier New',Courier,monospace;
  --title-font:Georgia,'Times New Roman',Times,serif;
  --title-weight:700;--title-size:14px;--title-case:none;--title-spacing:-.01em;
  --cover-size:72px;--cover-weight:900;--cover-spacing:-.02em;
  --body-size:10.5px;--body-leading:1.65;
  --para-indent:1.4em;--para-space:0;
  --rule-width:1px;--rule-style:solid;
}
.article-p{text-indent:var(--para-indent);margin-bottom:var(--para-space);
  font-size:var(--body-size);line-height:var(--body-leading);flex-shrink:0}
.article-p:first-of-type{text-indent:0}
.article-list{margin-bottom:.05in;padding-left:.2in;
  font-size:var(--body-size);line-height:var(--body-leading);flex-shrink:0}
.article-list li{margin-bottom:.02in}
.article-blockquote{border-left:2px solid var(--ink);padding:.04in .1in;
  margin:.05in 0 .05in .1in;color:var(--muted);font-style:italic;
  font-size:calc(var(--body-size) - .5px);line-height:var(--body-leading);flex-shrink:0}
.article-h2{font-family:var(--title-font);font-size:calc(var(--title-size) + 1px);
  font-weight:var(--title-weight);letter-spacing:var(--title-spacing);
  text-transform:var(--title-case);margin:.07in 0 .03in;
  border-bottom:var(--rule-width) var(--rule-style) var(--ink);
  padding-bottom:.02in;flex-shrink:0}
.article-h3{font-family:var(--title-font);font-size:var(--title-size);
  font-weight:var(--title-weight);letter-spacing:var(--title-spacing);
  text-transform:var(--title-case);margin:.05in 0 .02in;flex-shrink:0}
.article-table{width:100%;border-collapse:collapse;margin:.05in 0;
  font-size:calc(var(--body-size) - 1px);line-height:1.4;flex-shrink:0}
.article-table th,.article-table td{border:1px solid var(--ink);
  padding:.02in .04in;text-align:left;vertical-align:top}
.article-table th{font-weight:bold;background:var(--ink);color:var(--paper)}
.article-img{display:block;max-width:100%;height:auto;margin:.06in 0;
  flex-shrink:0;image-rendering:pixelated}
.article-img-wrap{flex-shrink:0;margin:.06in 0}
.article-img-caption{font-family:var(--mono-font);font-size:7px;
  color:var(--muted);letter-spacing:.06em;margin-top:.02in;text-align:center}
body.style-zine{
  --body-font:'DM Sans','Helvetica Neue',Helvetica,Arial,sans-serif;
  --mono-font:'DM Mono','Courier New',monospace;
  --cover-font:'Bebas Neue',Impact,'Arial Narrow',Arial,sans-serif;
  --title-font:'DM Sans','Helvetica Neue',Helvetica,Arial,sans-serif;
  --title-weight:800;--title-size:14px;--title-case:uppercase;--title-spacing:.04em;
  --cover-size:96px;--cover-weight:400;--cover-spacing:.02em;
  --body-size:10px;--body-leading:1.6;
  --para-indent:0;--para-space:.1in;
  --rule-width:3px;--rule-style:solid;
}
body.style-zine .article-p{text-indent:0;margin-bottom:var(--para-space)}
body.style-zine .article-blockquote{border-left-width:4px;font-style:normal}
body.style-solarpunk{
  --body-font:'Source Serif 4',Palatino,'Palatino Linotype',Georgia,serif;
  --mono-font:'Space Mono','Courier New',monospace;
  --cover-font:'Space Mono','Courier New',monospace;
  --title-font:'Source Serif 4',Georgia,serif;
  --title-weight:600;--title-size:15px;--title-case:none;--title-spacing:-.01em;
  --cover-size:52px;--cover-weight:700;--cover-spacing:.02em;
  --body-size:11.5px;--body-leading:1.85;
  --para-indent:0;--para-space:.14in;
  --rule-width:1px;--rule-style:dashed;
}
body.style-solarpunk .article-p{text-indent:0;margin-bottom:var(--para-space)}
body.style-solarpunk .article-blockquote{border-left-style:dashed}
body.size-large .article-p,body.size-large .article-list,
body.size-large .article-blockquote{font-size:calc(var(--body-size) + 2px)}
body{background:#ccc;font-family:var(--body-font)}

/* ── toolbar ── */
#bar{position:sticky;top:0;z-index:200;background:#111;color:#eee;
  display:flex;align-items:center;gap:8px;padding:6px 14px;
  font-family:'Courier New',monospace;font-size:11px;letter-spacing:.1em;
  border-bottom:1px solid #333}
#bar .brand{color:#aaa;flex:1}
#bar .sep{width:1px;height:16px;background:#333;flex-shrink:0}
#bar button{background:none;border:1px solid #444;color:#aaa;
  font-family:'Courier New',monospace;font-size:10px;letter-spacing:.1em;
  text-transform:uppercase;padding:3px 9px;cursor:pointer;transition:all .15s}
#bar button:hover{border-color:#888;color:#eee}
#bar button.on{background:#eee;color:#111;border-color:#eee}
#bar .hint{font-size:9px;color:#555;letter-spacing:.05em}

/* ── zine page (5.5×8.5in) ── */
.page{width:5.5in;height:8.5in;background:var(--paper);color:var(--ink);
  position:relative;flex-shrink:0}
.page-inner{position:absolute;top:.5in;left:.5in;right:.5in;bottom:.42in;
  display:flex;flex-direction:column;overflow:hidden}
.blank-page{visibility:hidden}
.running-foot{position:absolute;bottom:.18in;left:.5in;right:.5in;
  display:flex;justify-content:space-between;font-family:var(--mono-font);
  font-size:8.5px;letter-spacing:.1em;color:var(--muted);text-transform:uppercase}
.running-foot span:last-child{font-size:10px;font-weight:bold;
  color:var(--ink);letter-spacing:0}

/* ── cover ── */
.cover-inner{position:absolute;top:.6in;left:.55in;right:.55in;bottom:.5in;
  display:flex;flex-direction:column}
.cover-rule-thick{border-top:6px solid var(--ink);margin-bottom:3px}
.cover-rule-thin{border-top:1px solid var(--ink);margin-bottom:.35in}
.cover-eyebrow{font-family:var(--mono-font);font-size:8px;letter-spacing:.3em;
  text-transform:uppercase;color:var(--muted);margin-bottom:.14in}
.cover-title{font-family:var(--cover-font);font-size:var(--cover-size);
  font-weight:var(--cover-weight);letter-spacing:var(--cover-spacing);
  line-height:.9;text-transform:uppercase;margin-bottom:.2in;word-break:break-all}
.cover-subtitle{font-family:var(--body-font);font-style:italic;font-size:13px;
  color:var(--muted);line-height:1.55;max-width:3.4in}
.cover-fill{flex:1}
.cover-meta{border-top:1px solid var(--ink);padding-top:.14in;
  font-family:var(--mono-font);font-size:8px;letter-spacing:.14em;
  text-transform:uppercase;color:var(--muted);display:flex;justify-content:space-between}

/* ── TOC ── */
.toc-header{border-bottom:1px solid var(--ink);padding-bottom:.1in;
  margin-bottom:.25in;flex-shrink:0}
.toc-header-label{font-family:var(--mono-font);font-size:8px;letter-spacing:.25em;
  text-transform:uppercase;color:var(--muted)}
.toc-heading{font-family:var(--cover-font);font-size:22px;font-weight:bold;
  letter-spacing:.06em;margin-bottom:.25in;flex-shrink:0}
.toc-entry{display:flex;align-items:baseline;margin-bottom:.15in;flex-shrink:0}
.toc-name{font-family:var(--body-font);font-size:12px;flex:0 0 auto;max-width:3.2in}
.toc-dots{flex:1;border-bottom:1px dotted var(--faint);margin:0 8px 3px}
.toc-num{font-family:var(--mono-font);font-size:10px;color:var(--muted)}

/* ── article content ── */
.feed-rule{border-top:var(--rule-width) var(--rule-style) var(--ink);
  padding-top:.07in;margin-bottom:.1in;font-family:var(--mono-font);font-size:7px;
  letter-spacing:.2em;text-transform:uppercase;color:var(--muted);flex-shrink:0}
.cont-rule{border-top:1px dotted var(--faint);padding-top:.07in;margin-bottom:.1in;
  font-family:var(--mono-font);font-size:7px;letter-spacing:.15em;
  text-transform:uppercase;color:var(--faint);flex-shrink:0}
.article-title{font-family:var(--title-font);font-size:var(--title-size);
  font-weight:var(--title-weight);text-transform:var(--title-case);
  letter-spacing:var(--title-spacing);line-height:1.2;margin-bottom:.06in;flex-shrink:0}
.article-title a{color:var(--ink);text-decoration:none}
.article-meta{font-family:var(--mono-font);font-size:7px;color:var(--muted);
  letter-spacing:.06em;margin-bottom:.08in;flex-shrink:0}

/* ── back cover ── */
.back-inner{position:absolute;bottom:.55in;left:.55in;right:.55in}
.back-rule{border-top:1px solid var(--ink)}
.back-foot{padding-top:.15in;font-family:var(--mono-font);font-size:8px;
  letter-spacing:.14em;text-transform:uppercase;color:var(--muted);line-height:2}

/* ── reading view ── */
#read-view{display:flex;flex-direction:column;align-items:center;
  padding:1.5rem 1rem 3rem;gap:1.2rem}
#read-view .page{box-shadow:0 3px 20px rgba(0,0,0,.2)}
#read-view .blank-page{display:none!important}

/* ── spreads view ──
   Each .spread = one 8.5×11in portrait sheet = two 5.5×8.5 zine pages side by side.
   The .page elements are rotated 90° for screen preview only; rotation is removed for print.
   Print: duplex, flip on SHORT edge. */
#spread-view{display:none;flex-direction:column;align-items:center;
  padding:1.5rem 1rem 3rem;gap:2.4rem;--scale:0.62}
/* scale spreads to fit typical screen width without transforms on content */
body.spread-mode #spread-view .spread{
  transform:scale(var(--scale));margin-bottom:calc((8.5in * var(--scale)) - 8.5in)}
.spread{
  width:11in;height:8.5in;
  background:#eee;box-shadow:0 3px 20px rgba(0,0,0,.25);
  display:flex;flex-direction:row;position:relative;overflow:hidden;
  flex-shrink:0;transform-origin:top left}
.spread-half{width:5.5in;height:8.5in;flex-shrink:0;overflow:hidden}
.spread-half .page{box-shadow:none}
.spread-gutter{position:absolute;left:50%;top:0;bottom:0;width:1px;
  background:#aaa;pointer-events:none;z-index:10}
.spread-caption{font-family:'Courier New',monospace;font-size:9px;
  letter-spacing:.12em;text-transform:uppercase;color:#888;text-align:center}
body.spread-mode #read-view{display:none}
body.spread-mode #spread-view{display:flex}

@media print{
  #bar{display:none!important}
  body{background:white}

  /* reading view: each page breaks to its own sheet */
  body:not(.spread-mode) #read-view{padding:0;gap:0}
  body:not(.spread-mode) .page{
    box-shadow:none;margin:0;
    page-break-after:always;break-after:page}
  body:not(.spread-mode) .blank-page{display:none!important}

  /* spreads view: each spread = one 11×8.5in landscape sheet */
  body.spread-mode #spread-view{padding:0;gap:0;--scale:1}
  body.spread-mode .spread{
    transform:none;margin-bottom:0;
    width:11in;height:8.5in;
    box-shadow:none;background:white;
    page-break-after:always;break-after:page;margin:0;
    display:flex;flex-direction:row;overflow:hidden;flex-shrink:0}
  body.spread-mode .spread-half{
    transform:none;width:5.5in;height:8.5in;flex-shrink:0;overflow:hidden}
  body.spread-mode .spread-gutter{display:none}
  body.spread-mode .spread-caption{display:none}
}

@page{margin:0}
@page:not(.spread-page){size:5.5in 8.5in portrait}
"""

    JS = r"""
/* ── font loader ── */
var _gf={};
function loadFont(h){
  if(_gf[h])return;_gf[h]=true;
  var l=document.createElement('link');l.rel='stylesheet';l.href=h;
  document.head.appendChild(l);
}

/* ── mode / style / size toggles ── */
function setMode(m){
  var s=m==='spread';
  document.body.classList.toggle('spread-mode',s);
  document.getElementById('btn-spread').classList.toggle('on',s);
  document.getElementById('btn-read').classList.toggle('on',!s);
}
function setStyle(s){
  document.body.classList.remove('style-zine','style-solarpunk');
  var needsFont=false;
  if(s==='zine'){
    document.body.classList.add('style-zine');
    loadFont('https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Sans:wght@400;700;800&family=DM+Mono&display=swap');
    needsFont=!_gf['zf'];_gf['zf']=true;
  } else if(s==='solarpunk'){
    document.body.classList.add('style-solarpunk');
    loadFont('https://fonts.googleapis.com/css2?family=Source+Serif+4:ital,wght@0,400;0,600;1,400&family=Space+Mono:wght@400;700&display=swap');
    needsFont=!_gf['sf'];_gf['sf']=true;
  }
  document.getElementById('sty-np').classList.toggle('on',s==='newspaper');
  document.getElementById('sty-zn').classList.toggle('on',s==='zine');
  document.getElementById('sty-sp').classList.toggle('on',s==='solarpunk');
  if(needsFont){requestAnimationFrame(function(){requestAnimationFrame(repaginate);})}
  else{repaginate();}
}
function setSize(s){
  document.body.classList.toggle('size-large',s==='large');
  document.getElementById('sz-nm').classList.toggle('on',s==='normal');
  document.getElementById('sz-lg').classList.toggle('on',s==='large');
  repaginate();
}

/* ── print ── */
function doPrint(){
  var spread=document.body.classList.contains('spread-mode');
  var styleEl=document.querySelector('style');
  var css=styleEl?styleEl.textContent:'';
  var bodyClasses=document.body.className
    .split(/\s+/).filter(function(c){return /^style-|^size-/.test(c);}).join(' ');
  var viewId=spread?'spread-view':'read-view';
  var content=document.getElementById(viewId).cloneNode(true);

  /* for reading view, strip blank pages */
  if(!spread){
    content.querySelectorAll('.blank-page').forEach(function(b){b.remove();});
  }

  var pw=window.open('','_blank','width=900,height=700');
  pw.document.write('<!DOCTYPE html><html><head><meta charset="UTF-8">');
  pw.document.write('<style>');
  pw.document.write(css.replace(/@page[^}]+}/g,''));

  if(spread){
    pw.document.write('@page{margin:0;size:11in 8.5in landscape}');
    pw.document.write('body{background:white;margin:0;padding:0}');
    pw.document.write('#spread-view{display:flex;flex-direction:column;padding:0;gap:0}');
    pw.document.write('.spread{width:11in;height:8.5in;display:flex;flex-direction:row;');
    pw.document.write('flex-shrink:0;overflow:hidden;background:white;margin:0;');
    pw.document.write('box-shadow:none;transform:none;');
    pw.document.write('page-break-after:always;break-after:page}');
    pw.document.write('.spread-half{width:5.5in;height:8.5in;flex-shrink:0;overflow:hidden;transform:none}');
    pw.document.write('.spread-gutter,.spread-caption{display:none}');
  } else {
    pw.document.write('@page{margin:0;size:5.5in 8.5in portrait}');
    pw.document.write('body{background:white;margin:0;padding:0}');
    pw.document.write('#read-view{display:flex;flex-direction:column;padding:0;gap:0}');
    pw.document.write('.page{box-shadow:none;margin:0;page-break-after:always;break-after:page}');
  }
  pw.document.write('</style></head>');
  pw.document.write('<body class="'+bodyClasses+'">');
  pw.document.write(content.outerHTML);
  pw.document.write('</body></html>');
  pw.document.close();
  pw.onload=function(){pw.focus();pw.print();};
}

/* ── helpers ── */
function el(tag,cls){var e=document.createElement(tag);if(cls)e.className=cls;return e}

/* ── block builders ── */
function buildBlock(block){
  var t=block.type,node=null;
  if(t==='p'){
    node=el('p','article-p');node.textContent=block.text;
  } else if(t==='ul'||t==='ol'){
    node=el(t,'article-list');
    (block.items||[]).forEach(function(item){
      var li=el('li');li.textContent=item;node.appendChild(li);
    });
  } else if(t==='blockquote'){
    node=el('blockquote','article-blockquote');node.textContent=block.text;
  } else if(t==='heading'){
    var cls=block.level==='h2'?'article-h2':'article-h3';
    node=el(block.level,cls);node.textContent=block.text;
  } else if(t==='table'){
    var wrap=el('div');
    wrap.style.cssText='flex-shrink:0;overflow:hidden;margin:.05in 0;page-break-inside:avoid;break-inside:avoid';
    var tbl=el('table','article-table');
    (block.rows||[]).forEach(function(row,ri){
      var tr=el('tr');
      row.forEach(function(cell){
        var td=el(ri===0?'th':'td');td.textContent=cell;tr.appendChild(td);
      });
      tbl.appendChild(tr);
    });
    wrap.appendChild(tbl);node=wrap;
  } else if(t==='img'&&block.data_uri){
    var wrap=el('div','article-img-wrap');
    var img=el('img','article-img');
    img.src=block.data_uri;
    if(block.w)img.style.width=block.w+'px';
    if(block.h)img.style.height=block.h+'px';
    img.style.maxWidth='100%';img.alt=block.alt||'';
    wrap.appendChild(img);
    if(block.alt){var cap=el('div','article-img-caption');cap.textContent=block.alt;wrap.appendChild(cap);}
    node=wrap;
  }
  return node;
}

/* ── probe: measures if a block fits on the current page ── */
var _probe=(function(){
  var pg=el('div','page');
  pg.style.cssText='position:fixed;top:0;left:-9999px;visibility:hidden;pointer-events:none;';
  var inner=el('div','page-inner');
  pg.appendChild(inner);document.body.appendChild(pg);
  return{
    page:pg,inner:inner,
    syncClasses:function(){
      var bc=document.body.className.split(/\s+/).filter(function(c){
        return /^style-|^size-/.test(c);
      });
      pg.className=['page'].concat(bc).join(' ');
    },
    fits:function(existingInner,candidate){
      this.syncClasses();
      this.inner.innerHTML=existingInner.innerHTML;
      this.inner.appendChild(candidate.cloneNode(true));
      return this.inner.scrollHeight<=this.inner.clientHeight;
    }
  };
})();

/* ── page factory ── */
var _pn=1;
function newPage(){
  var p=el('div','page'),i=el('div','page-inner');
  p.appendChild(i);
  var f=el('div','running-foot');
  var l=el('span');l.textContent=CFG.title;
  var r=el('span');r.textContent=String(_pn++);
  f.appendChild(l);f.appendChild(r);p.appendChild(f);
  return{page:p,inner:i};
}

/* ── paginator ── */
function paginate(articles){
  _pn=3;
  var pages=[],toc=[];
  for(var ai=0;ai<articles.length;ai++){
    var art=articles[ai],blocks=art.blocks||[];
    var cur=newPage();pages.push(cur);
    toc.push({feed:art.feed,pageNum:_pn-1});
    var rule=el('div','feed-rule');rule.textContent=art.feed;cur.inner.appendChild(rule);
    var ttl=el('div','article-title'),lnk=el('a');
    lnk.href=art.link;lnk.textContent=art.title;ttl.appendChild(lnk);cur.inner.appendChild(ttl);
    var meta=el('div','article-meta');meta.textContent=art.date;cur.inner.appendChild(meta);
    for(var bi=0;bi<blocks.length;bi++){
      var node=buildBlock(blocks[bi]);
      if(!node)continue;
      if(_probe.fits(cur.inner,node)){
        cur.inner.appendChild(node);
      } else {
        var fresh=newPage();
        var shortTitle=art.title.length>45?art.title.slice(0,42)+'\u2026':art.title;
        var cRule=el('div','cont-rule');cRule.textContent=shortTitle+' (cont.)';
        fresh.inner.appendChild(cRule);
        if(_probe.fits(fresh.inner,node)){
          pages.push(fresh);cur=fresh;cur.inner.appendChild(node);
        } else if(blocks[bi].type==='table'){
          /* table too tall — split row by row */
          pages.push(fresh);cur=fresh;
          var rows=blocks[bi].rows||[];
          var hdr=rows[0]?[rows[0]]:[];
          for(var ri=1;ri<rows.length;ri++){
            var mw=el('div');mw.style.cssText='flex-shrink:0;overflow:hidden;margin:.05in 0';
            var mt=el('table','article-table');
            hdr.forEach(function(hr){var tr=el('tr');hr.forEach(function(c){var th=el('th');th.textContent=c;tr.appendChild(th);});mt.appendChild(tr);});
            var tr=el('tr');rows[ri].forEach(function(c){var td=el('td');td.textContent=c;tr.appendChild(td);});mt.appendChild(tr);
            mw.appendChild(mt);
            if(!_probe.fits(cur.inner,mw)){
              var nx=newPage();var cr2=el('div','cont-rule');cr2.textContent=shortTitle+' (cont.)';
              nx.inner.appendChild(cr2);pages.push(nx);cur=nx;
            }
            cur.inner.appendChild(mw);
          }
        } else {
          if(blocks[bi].type==='img'&&node.querySelector('img')){
            node.querySelector('img').style.maxHeight='1.5in';
            node.querySelector('img').style.width='auto';
          }
          pages.push(fresh);cur=fresh;cur.inner.appendChild(node);
        }
      }
    }
  }
  return{pages:pages,toc:toc};
}

/* ── special pages ── */
function makeCover(){
  var p=el('div','page'),i=el('div','cover-inner');
  var rt=el('div','cover-rule-thick'),rn=el('div','cover-rule-thin');
  var ey=el('div','cover-eyebrow');ey.textContent=CFG.issue;
  var ti=el('div','cover-title');ti.textContent=CFG.title;
  var su=el('div','cover-subtitle');su.textContent=CFG.subtitle;
  var fl=el('div','cover-fill');
  var mt=el('div','cover-meta');
  var ml=el('span');ml.textContent=CFG.date;
  var mr=el('span');mr.textContent=ARTICLES.length+' articles / '+FEED_NAMES.length+' sources';
  mt.appendChild(ml);mt.appendChild(mr);
  [rt,rn,ey,ti,su,fl,mt].forEach(function(c){i.appendChild(c)});
  p.appendChild(i);return p;
}
function makeBack(){
  var p=el('div','page'),i=el('div','back-inner');
  var r=el('div','back-rule'),f=el('div','back-foot');
  f.innerHTML=CFG.title+'<br>'+CFG.issue+' &middot; '+CFG.date+'<br>Sources: '+FEED_NAMES.join(' &middot; ');
  i.appendChild(r);i.appendChild(f);p.appendChild(i);return p;
}
function makeBlank(){return el('div','page blank-page')}
function makeTOC(toc){
  var p=el('div','page'),i=el('div','page-inner');
  var hdr=el('div','toc-header'),lbl=el('span','toc-header-label');
  lbl.textContent='Contents';hdr.appendChild(lbl);i.appendChild(hdr);
  var h=el('div','toc-heading');h.innerHTML='Table of<br>Contents';i.appendChild(h);
  var seen={};
  for(var t=0;t<toc.length;t++){
    var e=toc[t];if(seen[e.feed])continue;seen[e.feed]=true;
    var row=el('div','toc-entry'),nm=el('span','toc-name'),dt=el('span','toc-dots'),pg=el('span','toc-num');
    nm.textContent=e.feed;pg.textContent=String(e.pageNum);
    row.appendChild(nm);row.appendChild(dt);row.appendChild(pg);i.appendChild(row);
  }
  p.appendChild(i);
  var f=el('div','running-foot'),l=el('span'),r=el('span');
  l.textContent=CFG.title;f.appendChild(l);f.appendChild(r);p.appendChild(f);
  return p;
}

/* ── imposition ──
   Zine saddle-stitch for duplex flip-on-SHORT-edge printing.
   Returns array of {left, right, center} objects.
   Each element = one portrait 8.5×11 sheet (two zine pages side by side).

   Order:
     pages[n-1] | pages[0]   (back cover | cover)
     pages[n-2] | pages[1]   (p(n-1) | p2)
     ...
     pages[n/2] | pages[n/2-1]  (centerfold — only consecutive pair)
*/
function impose(pages){
  // Zine saddle-stitch imposition for duplex flip-on-SHORT-edge.
  // Front sides: left=hi (back-cover side), right=lo (cover side)
  // Back sides:  left=lo, right=hi (short-edge flip swaps L/R physically)
  // Centerfold:  left=lo, right=hi (only consecutive pair)
  var pad=pages.slice();
  while(pad.length%4!==0)pad.push(makeBlank());
  var n=pad.length,result=[],lo=0,hi=n-1,front=true;
  while(lo<hi){
    if(lo+1===hi){
      result.push({left:pad[lo],right:pad[hi],center:true});
    } else if(front){
      result.push({left:pad[hi],right:pad[lo],center:false});
    } else {
      result.push({left:pad[lo],right:pad[hi],center:false});
    }
    front=!front;lo++;hi--;
  }
  return result;
}

/* ── build spread DOM element from two page elements ── */
function makeSpread(leftPage, rightPage){
  var se=el('div','spread');
  var lh=el('div','spread-half');
  lh.appendChild(leftPage.cloneNode(true));
  var rh=el('div','spread-half');
  rh.appendChild(rightPage.cloneNode(true));
  se.appendChild(lh);
  se.appendChild(el('div','spread-gutter'));
  se.appendChild(rh);
  return se;
}

/* ── repaginate: rebuild both views ── */
function repaginate(){
  var res=paginate(ARTICLES);
  var cover=makeCover(),toc=makeTOC(res.toc),back=makeBack();
  var all=[cover,toc];
  for(var i=0;i<res.pages.length;i++)all.push(res.pages[i].page);
  var needed=(4-((all.length+1)%4))%4;
  for(var i=0;i<needed;i++)all.push(makeBlank());
  all.push(back);

  /* reading view */
  var rv=document.getElementById('read-view');
  rv.innerHTML='';
  for(var i=0;i<all.length;i++)rv.appendChild(all[i]);

  /* spreads view */
  var sv=document.getElementById('spread-view');
  sv.innerHTML='';
  var sheets=impose(all);
  var ns=sheets.length;
  for(var i=0;i<ns;i++){
    var s=sheets[i];
    var se=makeSpread(s.left,s.right);
    sv.appendChild(se);
    var cap=el('div','spread-caption');
    cap.textContent='File page '+(i+1)+' of '+ns+(s.center?' \u00b7 centerfold':'');
    sv.appendChild(cap);
  }
}
repaginate();
"""

    with open(outfile, 'w', encoding='utf-8') as f:
        f.write('<!DOCTYPE html>\n<html lang="en">\n<head>\n')
        f.write('<meta charset="UTF-8">\n')
        f.write(f'<title>{_html.escape(TITLE)}</title>\n')
        f.write(f'<script>const CFG={cfg};const ARTICLES={articles};const FEED_NAMES={feeds_json};</script>\n')
        f.write(f'<style>{CSS}</style>\n')
        f.write('</head>\n<body>\n')
        f.write('<div id="bar">\n')
        f.write('  <span class="brand">RSSPrint</span>\n')
        f.write('  <button id="btn-read" class="on" onclick="setMode(\'read\')">Reading</button>\n')
        f.write('  <button id="btn-spread" onclick="setMode(\'spread\')">Spreads</button>\n')
        f.write('  <span class="sep"></span>\n')
        f.write('  <button id="sty-np" class="on" onclick="setStyle(\'newspaper\')">Newspaper</button>\n')
        f.write('  <button id="sty-zn" onclick="setStyle(\'zine\')">Zine</button>\n')
        f.write('  <button id="sty-sp" onclick="setStyle(\'solarpunk\')">Solarpunk</button>\n')
        f.write('  <span class="sep"></span>\n')
        f.write('  <button id="sz-nm" class="on" onclick="setSize(\'normal\')">Normal</button>\n')
        f.write('  <button id="sz-lg" onclick="setSize(\'large\')">Large</button>\n')
        f.write('  <span class="sep"></span>\n')
        f.write('  <button onclick="doPrint()">Print</button>\n')
        f.write('  <span class="hint">Spreads: duplex \u00b7 flip on SHORT edge \u00b7 scale 100%</span>\n')
        f.write('</div>\n')
        f.write('<div id="read-view"></div>\n')
        f.write('<div id="spread-view"></div>\n')
        f.write(f'<script>{JS}</script>\n')
        f.write('</body>\n</html>\n')

# ── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    ensure_deps()
    feeds = load_feeds()

    all_items = []

    def loading(stdscr):
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_WHITE)
        h, w = stdscr.getmaxyx()
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        try: stdscr.addstr(0, 0, ' RSSPrint '.ljust(w))
        except: pass
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)
        try: stdscr.addstr(2, 2, 'Loading feeds...')
        except: pass
        stdscr.refresh()
        for i, feed in enumerate(feeds):
            try: stdscr.addstr(4 + i, 4, f'· {feed["name"]}...')
            except: pass
            stdscr.refresh()
            items = parse_feed(feed['name'], feed['url'])
            all_items.extend(items)
            try: stdscr.addstr(4 + i, 4, f'✓ {feed["name"]}: {len(items)} articles'.ljust(w - 6))
            except: pass
            stdscr.refresh()

    curses.wrapper(loading)

    if not all_items:
        print("No items fetched. Check your feeds.")
        sys.exit(1)

    selected = curses.wrapper(main_tui, all_items, feeds)

    if not selected:
        print("Cancelled.")
        return

    print(f"\nFetching full text + images for {len(selected)} articles...")
    for item in selected:
        print(f"  → {item['title'][:70]}")
        sys.stdout.flush()
        blocks = fetch_fulltext(item['link'])
        if not blocks:
            blocks = item.get('blocks', []) or [{'type': 'p', 'text': '[could not extract article text]'}]
        item['blocks'] = blocks
        img_count = sum(1 for b in blocks if b['type'] == 'img' and b.get('data_uri'))
        if img_count:
            print(f'     {img_count} image(s) dithered')

    outfile = TMPDIR / f"rssprint_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
    build_html(selected, outfile)
    print(f"done → {outfile}")
    open_file(outfile)


if __name__ == '__main__':
    main()