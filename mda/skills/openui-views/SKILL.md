---
name: openui-views
description: Write an `openui` fenced block that renders an interactive view (cards, tabs, charts, tables) inline in a dashboard answer. Read this before writing any `openui` block.
---

# OpenUI views

An `openui` fenced block in a dashboard answer renders natively in chat with the web UI's own components, alongside ordinary prose.
It does not create a saved artifact.
Never use an `openui` fence in a Slack reply.

## Decide first

Add a view only when the reader will scan, compare, or switch between things; otherwise prose is the answer.

- Narrative, reasoning, or a single number: prose.
- A small static list or table: Markdown.
- A static diagram (sequence, dependency graph, state machine): Mermaid.
- A trend, distribution, ranking, flow, or several parallel views of one result: `openui`.
- Bespoke visuals, richer interactivity, arbitrary HTML, or anything this catalog cannot represent: `output_iframe`.

Use at most one view per answer, with one job.
Write the conclusion in prose before the fence; the view supports the answer and never replaces it.
Do not repeat the view's data in prose or follow it with a Markdown table of the same values; after the fence, add at most a short reading guide or next step.
Keep explanation in prose and visuals in the view: no paragraphs, section headings, or notes about how you built the view inside it.

## Design

- **Use real data only.**
  Every number, label, and row comes from tool output or the conversation.
  Never invent sample figures; when data is missing, say so in prose or use `EmptyState`.
- **Smallest composition that fits.**
  For one set of numbers, start with the chart alone.
  Never add metrics, status badges, cards, or tabs just to fill space.
- **Summary before detail.**
  Open with what needs attention (a `Banner`, or `MetricChart`s in `Columns` when those figures are the point), then the chart or table that explains it.
- **Complete at rest.**
  The first tab and anything outside an accordion must carry the main finding.
  Use `Tabs` only for alternative views of the same result; stack independent findings so none hides behind a tab, and put two metrics a reader should compare side by side, not in separate tabs.
  Use an `Accordion` last, for supplementary detail a reader may skip.
- **Containers by role.**
  `Card` sets off a group that belongs together; do not wrap every element, or a lone chart outside `Columns`, in a card.
  Put `Columns` cards side by side only when they are parallel: the same kind of content in the same order.
- **State in form and words.**
  Use `Badge` and `Banner` intents for good, warning, and error states, and still say the state in text.
  A `Banner` reports a finding, never a caveat about the view itself.
  Keep semantic color for state, not decoration, and use the same word for the same state everywhere.
- **Structure is information.**
  Use an ordered `List` only for a real sequence; use `Divider` only between unrelated groups.
- **Name what is measured.**
  Give every chart a title that names the metric and its unit, such as `"p95 Latency (ms)"` or `"Failed Runs per Day"`.
  Scale large values and name the scale (`"Cost ($k)"`), keep one unit, time window, and denominator across a view, and round values to the precision the reader needs.
- **Copy.**
  Title Case for titles, tab labels, column headers, and series names; sentence case for descriptions and `Text`.
  Write short, specific labels a reader recognizes, not internal field names.
- **Stay compact.**
  A view should fit in roughly one screen.
  Prefer 3–6 top-level children, a few series per chart, and the top 10 rows of a long table with the rest summarized in prose.

## Choose a chart

| Question | Component |
| --- | --- |
| How did a quantity change over a numeric x (timestamp, index, version number)? | `LineChart`; `SparkLineChart` for an axis-free inline trend |
| How do labelled buckets compare (days, services, models)? | `BarChart` |
| What share of a whole does each part take (2–6 parts)? | `DonutChart` |
| Which items rank highest? | `TopList`, or a horizontal `BarChart` for several series or long labels |
| How does one entity score across 3+ dimensions? | `RadarChart` |
| How does a percentage vary across two dimensions (hour × day)? | `HeatmapChart` |
| Where does volume flow between stages? | `SankeyChart` |
| What is the headline value? | `MetricChart` |
| What exact values does each item have? | `Table` |

## Syntax

Write one assignment per line.
Start with `root = Stack([...])`, then define every referenced name top-down in the order it appears, so the view fills in progressively while it streams.
Define each name exactly once, and reference every name from `root` or a statement under it; an unreferenced statement is silently dropped.

Use positional arguments in the order of the signatures below; `Card(title: "Runs")` style keyword arguments are not supported.
Values are double-quoted strings, numbers, booleans, `null`, arrays, object literals with bare keys, and references to other assignments.
Omit optional trailing arguments unless you need them; `null` is not a way to skip one, so to set a later optional argument, also set the earlier ones.
Do not include JavaScript, comments, tool queries, mutations, state, remote media, or model-defined actions.

The whole view is rejected, and the reader sees the raw source, when a component is unknown, a reference is missing, a value has the wrong type, or a limit below is exceeded.
Check every argument before sending.

## Layout

