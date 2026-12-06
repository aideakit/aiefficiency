"""Render every docs/diagrams/*.dot to <name>-light.svg and <name>-dark.svg.

Standard library only; needs Graphviz `dot` on PATH (or its path in the DOT environment variable).
Run from anywhere: python docs/diagrams/render.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT_STACK = "Segoe UI, Helvetica, Arial, sans-serif"

THEMES = {
    "light": {"TEXT": "#1f2328", "EDGE": "#57606a", "FILL": "#f6f8fa",
              "BLUE": "#0969da", "GREEN": "#1a7f37", "ORANGE": "#bc4c00", "RED": "#cf222e"},
    "dark": {"TEXT": "#e6edf3", "EDGE": "#8b949e", "FILL": "#161b22",
             "BLUE": "#4493f8", "GREEN": "#3fb950", "ORANGE": "#db6d28", "RED": "#f85149"},
}
TOKEN = re.compile(r"@([A-Z]+)@")


def themed(source: str, palette: dict[str, str]) -> str:
    def swap(match: re.Match) -> str:
        name = match.group(1)
        if name not in palette:
            raise KeyError(f"unknown colour placeholder @{name}@")
        return palette[name]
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
