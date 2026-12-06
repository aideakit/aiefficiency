"""Draw the benchmark charts of this folder from the CSV files in data/.

Python 3.11+ standard library only. Run from any folder:

    python make_charts.py

Writes <name>-light.svg and <name>-dark.svg next to this script for each chart.
"""
from __future__ import annotations

import csv
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
FONT = "Segoe UI, Helvetica, Arial, sans-serif"
MACHINE = "8-core/16-thread Windows 11 desktop"

THEMES = {
    "light": {"text": "#1f2328", "muted": "#57606a", "axis": "#57606a", "grid": "#d0d7de", "blue": "#0969da",
              "green": "#1a7f37", "orange": "#bc4c00", "red": "#cf222e"},
    "dark": {"text": "#e6edf3", "muted": "#8b949e", "axis": "#8b949e", "grid": "#30363d", "blue": "#4493f8",
             "green": "#3fb950", "orange": "#db6d28", "red": "#f85149"},
}


def rows(name: str) -> list[dict]:
    with open(DATA / name, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def fnum(x: float, digits: int = 0) -> str:
    return f"{x:,.{digits}f}"


def day(iso: str) -> str:
    """2026-11-26 -> 26 Nov 2026."""
    y, m, d = iso.split("-")
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{int(d)} {months[int(m) - 1]} {y}"


class Svg:
    def __init__(self, width: int, height: int, theme: dict, title: str, desc: str):
        self.w, self.h, self.t = width, height, theme
        self.parts = [
            (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'font-family="{FONT}" role="img" aria-labelledby="t d">'),
            f'<title id="t">{escape(title)}</title>',
            f'<desc id="d">{escape(desc)}</desc>',
        ]

    def text(self, x, y, s, size=13, color="text", weight=400, anchor="start", italic=False):
        fill = self.t.get(color, color)
        style = ' font-style="italic"' if italic else ""
        self.parts.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
                          f'text-anchor="{anchor}"{style}>{escape(s)}</text>')

    def rect(self, x, y, w, h, color, opacity=1.0, rx=2, stroke=None, dash=False):
        fill = self.t.get(color, color)
        extra = ""
        if stroke:
            extra = f' stroke="{self.t.get(stroke, stroke)}" stroke-width="1.5"'
            if dash:
                extra += ' stroke-dasharray="4 3"'
        self.parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w, 0):.1f}" height="{h:.1f}" rx="{rx}" '
                          f'fill="{fill}" fill-opacity="{opacity}"{extra}/>')

    def line(self, x1, y1, x2, y2, color="grid", width=1.0, dash=False):
        d = ' stroke-dasharray="3 3"' if dash else ""
        self.parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                          f'stroke="{self.t.get(color, color)}" stroke-width="{width}"{d}/>')

    def badge(self, label: str, color: str):
        w = 9 + 7.6 * len(label)
        x = self.w - 24 - w
        self.rect(x, 18, w, 22, color, opacity=0.14, rx=11, stroke=color)
        self.text(x + w / 2, 33.5, label, size=11.5, color=color, weight=700, anchor="middle")

    def header(self, title: str, subtitle: list[str], badge: str, badge_color: str):
        self.text(24, 34, title, size=18, weight=700)
        for i, s in enumerate(subtitle):
            self.text(24, 56 + 18 * i, s, size=12.5, color="muted")
        self.badge(badge, badge_color)

    def footer(self, lines: list[str]):
        for i, s in enumerate(lines):
            self.text(24, self.h - 14 - 18 * (len(lines) - 1 - i), s, size=12.5, color="muted")

    def save(self, path: Path):
        path.write_text("\n".join(self.parts + ["</svg>"]) + "\n", encoding="utf-8")


def axis_x(svg: Svg, x0: float, x1: float, y_top: float, y_bot: float, vmax: float, step: float, unit: str):
    v = 0.0
    while v <= vmax + 1e-9:
        x = x0 + (x1 - x0) * v / vmax
        svg.line(x, y_top, x, y_bot, "grid")
        svg.text(x, y_bot + 16, fnum(v), size=11.5, color="muted", anchor="middle")
        v += step
    svg.line(x0, y_bot, x1, y_bot, "axis")
    svg.text(x1, y_bot + 32, unit, size=11.5, color="muted", anchor="end")


