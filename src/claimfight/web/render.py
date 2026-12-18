"""Minimal, safe Markdown -> HTML for reports.

HTML is escaped FIRST; only a fixed set of constructs is then re-introduced (headings,
bold, bullets, [S#] citation anchors, arxiv.org links that already passed the output
filter). Report text can therefore never inject markup or script into the UI.
"""

from __future__ import annotations

import html
import re

_CITE = re.compile(r"\[(S\d+(?:\s*[,;]\s*S\d+)*)\]")
_ARXIV_URL = re.compile(r"https://arxiv\.org/abs/[0-9a-z.\-/]+v?\d*", re.I)


def md_to_html(md: str) -> str:
    out, in_list = [], False
    for raw in (md or "").splitlines():
        line = html.escape(raw.rstrip())
        line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        line = _CITE.sub(lambda m: "[" + ", ".join(
            f'<a class="cite" href="#src-{s.strip()}">{s.strip()}</a>' for s in re.split(r"[,;]", m.group(1))) + "]", line)
        line = _ARXIV_URL.sub(lambda m: f'<a href="{m.group(0)}" target="_blank" rel="noopener noreferrer">{m.group(0)}</a>', line)
        bullet = re.match(r"^\s*[-*]\s+(.*)", line)
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            item = bullet.group(1)
            sid = re.match(r"\[<a class=\"cite\" href=\"#src-(S\d+)\"", item)
            out.append(f'<li id="src-{sid.group(1)}">{item}</li>' if sid else f"<li>{item}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        h = re.match(r"^(#{1,4})\s+(.*)", line)
        if h:
            lvl = min(len(h.group(1)) + 1, 5)
            out.append(f"<h{lvl}>{h.group(2)}</h{lvl}>")
        elif line.strip() == "---":
            out.append("<hr>")
        elif line.strip():
            out.append(f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)
