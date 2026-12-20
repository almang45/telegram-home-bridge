# Calorie estimate evaluation (#25)

Offline only: it calls the real model, so it is not part of `make test` or CI. Photos and
results stay out of git; only this file and the synthetic `sample/` are tracked.

## Set layout

```
eval/<set>/
  manifest.yaml        # the cases below
  <photo files>        # JPEG/PNG/WebP, referenced from the manifest
  results/             # written by the script, one JSON per run
```

```yaml
cases:
  - id: nasi-padang-1            # unique, [A-Za-z0-9_.-]
    photos: [nasi-padang-1.jpg]  # relative to the set dir; optional when `text` is given
    text: "1 porsi"              # optional caption, sent like a Telegram caption
    total_kcal: 780              # reference: weighed, or from the label
    items:                       # optional per-item reference
      - {name: nasi, kcal: 260}
      - {name: rendang, kcal: 330}
```

Items are matched by name, case and spacing ignored: exact names first, then one name
containing the other, longest names first (so `nasi` never takes `nasi goreng`); unmatched
reference items count in "items matched" but not in the item error.

## Run

Needs the Claude Code CLI on `PATH` and `CLAUDE_CODE_OAUTH_TOKEN` (as for the bot). Each run
uses a fresh temporary CLI home, never `./data/claude`. All photos are read and checked before
the first model call; a run stopped by Ctrl-C or an unexpected error still saves the cases it
finished (`"partial": true` in the results file).

```bash
uv run python -m scripts.eval_calorie eval/<set> --model claude-sonnet-5-5 --label "baseline"
uv run python -m scripts.eval_calorie eval/<set> --compare   # one row per saved run
```

The run prints a table per case (outcome the bot would show, reference and estimated kcal,
absolute error, matched items and their mean error) and the totals: mean absolute error and
MAPE of the meal total, and mean absolute error per matched item. Errors are scored on the raw
estimate, so a low-confidence answer (outcome `Clarify`) still counts; a model error or
`out_of_scope` has no estimate. Results go to
`eval/<set>/results/<UTC time>-<model>-<prompt version>.json`, where the prompt version is the
first 8 hex digits of a SHA-256 over the system prompt, the user-prompt template and the
estimate schema, so a change to any of them shows up as a new version.