# ------------------------------------------------------------------------------------------------ chart 1
def queue_replay(theme_name: str, theme: dict):
    data = {r["rule"]: r for r in rows("queue_replay_rules.csv")}
    order = [
        ("pre-1.8.6 rule: full checks first, then FIFO", "Before 1.8.6: full checks first"),
        ("plain FIFO", "Plain first-come, first-served"),
        ("1.8.6 rules, durations from earlier runs only", "1.8.6, durations from history only"),
        ("1.8.6 rules, agents declare durations (--expect)", "1.8.6, agents declare durations"),
    ]
    recorded = data["recorded waits that day (completed jobs only; no simulation)"]
    jobs = rows("queue_replay_jobs.csv")
    run_total = sum(float(j["run_min"]) for j in jobs)
    model_done = sum(float(j["sim_wait_pre186_min"]) for j in jobs if j["cancelled_while_queued"] == "no")
    w, h = 960, 400
    svg = Svg(w, h, theme, "Machine-slot queue replay: total and longest wait by queue rule",
              "Simulation on 33 recorded heavy jobs of 6 Dec 2026. Total wait summed over all jobs and agents: "
              + "; ".join(f"{lab} {fnum(float(data[k]['total_wait_min']))} min, longest {fnum(float(data[k]['max_wait_min']))} min"
                          for k, lab in order) + ".")
    svg.header("Machine-slot queue replay: wait by queue rule",
               [(f"{len(jobs)} heavy jobs from two projects, 03:30-11:00 on 6 Dec 2026, {fnum(run_total)} min of work; "
                "one slot, recorded arrival times and run times."),
                "The total is summed over jobs that waited in parallel for different agents: it is not one person's time."],
               "SIMULATION", "orange")
    top, row_h, bar_h = 118, 46, 22
    lab_x, p1x0, p1x1, p2x0, p2x1 = 24, 300, 640, 690, 930
    svg.text(p1x0, top - 12, "Total wait of all jobs (min, summed)", size=12.5, weight=600)
    svg.text(p2x0, top - 12, "Longest wait of one job (min)", size=12.5, weight=600)
    y_bot = top + row_h * len(order)
    axis_x(svg, p1x0, p1x1, top, y_bot, 1000, 200, "minutes")
    axis_x(svg, p2x0, p2x1, top, y_bot, 140, 20, "minutes")
    for i, (key, lab) in enumerate(order):
        r = data[key]
        y = top + row_h * i + (row_h - bar_h) / 2
        best = i == 3
        svg.text(lab_x, y + 15.5, lab, size=13, weight=700 if best else 400)
        tot, mx = float(r["total_wait_min"]), float(r["max_wait_min"])
        op = 1.0 if best else 0.55
        bw = (p1x1 - p1x0) * tot / 1000
        svg.rect(p1x0, y, bw, bar_h, "orange", op)
        svg.text(p1x0 + bw + 6, y + 15.5, fnum(tot), size=12.5, weight=600)
        bw2 = (p2x1 - p2x0) * mx / 140
        svg.rect(p2x0, y, bw2, bar_h, "orange", op)
        svg.text(p2x0 + bw2 + 6, y + 15.5, fnum(mx), size=12.5, weight=600)
    svg.footer([
        ("1.8.6 lets one job of up to 2 min run beside a holder of 30 min or more, but only when both durations are known; "
        "the best row assumes every agent declares them."),
        (f"Not modelled: the slowdown a side job causes to the holder. Model check, {recorded['jobs']} completed jobs under "
        f"the old rule: {fnum(model_done)} min modelled, {fnum(float(recorded['total_wait_min']))} min recorded."),
    ])
    svg.save(HERE / f"queue-replay-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 2
def hook_latency(theme_name: str, theme: dict):
    bench = [r for r in rows("hook_latency_bench.csv") if r["bench_date"] == "2026-12-06"]
    calls = ["Before an ordinary command", "After an ordinary command", "Before a check command",
             "After a recorded check", "Session start"]
    rels = [("1.5.5", 0.30), ("1.5.6", 0.6), ("1.8.7", 1.0)]
    val = {(r["release"], r["hook_call"]): float(r["p50_ms"]) for r in bench}
    n = bench[0]["n"]
    w, h = 960, 530
    desc = "; ".join(f"{c}: " + ", ".join(f"{rel} {fnum(val[(rel, c)], 1)} ms" for rel, _ in rels) for c in calls)
    svg = Svg(w, h, theme, "Hook call time from launch to exit, median, releases 1.5.5, 1.5.6 and 1.8.7", desc + ".")
    svg.header("Hook call time, launch to exit (median, ms)",
               [(f"Paired bench on 6 Dec 2026: n = {n} calls per release and scenario, releases rotated every round, "
                "each with its own copy of one state database."),
                f"{MACHINE}; other agents were working on the machine at the same time. No model calls."],
               "MEASURED", "blue")
    top, grp_h, bar_h = 110, 62, 16
    x0, x1 = 300, 880
    vmax = 300
    y_bot = top + grp_h * len(calls)
    axis_x(svg, x0, x1, top, y_bot, vmax, 50, "milliseconds")
    for i, c in enumerate(calls):
        gy = top + grp_h * i + 6
        svg.text(24, gy + 28, c, size=13)
        for j, (rel, op) in enumerate(rels):
            y = gy + j * (bar_h + 2)
            v = val[(rel, c)]
            bw = (x1 - x0) * min(v, vmax) / vmax
            svg.rect(x0, y, bw, bar_h, "red", op)
            svg.text(x0 + bw + 6, y + 12.5, f"{rel}  {fnum(v, 0)}", size=11.5, color="text" if j == 2 else "muted",
                     weight=600 if j == 2 else 400)
    pre = {rel: val[(rel, calls[0])] + val[(rel, calls[1])] for rel, _ in rels}
    svg.footer([
        "Each hook call starts a Python process. An ordinary command gets one call before and one after it: "
        + ", ".join(f"{rel} {fnum(pre[rel])} ms" for rel, _ in rels) + " per command.",
        "Lighter bars are older releases. Check commands cost more because their hooks take a snapshot of the project files.",
    ])
    svg.save(HERE / f"hook-latency-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 3
def full_series(theme_name: str, theme: dict):
    runs = rows("full_run_series.csv")
    total = sum(float(r["wall_min"]) for r in runs)
    red = sum(float(r["wall_min"]) for r in runs if r["outcome"] != "passed")
    flaky = sum(float(r["wall_min"]) for r in runs if "flaky" in r["outcome"])
    w, h = 960, 420
    desc = ("Six full test runs of Project A on 4 Dec 2026: " + "; ".join(
        f"run {r['run']} {r['outcome']} {r['wall_min']} min with {r['workers']} workers" for r in runs)
        + f". Total {total:.1f} min, failed {red:.1f} min, of which {flaky:.1f} min in runs failed only by one flaky test.")
    svg = Svg(w, h, theme, "Where one series of full test runs went", desc)
    svg.header("One day of full test runs in Project A",
               [("Six full runs of one agent session on 4 Dec 2026, about 6,300 tests each, pytest with 4 or 8 workers; "
                "wall time from check receipts."),
                (f"{fnum(total, 1)} min in all: {fnum(red, 1)} min in failed runs, {fnum(flaky, 1)} min of them failed "
                "only by one test that passed alone on the same files.")],
               "MEASURED", "blue")
    top, row_h, bar_h = 104, 38, 24
    x0, x1 = 120, 920
    span = max(float(r["start_min_after_first"]) + float(r["wall_min"]) for r in runs)
    vmax = 180
    y_bot = top + row_h * len(runs)
    axis_x(svg, x0, x1, top, y_bot, vmax, 30, "minutes since the first run started")
    colors = {"passed": ("green", 0.9), "failed, flaky test (proven)": ("red", 0.9),
              "failed, cause not established": ("red", 0.4)}
    for i, r in enumerate(runs):
        y = top + row_h * i + (row_h - bar_h) / 2
        s, d = float(r["start_min_after_first"]), float(r["wall_min"])
        color, op = colors[r["outcome"]]
        bx = x0 + (x1 - x0) * s / vmax
        bw = (x1 - x0) * d / vmax
        svg.text(24, y + 16.5, f"Run {r['run']}", size=13)
        svg.rect(bx, y, bw, bar_h, color, op, stroke=color if op < 0.5 else None, dash=op < 0.5)
        label = f"{fnum(d, 1)} min · {r['workers']} workers · {r['outcome']}"
        if bx + bw + 6 + 6.4 * len(label) > w - 12:  # no room on the right: put the label before the bar
            svg.text(bx - 6, y + 16.5, label, size=12, color="text", anchor="end")
        else:
            svg.text(bx + bw + 6, y + 16.5, label, size=12, color="text")
    assert span <= vmax
    svg.footer([
        ("AIEFFICIENCY's speed report found the flaky test from the recorded results. This is time found, not time saved: "
        "fixing the test is the project's job."),
        "Run 4 failed in another test; whether that was a defect or load was not established.",
    ])
    svg.save(HERE / f"full-run-series-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 4
def field_balance(theme_name: str, theme: dict):
    f = {r["item"]: r for r in rows("field_balance.csv")}
    hook = f["hook time inside hook processes, all calls"]
    test = f["check time saved by held repeats, test and demo copies"]
    real = f["check time saved by held repeats, real projects"]
    items = [("Time inside hooks", hook, "red", "measured, lower bound"),
             ("Saved by held repeats, test and demo copies", test, "green", "estimate"),
             ("Saved by held repeats, real projects", real, "green", "estimate")]
    w, h = 960, 330
    desc = (f"From {day(hook['from'])} to {day(hook['to'])} on one machine: hooks spent at least "
            f"{float(hook['seconds']) / 60:.0f} min in {int(hook['count']):,} calls; held repeats saved about "
            f"{float(test['seconds']) / 60:.1f} min, all in test and demo copies, and {float(real['seconds']) / 60:.0f} min "
            "in real projects.")
    svg = Svg(w, h, theme, "Hook time against check time saved by held repeats", desc)
    svg.header("Hook time against time saved by held repeats (min)",
               [(f"All recorded use on one machine, {day(hook['from'])} to {day(hook['to'])} ({float(hook['days']):.1f} days), "
                f"{int(hook['count']):,} hook calls, Claude Code and Codex, releases 1.0 to 1.8.7."),
                "Summed over all agents and sessions; not one person's waiting time."],
               "MEASURED + ESTIMATE", "blue")
    top, row_h, bar_h = 100, 46, 24
    x0, x1 = 360, 900
    vmax = 240
    y_bot = top + row_h * len(items)
    axis_x(svg, x0, x1, top, y_bot, vmax, 30, "minutes")
    for i, (lab, r, color, kind) in enumerate(items):
        y = top + row_h * i + (row_h - bar_h) / 2
        m = float(r["seconds"]) / 60
        svg.text(24, y + 11, lab, size=13)
        svg.text(24, y + 26, f"{kind}, n = {int(r['count']):,}", size=11.5, color="muted")
        bw = (x1 - x0) * m / vmax
        svg.rect(x0, y, bw, bar_h, color, 0.9)
        svg.text(x0 + bw + 6, y + 16.5, f"{fnum(m, 1)} min", size=12.5, weight=600)
    svg.footer([
        "Hook time excludes Python start-up, so the real cost is higher. A held repeat is valued at the duration of the earlier run.",
        "By time, the hooks have not paid for themselves through held repeats. The queue and the reports are not counted here.",
    ])
    svg.save(HERE / f"field-balance-{theme_name}.svg")


def main() -> int:
    for name, theme in THEMES.items():
        queue_replay(name, theme)
        hook_latency(name, theme)
        full_series(name, theme)
        field_balance(name, theme)
    print("charts written to", HERE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
