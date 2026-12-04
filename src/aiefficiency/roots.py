"""Find the project root for a working directory (import-light: os only)."""

from __future__ import annotations

import os

ROOT_MARKERS = (
    ".aiefficiency.toml", "pyproject.toml", "package.json", "Cargo.toml",
    "go.mod", "AGENTS.md", "CLAUDE.md", ".hg", ".svn",
)


def find_root(start: str) -> tuple[str, str]:
    """Nearest folder with .git (kind 'git'), else nearest project marker, else start itself ('walk')."""
    p = os.path.abspath(start or ".")
    marker_root = None
    cur = p
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur, "git"
        if marker_root is None and any(os.path.exists(os.path.join(cur, m)) for m in ROOT_MARKERS):
            marker_root = cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return marker_root or p, "walk"


def nested_policy_roots(start: str, root: str, policy_file: str):
    """Yield directories with their own policy while walking toward the provisional Git root."""
    folder = os.path.abspath(start)
    stop = os.path.normcase(os.path.abspath(root))
    while os.path.normcase(folder) != stop:
        if os.path.isfile(os.path.join(folder, policy_file)):
            yield folder
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
