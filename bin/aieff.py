"""Entry point for hooks and the `aieff` CLI. Works with `python -I` (adds ../src explicitly)."""

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))


def _bind_state() -> None:
    home = os.environ.get("AIEFF_HOME") or REPO
    runtime = os.path.join(home, "runtime")
    independent = ("install", "uninstall", "deploy", "rollback", "restore-state", "doctor", "--help", "-h", "--version")
    if len(sys.argv) == 1 or sys.argv[1] in independent or not os.path.isfile(os.path.join(runtime, "current")):
        return
    from aiefficiency import runtime_launch, store

    runtime_launch.bind_state(runtime, home, repo_schema=store.SCHEMA_VERSION)

if __name__ == "__main__":
    if "_AIEFF_BATCH_CMDLINE" in os.environ:
        from aiefficiency.runtime_launch import reject_multiline_batch_arguments

        if reject_multiline_batch_arguments():
            sys.exit(2)
    try:
        _bind_state()
    except (OSError, RuntimeError) as exc:
        if sys.argv[1:2] != ["hook"]:
            from aiefficiency.runtime_launch import configure_cli_output

            configure_cli_output()
            print(f"error: {exc}", file=sys.stderr)
            sys.exit(2)
        sys.exit(0)
    if sys.argv[1:2] == ["hook"]:  # hot path: keep imports minimal
        from aiefficiency.hook import main as hook_main

        sys.exit(hook_main(sys.argv[2:]))
    from aiefficiency.cli import main

    sys.exit(main(sys.argv[1:]))
