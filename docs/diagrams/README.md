# Diagrams

Each diagram has one Graphviz source (`<name>.dot`) and two rendered files: `<name>-light.svg` and `<name>-dark.svg`.
Colours mean the same thing in every diagram: blue is an AIEFFICIENCY component, green is reuse or a pass,
orange is waiting or something that needs attention, red is a failure or a rerun, and grey is a client or an
outside party.

| Diagram | What it shows |
|---|---|
| `overview` | An agent runs a check. `aieff run` reuses an earlier result that still holds; a plain shell repeat gets advice about it (held only with `[gate] hold = true`); otherwise the check runs and records a receipt that other agents can read. Also shows the project card at session start and the speed report after long checks. |
| `before-after` | Three situations with and without AIEFFICIENCY: a repeated full suite, two heavy suites at once, and a red run. Illustrative only, with no measurements. |
| `architecture` | Hook entry points for Claude Code and Codex, the `aieff` CLI, the core modules, local SQLite state, and the two specialised agents that the lead starts. |
| `smart-verification` | How a check command is reused or advised (held only with `[gate] hold = true`), joined to a running receipt, or run and recorded, and when a receipt stops being reusable. |
| `machine-scheduling` | The machine slot: which checks take it, the light full-check bypass, queue order and aging, the side lane for short checks, and `aieff slot`. |
| `advisor-workflow` | After a long check: the speed report, the request for a read-only advisor, and how its answer is recorded and acted on. |
| `maintainer-workflow` | How the maintainer agent handles one confirmed case, from reproduction and classification to a tested fix handed back for merge. |

## Re-render

You need Graphviz `dot` on `PATH` (or set its path in the `DOT` environment variable). From the repository root, run:

```sh
python docs/diagrams/render.py
```

The script fills in the light and dark palettes, runs `dot -Tsvg`, and cleans the output: it removes comments and the DOCTYPE and sets the font stack. It writes both SVG files next to each source. The output is deterministic, so running it on unchanged sources leaves the SVG files byte for byte the same.

## Embedding on GitHub

```html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/overview-dark.svg">
  <img alt="AIEFFICIENCY overview" src="docs/diagrams/overview-light.svg">
</picture>
```

Both variants have a transparent background. Use the light file as the `img` fallback.
