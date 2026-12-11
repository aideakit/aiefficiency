"""Draw the benchmark charts of this folder from the CSV files in data/.

Python 3.11+ standard library only. Run from any folder:

    python make_charts.py

Writes <name>-light.svg and <name>-dark.svg next to this script for each chart.
"""
from __future__ import annotations

import csv
import statistics
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
FONT = "Segoe UI, Helvetica, Arial, sans-serif"
MONO = "Cascadia Mono, Consolas, Menlo, monospace"
MACHINE = "8-core/16-thread Windows 11 desktop"
WIDTH = 960
LEFT = 32  # left margin; the right margin is the same

THEMES = {
    "light": {"text": "#1f2328", "muted": "#656d76", "grid": "#eaeef2", "neutral": "#afb8c1", "neutral2": "#d0d7de",
              "blue": "#2f6fde", "green": "#1f883d", "amber": "#bf6a02", "red": "#cf222e"},
    "dark": {"text": "#e6edf3", "muted": "#9198a1", "grid": "#21262d", "neutral": "#484f58", "neutral2": "#30363d",
             "blue": "#4c8df6", "green": "#3fb950", "amber": "#d29922", "red": "#f85149"},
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


def text_width(s: str, size: float, weight: int = 400, mono: bool = False) -> float:
    """Rough rendered width, enough to choose where a label goes."""
    factor = 0.6 if mono else (0.57 if weight >= 600 else 0.53)
    return len(s) * size * factor


class Svg:
    def __init__(self, width: int, height: int, theme: dict, title: str, desc: str):
        self.w, self.h, self.t = width, height, theme
        self.parts = [
            (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
             f'font-family="{FONT}" role="img" aria-labelledby="t d">'),
            f'<title id="t">{escape(title)}</title>',
            f'<desc id="d">{escape(desc)}</desc>',
        ]

    def c(self, color: str) -> str:
        return self.t.get(color, color)

    def text(self, x, y, s, size=13, color="text", weight=400, anchor="start", spacing=0.0):
        """s is a string or a list of (text, color, weight, mono) spans."""
        ls = f' letter-spacing="{spacing}"' if spacing else ""
        if isinstance(s, str):
            body = escape(s)
        else:
            body = "".join(
                f'<tspan fill="{self.c(sc)}" font-weight="{sw}"'
                + (f' font-family="{MONO}"' if mono else "") + f">{escape(st)}</tspan>"
                for st, sc, sw, mono in s)
        self.parts.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" font-weight="{weight}" '
                          f'fill="{self.c(color)}" text-anchor="{anchor}"{ls}>{body}</text>')

    def rect(self, x, y, w, h, color, opacity=1.0, rx=4, stroke=None, dash=False):
        extra = ""
        if stroke:
            extra = f' stroke="{self.c(stroke)}" stroke-width="1.5"'
            if dash:
                extra += ' stroke-dasharray="4 3"'
        rx = min(rx, max(w, 0) / 2)
        self.parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w, 0):.1f}" height="{h:.1f}" rx="{rx:.1f}" '
                          f'fill="{self.c(color)}" fill-opacity="{opacity}"{extra}/>')

    def line(self, x1, y1, x2, y2, color="grid", width=1.0):
        self.parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                          f'stroke="{self.c(color)}" stroke-width="{width}" stroke-linecap="round"/>')

    def circle(self, cx, cy, r, color):
        self.parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r}" fill="{self.c(color)}"/>')

    def badges(self, labels: list[tuple[str, str]]):
        """Small pills at the top right, the last one flush with the right margin."""
        x = self.w - LEFT
        for label, color in reversed(labels):
            w = 20 + 8 * len(label)
            x -= w
            self.rect(x, 24, w, 22, color, opacity=0.12, rx=11)
            self.text(x + w / 2, 39, label, size=11, color=color, weight=700, anchor="middle", spacing=0.5)
            x -= 8

    def header(self, title: str, subtitle: list[str], badges: list[tuple[str, str]]) -> float:
        """Draw title, subtitle lines and badges; return the baseline of the last subtitle line."""
        self.text(LEFT, 42, title, size=20, weight=600)
        y = 42
        for s in subtitle:
            y += 22 if y == 42 else 18
            self.text(LEFT, y, s, size=13, color="muted")
        self.badges(badges)
        return y

    def legend(self, y, items: list[tuple[str, str]], dots: bool = False):
        x = LEFT
        for label, color in items:
            if dots:
                self.circle(x + 5, y - 4.5, 5, color)
            else:
                self.rect(x, y - 10, 12, 12, color, rx=3)
            self.text(x + 18, y, label, size=12.5, color="text")
            x += 18 + text_width(label, 12.5) + 22

    def footer(self, lines: list[str]):
        for i, s in enumerate(lines):
            self.text(LEFT, self.h - 20 - 18 * (len(lines) - 1 - i), s, size=12, color="muted")

    def save(self, path: Path):
        path.write_text("\n".join(self.parts + ["</svg>"]) + "\n", encoding="utf-8")


