"""Render every docs/diagrams/*.dot to <name>-light.svg and <name>-dark.svg.

Standard library only; needs Graphviz `dot` on PATH (or its path in the DOT environment variable).
Run from anywhere: python docs/diagrams/render.py

Besides plain DOT, the sources use three shorthands that this script expands before Graphviz sees them:
- `@NAME@` is a colour of the current theme (see THEMES);
- `card="Title|detail line|detail line"` is a node label with a bold title and smaller, muted detail lines;
- `tone=X` colours a node by meaning: B AIEFFICIENCY, G good outcome, A wait or advice, R problem,
  V agent, N other, Q a question (an outline on the page colour).
"""

from __future__ import annotations

import html
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT_STACK = "Segoe UI, Helvetica, Arial, sans-serif"

# One palette for every diagram, close to GitHub's own colours so the SVGs sit well on its light and dark pages.
# Node colours carry meaning: B = AIEFFICIENCY itself, G = a good outcome, A = a wait or advice,
# R = a problem, V = an agent, N = everything else. Each has a soft fill and a matching border.
# A question is drawn as an outline on the page colour (BG), so it reads apart from the filled steps.
THEMES = {
    "light": {"BG": "#ffffff", "TEXT": "#1f2328", "MUTED": "#59636e", "EDGE": "#8c959f",
              "NFILL": "#f6f8fa", "NLINE": "#d1d9e0", "BFILL": "#ddf4ff", "BLINE": "#54aeff",
              "GFILL": "#dafbe1", "GLINE": "#4ac26b", "AFILL": "#fff8c5", "ALINE": "#d4a72c",
              "RFILL": "#ffebe9", "RLINE": "#ff8182", "VFILL": "#fbefff", "VLINE": "#c297ff"},
    "dark": {"BG": "#0d1117", "TEXT": "#e6edf3", "MUTED": "#9198a1", "EDGE": "#656c76",
             "NFILL": "#151b23", "NLINE": "#3d444d", "BFILL": "#132339", "BLINE": "#316dca",
             "GFILL": "#12261e", "GLINE": "#347d39", "AFILL": "#272115", "ALINE": "#9e6a03",
             "RFILL": "#301b1f", "RLINE": "#c93c37", "VFILL": "#241f39", "VLINE": "#8957e5"},
}
TOKEN = re.compile(r"@([A-Z]+)@")
CARD = re.compile(r'\bcard="([^"]*)"')
TONE = re.compile(r"\btone=([A-Z])\b")
TONES = "BGARVN"


def card(match: re.Match) -> str:
    title, *details = [html.escape(part.strip(), quote=False) for part in match.group(1).split("|")]
    rows = f"<tr><td><b>{title}</b></td></tr>"
    if details:
        rows += f'<tr><td><font point-size="11" color="@MUTED@">{"<br/>".join(details)}</font></td></tr>'
    return f'label=<<table border="0" cellborder="0" cellspacing="1" cellpadding="0">{rows}</table>>'


def tone(match: re.Match) -> str:
    name = match.group(1)
    if name == "Q":
        return 'fillcolor="@BG@", color="@NLINE@"'
    if name not in TONES:
        raise KeyError(f"unknown tone={name}")
    return f'fillcolor="@{name}FILL@", color="@{name}LINE@"'


def themed(source: str, palette: dict[str, str]) -> str:
    def swap(match: re.Match) -> str:
        name = match.group(1)
        if name not in palette:
            raise KeyError(f"unknown colour placeholder @{name}@")
        return palette[name]
    source = TONE.sub(tone, CARD.sub(card, source))
    return TOKEN.sub(swap, source)


def clean(svg: str) -> str:
    """Drop comments, the DOCTYPE (an external DTD reference) and the XML prolog; set the font stack."""
    svg = re.sub(r"<!--.*?-->\s*", "", svg, flags=re.DOTALL)
    svg = re.sub(r"<!DOCTYPE[^>]*>\s*", "", svg, flags=re.DOTALL)
    svg = re.sub(r"<\?xml[^>]*\?>\s*", "", svg)
    svg = svg.replace('font-family="Segoe UI"', f'font-family="{FONT_STACK}"')
    svg = svg.replace('fill="transparent"', 'fill="none"')
    svg = re.sub(r'\s+xmlns:xlink="[^"]*"', "", svg)
    if re.search(r"<script|xlink:href|\bhref=|[A-Za-z]:\\\\", svg):
        raise ValueError("SVG contains a script, a link or an absolute path")
    return svg.strip() + "\n"


def render(dot_file: Path, dot: str) -> list[Path]:
    source = dot_file.read_text(encoding="utf-8")
    written = []
    for theme, palette in THEMES.items():
        result = subprocess.run([dot, "-Tsvg"], input=themed(source, palette).encode("utf-8"),
                                capture_output=True, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"{dot_file.name} ({theme}): {result.stderr.decode('utf-8', 'replace')}")
        target = HERE / f"{dot_file.stem}-{theme}.svg"
        target.write_bytes(clean(result.stdout.decode("utf-8")).encode("utf-8"))
        written.append(target)
    return written


def main() -> int:
    dot = os.environ.get("DOT", "dot")
    sources = sorted(HERE.glob("*.dot"))
    if not sources:
        print("no .dot files found", file=sys.stderr)
        return 1
    for dot_file in sources:
        for target in render(dot_file, dot):
            print(target.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