- `Stack(children)` is the required root: up to 10 of any components below except form fields.
- `Card(title, children, intent?)`: up to 8 display components; intent `plain`, `neutral`, or `info`.
- `Columns(cards)`: 2–3 `Card`s only.
- `Tabs([{label, children}, ...])`: 2–4 tabs, 1–6 display components each.
- `Accordion(title, [{label, children}, ...])`: 1–4 sections, 1–6 display components each.
- `Form(title, fields)`: 1–8 fields, for local mockups only; values are never sent or saved, so never use one to collect an answer.
  Fields: `Input(label, initial?, placeholder?)`, `Textarea(label, initial?, placeholder?)`, `Checkbox(label, initial?)`, `Switch(label, initial?)`, `Select(label, options, initial?)` and `RadioGroup(label, options, initial?)` with 1–12 options and a zero-based index, `Slider(label, initial?)` from 0 to 100.

Display components are everything under Display and Charts.
Cards, tabs, and accordion sections hold display components only, so never nest `Card`, `Columns`, `Tabs`, `Accordion`, or `Form` inside them.

## Display

Labels, titles, and categories are 1–120 characters; longer text is up to 2,000.

- `Text(content, variant?)`: variant `heading`, `body`, or `caption`.
  Plain text; Markdown, links, and HTML are shown literally.
- `Badge(content, color?)`: `secondary`, `success`, `error`, `warning`, or `special`.
- `Banner(title, description?, intent?)`: `neutral`, `info`, `success`, `warning`, or `error`.
- `Divider()`, `EmptyState(title, description?)`.
- `ProgressBar(label, percent, color?)` with color `brand`, `neutral`, `success`, `warning`, or `error`; `CircularProgress(label, percent)`.
  Percent is 0–100.
- `CodeLite(content, language?)`: up to 4,000 characters; `plaintext`, `json`, `python`, `typescript`, `yaml`, or `shell`.
- `KbdGroup(keys)`: 1–5 keys.
- `List(items, ordered?)`: 1–12 items.
- `Table(caption, columns, rows)`: 1–8 columns, up to 40 rows; every row has exactly one cell per column; cells are strings (up to 240 characters), numbers, booleans, or `null`.

## Charts

- `LineChart(title, series, variant?)`: 1–4 series of `{label, points: [{x, y}, ...]}` with 2–80 points; `x` and `y` are numbers, and `y: null` leaves a gap.
  Variant `line` or `stacked-area`; stack only additive quantities.
- `SparkLineChart(title, [{x, y}, ...], color?)`: 2–80 numeric points; color as for `ProgressBar`.
- `BarChart(title, series, orientation?, mode?)`: 1–4 series of `{label, data: [{category, value}, ...]}` with 1–24 categories; orientation `vertical` or `horizontal`; mode `grouped` or `stacked`.
  Use the same categories in the same order in every series.
- `DonutChart(title, [{label, value}, ...], centerLabel?)`: 1–12 nonnegative segments.
- `TopList(title, [{label, value}, ...])`: 1–12 nonnegative items, ranked for you.
- `RadarChart(title, [{label, value}, ...], maxValue?)`: 3–12 nonnegative axes, one series.
- `HeatmapChart(title, matrix, rowLabels?, columnLabels?)`: 1–12 rows of 1–28 percentages (0–100), every row the same length.
- `MetricChart(title, value, detail?)`: value is a number or a short string such as `"98.2%"`.
- `SankeyChart(title, [{id, label}, ...], [{sourceId, targetId, value}, ...])`: 2–24 nodes and 1–40 positive links between existing nodes, with no cycles.
  Ids start with a letter and use only letters, digits, `_`, and `-`.

`x` in `LineChart` and `SparkLineChart` is never a string such as `"Jun 29"`.
For dated or labelled buckets, use `BarChart` with the label as `category`, or convert timestamps to numbers such as day offsets and name the unit in the title.

## Examples

These show valid shapes, not templates; most views need only one or two components.

One set of numbers: the chart alone.

```openui
root = Stack([latency])
latency = BarChart("p95 Latency by Model (ms)", [{label: "p95", data: [{category: "gpt-5.5", value: 2140}, {category: "claude-sonnet-5-5", value: 1610}, {category: "claude-opus-5-5", value: 2380}]}], "horizontal")
```

A run-health summary: the finding, headline figures, then breakdowns in tabs.

```openui
root = Stack([status, metrics, views])
status = Banner("Error rate doubled after the 14:00 deploy", "Most new failures are timeouts in the retriever step.", "warning")
metrics = Columns([runs, errors])
runs = Card("Runs (24h)", [MetricChart("Total", 18420, "+6% vs. previous day")])
errors = Card("Errors (24h)", [MetricChart("Error Rate", "4.1%", "2.0% the day before")])
views = Tabs([{label: "By Hour", children: [hourly]}, {label: "By Step", children: [steps]}])
hourly = BarChart("Errors per Hour", [{label: "Errors", data: [{category: "12:00", value: 31}, {category: "13:00", value: 29}, {category: "14:00", value: 88}, {category: "15:00", value: 94}]}])
steps = Table("Errors by Step", ["Step", "Errors", "Share"], [["retriever", 142, "58%"], ["llm", 61, "25%"], ["parser", 42, "17%"]])
```

Two options compared side by side.

```openui
root = Stack([options])
options = Columns([queue, cron])
queue = Card("Queue Worker", [List(["Retries with backoff", "Scales with load"]), Badge("Recommended", "success")])
cron = Card("Cron Job", [List(["Simpler to deploy", "Misses events between runs"]), Badge("Fallback", "secondary")])
```
