# Diagrams

Each diagram has one Graphviz source (`<name>.dot`) and two rendered files: `<name>-light.svg` and `<name>-dark.svg`.

One visual language runs through all of them. A step is a rounded card with a bold title and, when needed, one or two
muted lines of detail. A question is an outline on the page colour. The soft fill of a card says what it is:

| Fill | Meaning |
|---|---|
| Blue | AIEFFICIENCY itself: a hook, a module, a receipt |
| Green | A good outcome: reuse, a pass, work handed back |
| Yellow | A wait or advice: the queue, an advisor request, a priority task |
| Red | A problem: a failure, a rerun, a defect |
| Violet | An agent: the AI agent, the Advisor, the Maintainer |
| Grey | Anything else: an outside party, a plain step |

| Diagram | What it shows |
|---|---|
| `overview` | An agent runs a check. `aieff run` reuses an earlier receipt that still holds; a plain shell repeat gets advice about it and runs (held only with `[gate] hold = true`); otherwise the check runs and records a receipt that other agents read. Long checks feed the speed report, the advisor and a priority task; the session card brings back the project state. |
| `before-after` | Three situations with and without AIEFFICIENCY: a repeated full suite, two heavy suites at once, and a red run. Illustrative only, with no measurements. |
| `architecture` | Hook entry points for Claude Code and Codex, the `aieff` CLI, the core modules, local state (SQLite and caches), and the two specialised agents that the lead starts. |
| `smart-verification` | How a check command is reused or advised (held only with `[gate] hold = true`), joined to a running receipt, or run and recorded, and when a receipt stops being reusable. |
| `machine-scheduling` | The machine slot: which checks take it, the light full-check bypass, queue order and aging, the side lane for short checks, `--heavy` measurements that run alone, and `aieff slot` with the holder's activity. |
| `advisor-workflow` | After a long check: the speed report, the request for a read-only advisor, its PRIORITY block becoming a priority task, and how the lead resolves it with a verdict, or the owner decides. |
| `maintainer-workflow` | How the maintainer agent handles one confirmed case, from reproduction and classification to a tested fix handed back for merge. |

## Editing a source

Besides plain DOT, the sources use three shorthands that `render.py` expands before Graphviz sees them:

```dot
hold  [card="Holds the slot|one heavy check per machine", tone=B];
heavy [label="Heavy check?", tone=Q];
edge  [color="@EDGE@"];
```

- `card="Title|detail|detail"` is a label with a bold title and smaller, muted detail lines.
- `tone=X` colours a node: `B` blue, `G` green, `A` yellow, `R` red, `V` violet, `N` grey, `Q` a question.
- `@NAME@` is a colour of the current theme (see `THEMES` in `render.py`).

Keep a card to a title and at most two short detail lines; put the rest in the page that shows the diagram.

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
