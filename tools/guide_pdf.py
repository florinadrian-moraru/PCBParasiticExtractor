"""USER_GUIDE.md -> USER_GUIDE.pdf: a print layout (cover, contents with page links, numbered pages, PDF
bookmarks) made with the headless Edge / Chrome the operating-point report uses.

    python tools/guide_pdf.py [USER_GUIDE.md] [USER_GUIDE.pdf] [--html]

The Markdown reader here covers what the guide uses (headings, paragraphs, nested lists, tables, fenced code,
quotes, images, links, bold / italic / code), so no Markdown package is needed. --html keeps the HTML beside
the PDF for a look in a browser. Run it after every change of the guide, before a release.
"""
from __future__ import annotations

import datetime
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ------------------------------------------------------------------------------------------------- inline


def slug(text: str) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens."""
    t = re.sub(r"<[^>]+>", "", text).strip().lower()
    t = re.sub(r"[^\w\- ]", "", t, flags=re.UNICODE)
    return t.replace(" ", "-")


_ESC = "\\`*_{}[]()#+-.!|<>~"


def inline(text: str) -> str:
    """Markdown inline -> HTML; everything else is escaped (the guide writes <run>, <board> as plain text)."""
    keep = []

    def stash(s: str) -> str:
        keep.append(s)
        return f"\x00{len(keep) - 1}\x00"
    # code spans first (a backslash in them is literal; \| is a pipe escaped for the table), then escapes
    text = re.sub(r"`([^`]+)`", lambda m: stash(f"<code>{html.escape(m.group(1).replace(chr(92) + '|', '|'))}</code>"),
                  text)
    text = re.sub(r"\\([" + re.escape(_ESC) + r"])", lambda m: stash(html.escape(m.group(1))), text)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)",
                  lambda m: stash(f'<img src="{html.escape(m.group(2))}" alt="{html.escape(m.group(1))}">'), text)

    def link(m):
        label, url = m.group(1), m.group(2)
        return stash(f'<a href="{html.escape(url)}">') + label + stash("</a>")
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)
    text = re.sub(r"(?<![\w/])(https?://[^\s<>()]+[^\s<>().,;:])", lambda m: stash(
        f'<a href="{html.escape(m.group(1))}">{html.escape(m.group(1))}</a>'), text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    text = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"<em>\1</em>", text)
    while "\x00" in text:
        text = re.sub(r"\x00(\d+)\x00", lambda m: keep[int(m.group(1))], text)
    return text


# ------------------------------------------------------------------------------------------------- blocks

_LIST = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")


def _split_row(line: str) -> list:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells, cur, i = [], "", 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line):
            cur += line[i:i + 2]
            i += 2
            continue
        if line[i] == "|":
            cells.append(cur.strip())
            cur = ""
        else:
            cur += line[i]
        i += 1
    cells.append(cur.strip())
    return cells


def _list_html(items: list) -> str:
    """items: [(indent, marker, text lines)] -> nested <ul>/<ol>."""
    out, stack = [], []                           # stack of (indent, tag)
    for ind, mark, lines in items:
        tag = "ol" if mark[0].isdigit() else "ul"
        while stack and ind < stack[-1][0]:
            out.append(f"</li></{stack.pop()[1]}>")
        if stack and ind > stack[-1][0]:
            out.append(f"<{tag}>")
            stack.append((ind, tag))
        elif stack and ind == stack[-1][0]:
            out.append("</li>")
            if stack[-1][1] != tag:
                out.append(f"</{stack.pop()[1]}><{tag}>")
                stack.append((ind, tag))
        else:
            start = int(re.match(r"\d+", mark).group()) if tag == "ol" else 1
            out.append(f"<{tag}" + (f' start="{start}"' if start != 1 else "") + ">")
            stack.append((ind, tag))
        out.append("<li>" + inline(" ".join(lines)))
    while stack:
        out.append(f"</li></{stack.pop()[1]}>")
    return "".join(out)


def to_html(md: str) -> tuple:
    """(body html, [(level, id, text)] of the headings)."""
    lines = md.replace("\r\n", "\n").split("\n")
    out, heads, i, n = [], [], 0, len(lines)
    used = {}
    while i < n:
        ln = lines[i]
        s = ln.strip()
        if not s:
            i += 1
            continue
        if s.startswith("```"):
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            code = lines[i + 1:j]
            width = max((len(c.expandtabs()) for c in code), default=1)
            size = max(6.0, min(8.3, 455.0 / (0.6 * width)))      # the longest line fits the page width
            out.append(f'<pre style="font-size:{size:.2f}pt"><code>' + html.escape("\n".join(code)) + "</code></pre>")
            i = j + 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", ln)
        if m:
            lvl, text = len(m.group(1)), m.group(2)
            hid = slug(inline(text))
            if hid in used:
                used[hid] += 1
                hid = f"{hid}-{used[hid]}"
            else:
                used[hid] = 0
            heads.append((lvl, hid, text))
            out.append(f'<h{lvl} id="{hid}">{inline(text)}</h{lvl}>')
            i += 1
            continue
        if re.fullmatch(r"-{3,}|\*{3,}|_{3,}", s):
            out.append("<hr>")
            i += 1
            continue
        if s.startswith("|") and i + 1 < n and re.fullmatch(r"\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?",
                                                            lines[i + 1].strip()):
            head = _split_row(ln)
            aligns = []
            for c in _split_row(lines[i + 1]):
                c = c.strip()
                aligns.append("center" if c.startswith(":") and c.endswith(":") else
                              "right" if c.endswith(":") else "")
            rows, j = [], i + 2
            while j < n and lines[j].strip().startswith("|"):
                rows.append(_split_row(lines[j]))
                j += 1
            al = lambda k: f' style="text-align:{aligns[k]}"' if k < len(aligns) and aligns[k] else ""
            t = ["<table><thead><tr>" + "".join(f"<th{al(k)}>{inline(c)}</th>" for k, c in enumerate(head))
                 + "</tr></thead><tbody>"]
            for r in rows:
                t.append("<tr>" + "".join(f"<td{al(k)}>{inline(c)}</td>" for k, c in enumerate(r)) + "</tr>")
            out.append("".join(t) + "</tbody></table>")
            i = j
            continue
        if s.startswith(">"):
            q = []
            while i < n and lines[i].strip().startswith(">"):
                q.append(lines[i].strip()[1:].strip())
                i += 1
            out.append("<blockquote><p>" + inline(" ".join(q)) + "</p></blockquote>")
            continue
        m = re.fullmatch(r"!\[([^\]]*)\]\(([^)\s]+)\)", s)
        if m:
            out.append(f'<figure><img src="{html.escape(m.group(2))}" alt="{html.escape(m.group(1))}">'
                       f"<figcaption>{inline(m.group(1))}</figcaption></figure>")
            i += 1
            continue
        if _LIST.match(ln):
            items = []
            while i < n:
                cur = lines[i]
                mm = _LIST.match(cur)
                if mm:
                    items.append((len(mm.group(1).expandtabs()), mm.group(2), [mm.group(3)]))
                    i += 1
                    continue
                if cur.strip() and (cur.startswith("  ") or cur.startswith("\t")) and items:
                    items[-1][2].append(cur.strip())   # continuation of the item
                    i += 1
                    continue
                if not cur.strip() and i + 1 < n and _LIST.match(lines[i + 1]) and \
                        (lines[i + 1].startswith(" ") or _LIST.match(lines[i + 1]).group(2)[0].isdigit()
                         == items[-1][1][0].isdigit()):
                    i += 1                              # a blank line inside the same list
                    continue
                break
            out.append(_list_html(items))
            continue
        para = []
        while i < n and lines[i].strip() and not re.match(r"^(#{1,6}\s|```|\||>|\s*([-*+]|\d+[.)])\s)",
                                                          lines[i]) \
                and not re.fullmatch(r"-{3,}", lines[i].strip()):
            para.append(lines[i].strip())
            i += 1
        if not para:                                   # a line no rule took: keep it as text
            para, i = [s], i + 1
        text = " ".join(para)
        lead = re.match(r"^\*\*([^*]+)\*\*", text)
        out.append(f'<p class="lead">' if lead else "<p>")
        out[-1] += inline(text) + "</p>"
    return "\n".join(out), heads


# ------------------------------------------------------------------------------------------------- page

CSS = r"""
@page { size: A4; margin: 20mm 17mm 20mm 17mm;
  @bottom-center { content: counter(page); font: 9pt "Segoe UI", Arial, sans-serif; color: #667; }
  @top-right { content: "PCB Parasitic Extractor - User Guide"; font: 8.5pt "Segoe UI", Arial, sans-serif;
               color: #99a; } }
@page :first { @bottom-center { content: none; } @top-right { content: none; } }
html { font-family: "Segoe UI", "Calibri", Arial, sans-serif; font-size: 10pt; line-height: 1.45; color: #1d2330; }
body { margin: 0; }
p { margin: 0 0 7pt 0; text-align: left; orphans: 3; widows: 3; }
p.lead strong:first-child { color: #12355b; }
h1, h2, h3, h4 { color: #12355b; line-height: 1.2; break-after: avoid; page-break-after: avoid; }
h1 { font-size: 22pt; margin: 0 0 10pt 0; }
h2 { font-size: 16.5pt; margin: 0 0 10pt 0; padding-bottom: 4pt; border-bottom: 2px solid #2f6db5;
     break-before: page; page-break-before: always; }
h3 { font-size: 12.5pt; margin: 16pt 0 6pt 0; padding-left: 7pt; border-left: 4px solid #2f6db5; }
h4 { font-size: 11pt; margin: 12pt 0 5pt 0; }
a { color: #1f5fa8; text-decoration: none; }
code { font-family: "Cascadia Mono", Consolas, monospace; font-size: 8.8pt; background: #eef2f7;
       padding: 0 1.5pt; border-radius: 3px; overflow-wrap: anywhere; }
pre { background: #f4f6f9; border: 1px solid #d7dde6; border-left: 4px solid #2f6db5; border-radius: 4px;
      padding: 7pt 9pt; font-size: 8.3pt; line-height: 1.35; white-space: pre; overflow: hidden;
      break-inside: avoid; }
pre code { background: none; padding: 0; font-size: inherit; }
ul, ol { margin: 0 0 7pt 0; padding-left: 17pt; }
li { margin: 2pt 0; }
li > ul, li > ol { margin: 2pt 0 2pt 0; }
table { border-collapse: collapse; width: 100%; margin: 5pt 0 10pt 0; font-size: 8.8pt; line-height: 1.35; }
thead { display: table-header-group; }
th { background: #12355b; color: #fff; text-align: left; padding: 4pt 6pt; font-weight: 600; }
td { border-bottom: 1px solid #d7dde6; padding: 4pt 6pt; vertical-align: top; }
tr { break-inside: avoid; page-break-inside: avoid; }
tbody tr:nth-child(even) td { background: #f5f8fb; }
td:first-child { font-weight: 600; color: #12355b; min-width: 22mm; }
blockquote { margin: 8pt 0; padding: 6pt 10pt; background: #fff7e6; border-left: 4px solid #e0a030;
             border-radius: 3px; }
blockquote p { margin: 0; }
hr { display: none; }
figure { margin: 8pt 0 12pt 0; text-align: center; break-inside: avoid; }
figure img { max-width: 100%; max-height: 120mm; border: 1px solid #ccd3dd; border-radius: 3px; }
figcaption { font-size: 8.5pt; color: #556; margin-top: 4pt; font-style: italic; }
img { max-width: 100%; }
/* cover */
.cover { height: 247mm; display: flex; flex-direction: column; justify-content: center; }
.cover .band { background: linear-gradient(135deg, #12355b, #2f6db5); color: #fff; padding: 26mm 16mm;
               border-radius: 6px; }
.cover h1 { color: #fff; font-size: 30pt; margin: 0 0 6pt 0; border: none; }
.cover .sub { font-size: 14pt; opacity: 0.92; }
.cover .what { margin-top: 18mm; font-size: 11pt; color: #2a3346; line-height: 1.6; }
.cover .meta { margin-top: 14mm; font-size: 9.5pt; color: #667; }
/* contents */
.toc { break-before: page; page-break-before: always; }
.toc h2 { break-before: auto; page-break-before: auto; }
.toc ol { list-style: none; padding-left: 0; margin: 0; }
.toc li { margin: 0; }
.toc li.l2 { font-weight: 600; margin-top: 6pt; font-size: 10.5pt; }
.toc li.l3 { padding-left: 14pt; font-size: 9.5pt; }
.toc a { color: #1d2330; display: flex; align-items: baseline; }
.toc a .t { flex: 0 1 auto; }
.toc a .dots { flex: 1 1 auto; border-bottom: 1px dotted #9aa4b4; margin: 0 5pt; min-width: 8mm; }
.toc a .pg { white-space: nowrap; min-width: 7mm; text-align: right; }
"""


def build_html(md_path: str, pages: dict = None) -> str:
    """pages: {heading id: page} from a first print (app: the contents get their page numbers)."""
    md = open(md_path, encoding="utf-8").read()
    body, heads = to_html(md)
    # the guide's own title and its hand-made Contents are replaced by the cover and the generated contents
    body = re.sub(r'^<h1 id="[^"]*">.*?</h1>\n', "", body, count=1)
    m = re.search(r'<h2 id="contents">Contents</h2>\n(.*?)(?=<h2 )', body, re.S)
    if m:
        body = body[:m.start()] + body[m.end():]
    intro, rest = body.split("<h2 ", 1) if "<h2 " in body else (body, "")
    rest = "<h2 " + rest if rest else ""
    toc = ['<div class="toc"><h2 id="toc">Contents</h2><ol>']
    for lvl, hid, text in heads:
        if lvl in (2, 3) and hid != "contents":
            pg = (pages or {}).get(hid, "")
            toc.append(f'<li class="l{lvl}"><a href="#{hid}"><span class="t">{inline(text)}</span>'
                       f'<span class="dots"></span><span class="pg">{pg}</span></a></li>')
    toc.append("</ol></div>")
    try:
        from app.version import __version__ as ver
    except Exception:                                   # noqa: BLE001
        ver = "?"
    cover = (f'<section class="cover"><div class="band"><h1>PCB Parasitic Extractor</h1>'
             f'<div class="sub">User Guide</div></div>'
             f'<div class="what">{intro}</div>'
             f'<div class="meta">Version {html.escape(ver)} &middot; {datetime.date.today():%d %B %Y} &middot; '
             f'github.com/florinadrian-moraru/PCBParasiticExtractor</div></section>')

    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>PCB Parasitic Extractor - User Guide"
            f"</title><style>{CSS}</style></head><body>{cover}{''.join(toc)}{rest}</body></html>")


def print_pdf(html_path: str, pdf_path: str) -> None:
    from app.op_report_pdf import find_browsers
    last = "no Edge / Chrome found"
    for br in find_browsers():
        prof = tempfile.mkdtemp(prefix="pcbx_guide_")
        try:
            r = subprocess.run([br, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                                f"--user-data-dir={prof}", "--no-pdf-header-footer", "--generate-pdf-document-outline",
                                "--virtual-time-budget=5000", f"--print-to-pdf={pdf_path}",
                                "file:///" + os.path.abspath(html_path).replace("\\", "/")],
                               capture_output=True, text=True, timeout=300)
            last = (r.stderr or "")[-400:]
        except (OSError, subprocess.SubprocessError) as exc:
            last = str(exc)
        finally:
            shutil.rmtree(prof, ignore_errors=True)
        if os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 10000:
            return
    raise SystemExit(f"no PDF written: {last}")


def heading_pages(pdf_path: str, heads: list) -> dict:
    """{heading id: page} from the PDF's bookmarks (written in document order, one per heading)."""
    from pypdf import PdfReader
    rd = PdfReader(pdf_path)
    flat = []

    def walk(items):
        for it in items:
            if isinstance(it, list):
                walk(it)
            else:
                flat.append((re.sub(r"\s+", " ", it.title).strip(), rd.get_destination_page_number(it) + 1))
    walk(rd.outline)
    # Chromium doubles some titles ("TitleTitle") and drops the space at a line wrap: compare without spaces
    out, k = {}, 0
    for _lvl, hid, text in heads:
        want = re.sub(r"\s+", "", plain(text))
        for q in range(k, len(flat)):
            got = re.sub(r"\s+", "", flat[q][0])
            if got == want or got == want * 2:
                out[hid], k = flat[q][1], q + 1
                break
    return out


def plain(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", inline(text)))).strip()


def rewrite_outline(pdf_path: str, heads: list, pages: dict) -> None:
    """The bookmarks again from the guide's headings (Chromium's have doubled or run-together titles)."""
    import logging
    from pypdf import PdfWriter
    from pypdf.generic import NameObject
    logging.getLogger("pypdf").setLevel(logging.ERROR)        # Chromium's trailer size: harmless
    wr = PdfWriter(clone_from=pdf_path)
    if "/Outlines" in wr._root_object:
        del wr._root_object[NameObject("/Outlines")]
    parents = {}
    wr.add_outline_item("Contents", 1)
    for lvl, hid, text in heads:
        if lvl < 2 or lvl > 4 or hid not in pages or hid == "contents":
            continue
        par = next((parents[q] for q in range(lvl - 1, 1, -1) if q in parents), None)
        parents[lvl] = wr.add_outline_item(plain(text), pages[hid] - 1, parent=par)
        for q in [q for q in parents if q > lvl]:
            del parents[q]
    wr.page_mode = "/UseOutlines"
    tmp = pdf_path + ".tmp"
    with open(tmp, "wb") as fh:
        wr.write(fh)
    os.replace(tmp, pdf_path)


def main(argv=None) -> int:
    args = [a for a in (argv if argv is not None else sys.argv[1:]) if not a.startswith("--")]
    keep = "--html" in (argv if argv is not None else sys.argv[1:])
    md = args[0] if args else os.path.join(ROOT, "USER_GUIDE.md")
    pdf = args[1] if len(args) > 1 else os.path.splitext(md)[0] + ".pdf"
    hp = os.path.join(os.path.dirname(os.path.abspath(md)), "_guide_print.html")   # beside it: images resolve
    _body, heads = to_html(open(md, encoding="utf-8").read())
    try:
        pages = None
        for _pass in range(2):                          # 1: without page numbers; 2: with those of pass 1
            with open(hp, "w", encoding="utf-8") as fh:
                fh.write(build_html(md, pages))
            if os.path.exists(pdf):
                os.remove(pdf)
            print_pdf(hp, pdf)
            pages = heading_pages(pdf, heads)
        rewrite_outline(pdf, heads, pages)
        missing = [h for _l, h, _t in heads if _l in (2, 3) and h not in pages and h != "contents"]
        if missing:
            print("contents without a page number:", ", ".join(missing))
    finally:
        if keep:
            shutil.copy(hp, os.path.splitext(pdf)[0] + ".html")
        os.remove(hp)
    print(f"{pdf}: {os.path.getsize(pdf) / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