def axis_x(svg: Svg, x0: float, x1: float, y_top: float, y_bot: float, vmax: float, step: float, unit: str = ""):
    """Thin vertical grid lines with tick labels below; the unit follows the last tick."""
    v = 0.0
    while v <= vmax + 1e-9:
        x = x0 + (x1 - x0) * v / vmax
        svg.line(x, y_top, x, y_bot, "grid")
        last = v + step > vmax + 1e-9
        svg.text(x, y_bot + 17, fnum(v) + (f" {unit}" if last and unit else ""), size=11.5, color="muted",
                 anchor="middle")
        v += step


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
    w, h = WIDTH, 422
    svg = Svg(w, h, theme, "Machine-slot queue replay: total and longest wait by queue rule",
              f"Simulation on {len(jobs)} recorded heavy jobs from two projects, 03:30-11:00 on 6 Dec 2026, "
              f"{fnum(run_total)} min of work, one slot, recorded arrival and run times. "
              "Total wait summed over all jobs and agents, not one person's time: "
              + "; ".join(f"{lab} {fnum(float(data[k]['total_wait_min']))} min, longest "
                          f"{fnum(float(data[k]['max_wait_min']))} min" for k, lab in order)
              + ". The best row assumes every agent declares durations: 1.8.6 lets one job of up to 2 min run beside "
              "a holder of 30 min or more only when both durations are known; since 1.9.4 none runs beside a --heavy "
              "measurement. Not modelled: the slowdown a side job "
              f"causes to the holder. Model check, {recorded['jobs']} completed jobs under the old rule: "
              f"{fnum(model_done)} min modelled, {fnum(float(recorded['total_wait_min']))} min recorded.")
    svg.header("Machine-slot queue replay: wait by queue rule",
               [(f"{len(jobs)} heavy jobs from two projects, 6 Dec 2026, 03:30-11:00, {fnum(run_total)} min of work; "
                 "one slot, recorded arrival and run times."),
                "Total wait is summed over jobs and agents waiting in parallel: not one person's time."],
               [("SIMULATION", "amber")])
    top, row_h, bar_h = 134, 46, 20
    p1x0, p1x1, p2x0, p2x1 = 300, 610, 668, 900
    svg.text(p1x0, top - 14, "Total wait of all jobs (min, summed)", size=13, weight=600)
    svg.text(p2x0, top - 14, "Longest wait of one job (min)", size=13, weight=600)
    y_bot = top + row_h * len(order)
    axis_x(svg, p1x0, p1x1, top, y_bot, 1000, 250)
    axis_x(svg, p2x0, p2x1, top, y_bot, 140, 35)
    for i, (key, lab) in enumerate(order):
        r = data[key]
        y = top + row_h * i + (row_h - bar_h) / 2
        best = i == len(order) - 1
        color = "amber" if best else "neutral"
        svg.text(LEFT, y + 14.5, lab, size=13, weight=600 if best else 400)
        tot, mx = float(r["total_wait_min"]), float(r["max_wait_min"])
        bw = (p1x1 - p1x0) * tot / 1000
        svg.rect(p1x0, y, bw, bar_h, color)
        svg.text(p1x0 + bw + 6, y + 14.5, fnum(tot), size=12.5, weight=600, color="text" if best else "muted")
        bw2 = (p2x1 - p2x0) * mx / 140
        svg.rect(p2x0, y, bw2, bar_h, color)
        svg.text(p2x0 + bw2 + 6, y + 14.5, fnum(mx), size=12.5, weight=600, color="text" if best else "muted")
    svg.footer([
        ("Best row: 1.8.6 runs a job of up to 2 min beside a holder of 30 min or more when both durations are known; "
         "it assumes every agent declares them."),
        "Since 1.9.4 no side job starts beside a --heavy measurement (a load test or benchmark); the replay predates that rule.",
        (f"Not modelled: the slowdown a side job causes to the holder. Model check, {recorded['jobs']} completed jobs "
         f"under the old rule: {fnum(model_done)} min modelled, {fnum(float(recorded['total_wait_min']))} min recorded."),
    ])
    svg.save(HERE / f"queue-replay-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 2
def hook_latency(theme_name: str, theme: dict):
    bench = [r for r in rows("hook_latency_bench.csv") if r["bench_date"] == "2026-12-06"]
    calls = ["Before an ordinary command", "After an ordinary command", "Before a check command",
             "After a recorded check", "Session start"]
    rels = [("1.5.5", "neutral2"), ("1.5.6", "neutral"), ("1.8.7", "blue")]
    val = {(r["release"], r["hook_call"]): float(r["p50_ms"]) for r in bench}
    n = bench[0]["n"]
    pre = {rel: val[(rel, calls[0])] + val[(rel, calls[1])] for rel, _ in rels}
    w, h = WIDTH, 608
    desc = ("Median hook call time from launch to exit, paired bench on 6 Dec 2026, n = " + n + " per release and call. "
            + "; ".join(f"{c}: " + ", ".join(f"{rel} {fnum(val[(rel, c)], 1)} ms" for rel, _ in rels) for c in calls)
            + ". One call before and one after an ordinary command: "
            + ", ".join(f"{rel} {fnum(pre[rel])} ms" for rel, _ in rels) + " per command.")
    svg = Svg(w, h, theme, "Hook call time from launch to exit, median, releases 1.5.5, 1.5.6 and 1.8.7", desc)
    y = svg.header("Hook call time, launch to exit (median, ms)",
                   [(f"Paired bench, 6 Dec 2026: n = {n} calls per release and call, releases rotated every round, "
                     "each with its own copy of one state database."),
                    f"{MACHINE}; other agents were working on the machine at the same time. No model calls."],
                   [("MEASURED", "blue")])
    svg.legend(y + 26, [(f"Release {rel}", color) for rel, color in rels])
    top, grp_h, bar_h, gap = 132, 78, 18, 3
    x0, x1 = 270, 870
    vmax = 300
    y_bot = top + grp_h * len(calls)
    axis_x(svg, x0, x1, top, y_bot, vmax, 50, "ms")
    for i, c in enumerate(calls):
        gy = top + grp_h * i + (grp_h - 3 * bar_h - 2 * gap) / 2
        svg.text(LEFT, gy + 1.5 * bar_h + gap + 4.5, c, size=13)
        for j, (rel, color) in enumerate(rels):
            yb = gy + j * (bar_h + gap)
            v = val[(rel, c)]
            bw = (x1 - x0) * min(v, vmax) / vmax
            svg.rect(x0, yb, bw, bar_h, color)
            newest = j == len(rels) - 1
            svg.text(x0 + bw + 6, yb + 13.5, fnum(v), size=12.5, weight=600, color="text" if newest else "muted")
    svg.footer([
        "Each hook call starts a Python process. An ordinary command gets one call before and one after it: "
        + ", ".join(f"{rel} {fnum(pre[rel])} ms" for rel, _ in rels) + " per command.",
        "Check commands cost more because their hooks take a snapshot of the project files.",
    ])
    svg.save(HERE / f"hook-latency-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 3
def full_series(theme_name: str, theme: dict):
    runs = rows("full_run_series.csv")
    total = sum(float(r["wall_min"]) for r in runs)
    red = sum(float(r["wall_min"]) for r in runs if r["outcome"] != "passed")
    flaky = sum(float(r["wall_min"]) for r in runs if "flaky" in r["outcome"])
    w, h = WIDTH, 454
    desc = ("Six full test runs of Project A on 4 Dec 2026: " + "; ".join(
        f"run {r['run']} {r['outcome']} {r['wall_min']} min with {r['workers']} workers" for r in runs)
        + f". Total {total:.1f} min, failed {red:.1f} min, of which {flaky:.1f} min in runs failed only by one flaky "
        "test. The speed report found the flaky test from the recorded results: time found, not time saved. Whether "
        "run 4 failed from a defect or from load was not established.")
    svg = Svg(w, h, theme, "Where one series of full test runs went", desc)
    svg.header("One day of full test runs in Project A",
               [("Six full runs of one agent session on 4 Dec 2026, about 6,300 tests each, pytest with 4 or 8 workers; "
                 "wall time from check receipts."),
                (f"{fnum(total, 1)} min in all: {fnum(red, 1)} min in failed runs, {fnum(flaky, 1)} min of them failed "
                 "only by one test that passed alone on the same files.")],
               [("MEASURED", "blue")])
    top, row_h, bar_h = 116, 42, 22
    x0, x1 = 100, 900
    span = max(float(r["start_min_after_first"]) + float(r["wall_min"]) for r in runs)
    vmax = 180
    assert span <= vmax
    y_bot = top + row_h * len(runs)
    axis_x(svg, x0, x1, top, y_bot, vmax, 30, "min")
    svg.text(x1, top - 12, "minutes since the first run started", size=11.5, color="muted", anchor="end")
    style = {"passed": ("green", 1.0, False), "failed, flaky test (proven)": ("red", 1.0, False),
             "failed, cause not established": ("red", 0.14, True)}
    for i, r in enumerate(runs):
        y = top + row_h * i + (row_h - bar_h) / 2
        s, d = float(r["start_min_after_first"]), float(r["wall_min"])
        color, op, outlined = style[r["outcome"]]
        bx = x0 + (x1 - x0) * s / vmax
        bw = (x1 - x0) * d / vmax
        svg.text(LEFT, y + 15.5, f"Run {r['run']}", size=13)
        svg.rect(bx, y, bw, bar_h, color, op, stroke=color if outlined else None, dash=outlined)
        value, rest = f"{fnum(d, 1)} min", f"  {r['workers']} workers · {r['outcome']}"
        label = [(value, "text", 600, False), (rest, "muted", 400, False)]
        lw = text_width(value, 12.5, 600) + text_width(rest, 12.5)
        if bx + bw + 8 + lw > w - LEFT:  # no room on the right: put the label before the bar
            svg.text(bx - 8, y + 15.5, label, size=12.5, anchor="end")
        else:
            svg.text(bx + bw + 8, y + 15.5, label, size=12.5)
    svg.footer([
        ("Time found, not time saved: AIEFFICIENCY's speed report found the flaky test from the recorded results; "
         "fixing it is the project's job."),
        "Run 4 (dashed) failed in another test; whether that was a defect or load was not established.",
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
    w, h = WIDTH, 360
    desc = (f"From {day(hook['from'])} to {day(hook['to'])} on one machine, summed over all agents and sessions: hooks "
            f"spent at least {float(hook['seconds']) / 60:.1f} min in {int(hook['count']):,} calls (Python start-up not "
            f"included); held repeats saved about {float(test['seconds']) / 60:.1f} min, all in test and demo copies, "
            f"and {float(real['seconds']) / 60:.0f} min in real projects. By time, the hooks have not paid for "
            "themselves through held repeats.")
    svg = Svg(w, h, theme, "Hook time against check time saved by held repeats", desc)
    svg.header("Hook time against time saved by held repeats (min)",
               [(f"All recorded use on one machine, {day(hook['from'])} to {day(hook['to'])} ({float(hook['days']):.1f} "
                 f"days), {int(hook['count']):,} hook calls, Claude Code and Codex, releases 1.0 to 1.8.7."),
                "Summed over all agents and sessions; not one person's waiting time."],
               [("MEASURED", "blue"), ("ESTIMATE", "amber")])
    top, row_h, bar_h = 112, 54, 22
    x0, x1 = 360, 880
    vmax = 240
    y_bot = top + row_h * len(items)
    axis_x(svg, x0, x1, top, y_bot, vmax, 30, "min")
    for i, (lab, r, color, kind) in enumerate(items):
        y = top + row_h * i + (row_h - bar_h) / 2
        m = float(r["seconds"]) / 60
        svg.text(LEFT, y + 9, lab, size=13)
        svg.text(LEFT, y + 26, f"{kind}, n = {int(r['count']):,}", size=11.5, color="muted")
        bw = (x1 - x0) * m / vmax
        svg.rect(x0, y, bw, bar_h, color)
        svg.text(x0 + bw + 6, y + 15.5, f"{fnum(m, 1)} min", size=12.5, weight=600)
    svg.footer([
        ("Hook time excludes Python start-up, so the real cost is higher. A held repeat is valued at the duration of "
         "the earlier run."),
        "By time, the hooks have not paid for themselves through held repeats. The queue and the reports are not counted here.",
    ])
    svg.save(HERE / f"field-balance-{theme_name}.svg")


# ------------------------------------------------------------------------------------------------ chart 5
def hook_process(theme_name: str, theme: dict):
    bench = rows("hook_process_bench_1_9_9.csv")
    old, new = "1.9.8", "1.9.9"
    keys = list(dict.fromkeys((r["client"], r["hook_call"], r["command"]) for r in bench))
    med = {(r["client"], r["hook_call"], r["command"], r["release"]): float(r["median_ms"]) for r in bench}
    p10 = {(r["client"], r["hook_call"], r["command"], r["release"]): float(r["p10_ms"]) for r in bench}
    n, when = bench[0]["n"], day(bench[0]["bench_date"])
    remaining = statistics.median(med[k + (new,)] for k in keys)
    w, h = WIDTH, 436
    desc = (f"Whole hook process from launch to exit for one ordinary command, releases {old} and {new}, "
            f"median (10th percentile) of n = {n} interleaved calls per cell, {when}, idle {MACHINE}, empty state, "
            "sampling off. "
            + "; ".join(f"{cl}, {hc} {cmd}: {old} {fnum(med[(cl, hc, cmd, old)], 1)} ms "
                        f"({fnum(p10[(cl, hc, cmd, old)], 1)}), {new} {fnum(med[(cl, hc, cmd, new)], 1)} ms "
                        f"({fnum(p10[(cl, hc, cmd, new)], 1)})" for cl, hc, cmd in keys)
            + f". An ordinary command no longer loads Python's json and re modules in the hook; most of the remaining "
            f"~{remaining:.0f} ms is the Python interpreter start. A command that moves to another folder is still "
            "parsed for the move, so it barely changes.")
    svg = Svg(w, h, theme, f"Hook process of an ordinary command, {old} to {new}", desc)
    y = svg.header(f"Hook process of an ordinary command, {old} → {new}",
                   [f"Whole hook process, median of n = {n} interleaved calls, {when}, idle {MACHINE}."],
                   [("MEASURED", "blue")])
    svg.legend(y + 26, [(f"Release {old}", "neutral"), (f"Release {new}", "blue")], dots=True)
    top, row_h = 120, 46
    x0, x1, vmax = 330, 690, 50
    col_val, col_pct = 724, w - LEFT
    y_bot = top + row_h * len(keys)
    svg.text(col_val, top - 12, "median", size=11.5, color="muted")
    svg.text(col_pct, top - 12, "change", size=11.5, color="muted", anchor="end")
    axis_x(svg, x0, x1, top, y_bot, vmax, 10, "ms")
    for i, (cl, hc, cmd) in enumerate(keys):
        cy = top + row_h * i + row_h / 2
        a, b = med[(cl, hc, cmd, old)], med[(cl, hc, cmd, new)]
        xa, xb = x0 + (x1 - x0) * a / vmax, x0 + (x1 - x0) * b / vmax
        svg.text(LEFT, cy + 4.5, [(f"{cl}, {hc} ", "text", 400, False), (cmd, "text", 400, True)], size=13)
        svg.line(xb, cy, xa, cy, "neutral", 2)
        svg.circle(xa, cy, 6, "neutral")
        svg.circle(xb, cy, 6, "blue")
        svg.text(col_val, cy + 4.5, [(f"{fnum(a, 1)} → ", "muted", 400, False), (f"{fnum(b, 1)} ms", "text", 600, False)],
                 size=12.5)
        svg.text(col_pct, cy + 4.5, f"{(b - a) / a * 100:+.0f}%".replace("-", "−"), size=12.5, weight=600,
                 color="blue", anchor="end")
    svg.footer([
        (f"An ordinary command no longer loads Python's json and re modules in the hook; most of the remaining "
         f"~{remaining:.0f} ms is the Python interpreter start."),
        (f"The last row still parses the folder move, so it barely changes. Empty state, sampling off, n = {n} per "
         "release and call."),
    ])
    svg.save(HERE / f"hook-process-{theme_name}.svg")


def main() -> int:
    for name, theme in THEMES.items():
        queue_replay(name, theme)
        hook_latency(name, theme)
        full_series(name, theme)
        field_balance(name, theme)
        hook_process(name, theme)
    print("charts written to", HERE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
