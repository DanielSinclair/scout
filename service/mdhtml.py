"""Minimal Markdown -> HTML for Scout's own generated docs (never user input). Port of worker/src/mdhtml.ts: headings
with ids, paragraphs, lists, fenced code, tables, blockquotes, inline code / bold / links. Everything is escaped."""
from __future__ import annotations

import html
import re

_BLOCK = re.compile(r"^(```|#{1,4}\s|\||>|\s*([-*]|\d+\.)\s)")
_LI = re.compile(r"^\s*([-*]|\d+\.)\s+(.*)$")


def slugify(s: str) -> str:
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", s.lower().replace("`", "")))


def _esc(s: str) -> str:
    return html.escape(s, quote=True)


_LINK = re.compile(r"\[!\[([^\]]*)\]\(((?:https://|/)[^)\s]*)\)\]\(((?:https?://|/)[^)\s]*)\)|\[([^\]]+)\]\(((?:https?://|/|#|mailto:)[^)\s]*)\)")


def _spans(s: str) -> str:
    out = []
    for part in re.split(r"(`[^`]+`)", s):
        if re.fullmatch(r"`[^`]+`", part):
            out.append(f"<code>{_esc(part[1:-1])}</code>")
        else:
            out.append(re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", _esc(part)))
    return "".join(out)


def _inline(s: str) -> str:
    """Links first (their text may hold code spans), then code spans and bold."""
    out, last = [], 0
    for m in _LINK.finditer(s):
        if m[3]:  # [![alt](image)](link): a thumbnail link (Scout's own pages only ever emit these)
            out.append(_spans(s[last:m.start()]) + f'<a class="thumb" href="{_esc(m[3])}"><img src="{_esc(m[2])}" alt="{_esc(m[1])}" loading="lazy" decoding="async"></a>')
        else:
            out.append(_spans(s[last:m.start()]) + f'<a href="{_esc(m[5])}">{_spans(m[4])}</a>')
        last = m.end()
    return "".join(out) + _spans(s[last:])


def md_to_html(md: str) -> tuple[str, list[dict]]:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    heads: list[dict] = []
    used: dict[str, int] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            lang = line[3:].strip()
            buf = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append(f"<pre{f' data-lang={chr(34)}{_esc(lang)}{chr(34)}' if lang else ''}><code>{_esc(chr(10).join(buf))}</code></pre>")
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            text, lvl = m[2].strip(), len(m[1])
            hid = slugify(text) or "section"
            n = used.get(hid, 0)
            used[hid] = n + 1
            if n:
                hid = f"{hid}-{n}"
            heads.append({"level": lvl, "text": text.replace("`", ""), "id": hid})
            out.append(f'<h{lvl} id="{hid}">{_inline(text)} <a class="anchor" href="#{hid}" aria-label="Link to this section">#</a></h{lvl}>')
            i += 1
            continue
        if line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", re.sub(r"^\||\|$", "", lines[i].strip()))]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            head, body = rows[0], rows[1:]
            out.append('<div class="table"><table><thead><tr>' + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in body) + "</tbody></table></div>")
            continue
        if re.match(r"^>\s?", line):
            buf = []
            while i < len(lines) and re.match(r"^>\s?", lines[i]):
                buf.append(re.sub(r"^>\s?", "", lines[i]))
                i += 1
            out.append(f"<blockquote>{_inline(' '.join(buf))}</blockquote>")
            continue
        m = _LI.match(line)
        if m:
            tag = "ol" if m[1][0].isdigit() else "ul"
            items: list[str] = []
            while i < len(lines):
                mm = _LI.match(lines[i])
                if mm:
                    items.append(mm[2])
                elif re.match(r"^\s{2,}\S", lines[i]) and items:
                    items[-1] += " " + lines[i].strip()
                else:
                    break
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(t)}</li>" for t in items) + f"</{tag}>")
            continue
        if not line.strip():
            i += 1
            continue
        buf = []
        while i < len(lines) and lines[i].strip() and not _BLOCK.match(lines[i]):
            buf.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_inline(' '.join(buf))}</p>")
    return "\n".join(out), heads
