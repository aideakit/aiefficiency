"""Locations of the program, its runtime state and the per-project config file (import-light).

HOME is the AIEFFICIENCY folder (state, knowledge, runtime live there). Deployed release copies
run from HOME/runtime/releases/<name>/ and get HOME from the AIEFF_HOME variable set by the launcher.
"""

from __future__ import annotations

import os
from pathlib import Path

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO = Path(_REPO)                       # where this code file lives (the repo, or a release copy)
_HOME = os.environ.get("AIEFF_HOME") or _REPO
HOME = Path(_HOME)
ENTRY = REPO / "bin" / "aieff.py"        # CLI entry in the repo
RUNTIME = HOME / "runtime"
LAUNCHER = RUNTIME / "aieff_hook.py"     # stable path used by all hook commands
CLI_LAUNCHER = RUNTIME / "aieff.py"      # stable path agents use for `aieff run|result|wait|plan|lesson`
PROJECT_CONFIG = ".aiefficiency.toml"


def state_dir() -> Path:
    """Runtime state (database, saved outputs, backups). Override with AIEFF_STATE_DIR."""
    return Path(state_dir_str())


def state_dir_str() -> str:
    return os.environ.get("AIEFF_STATE_DIR") or os.path.join(os.environ.get("AIEFF_HOME") or _HOME, "state")


def cwd_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path or "."))


def project_id(root: str) -> str:
    """Stable id of a project root; case-insensitive on Windows."""
    import hashlib

    norm = cwd_key(root)
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def disabled_flag_str() -> str:
    return os.path.join(os.environ.get("AIEFF_RUNTIME_CONTROL_DIR") or state_dir_str(), "DISABLED")


def disabled_flag() -> Path:
    return Path(disabled_flag_str())
