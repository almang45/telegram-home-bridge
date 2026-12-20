"""Offline accuracy check of the calorie estimate: one command, an error table, a results file.

Not part of CI: it calls the real model through the Claude Code CLI, like the bot. The set
format is described in eval/README.md.

    uv run python -m scripts.eval_calorie eval/<set> [--model M] [--label L]
    uv run python -m scripts.eval_calorie eval/<set> --compare
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from bridge.core.config import DEFAULT_MODEL, CalorieSettings, format_validation_error
from bridge.core.logging import configure_logging
from bridge.core.model import ClaudeCliModelClient, Image, ModelClient, ModelError
from bridge.handlers.calorie.estimate import (
    LOG_MEAL,
    SUPPORTED_INTENTS,
    SYSTEM_PROMPT,
    build_prompt,
    decide,
    estimate,
    estimate_schema,
)
from bridge.handlers.calorie.photos import PhotoError, preprocess

MANIFEST = "manifest.yaml"
RESULTS_DIR = "results"
EXIT_USAGE = 2


class EvalError(Exception):
    """The set or the environment is unusable; the message says what to fix."""


class RefItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kcal: float = Field(ge=0)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    photos: tuple[str, ...] = ()
    text: str | None = None
    total_kcal: float = Field(ge=0)
    items: tuple[RefItem, ...] = ()

    @model_validator(mode="after")
    def _has_input(self) -> Self:
        if not self.photos and not (self.text or "").strip():
            raise ValueError("needs photos or text")
        return self


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cases: tuple[Case, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [c.id for c in self.cases]
        if len(set(ids)) != len(ids):
            raise ValueError("case ids must be unique")
        return self


@dataclass(frozen=True)
class ItemResult:
    ref_name: str
    ref_kcal: float
    est_name: str | None
    est_kcal: float | None

    @property
    def abs_err(self) -> float | None:
        return None if self.est_kcal is None else abs(self.est_kcal - self.ref_kcal)


@dataclass(frozen=True)
class CaseResult:
    id: str
    # What the bot would have done: MealDraft, Clarify, OutOfScope, or the error's class name.
    outcome: str
    ref_kcal: float
    est_kcal: float | None
    items: tuple[ItemResult, ...]

    @property
    def abs_err(self) -> float | None:
        return None if self.est_kcal is None else abs(self.est_kcal - self.ref_kcal)


@dataclass(frozen=True)
class Summary:
    cases: int
    estimated: int
    total_mae_kcal: float | None
    total_mape_pct: float | None
    items_matched: int
    items_total: int
    item_mae_kcal: float | None


def load_manifest(set_dir: Path) -> Manifest:
    path = set_dir / MANIFEST
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvalError(f"{path}: cannot read: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise EvalError(f"{path}: invalid YAML: {exc}") from exc
    try:
        return Manifest.model_validate(raw)
    except ValidationError as exc:
        raise EvalError(f"{path}: {format_validation_error(exc)}") from None


def _norm(name: str) -> str:
    return " ".join(name.casefold().split())


def match_items(
    refs: Sequence[RefItem], estimated: Sequence[tuple[str, float]]
) -> tuple[ItemResult, ...]:
    """Pair each reference item with at most one estimated item, names compared with case and
    spacing ignored: exact names first, then containment with the longest names first, so
    "nasi" never takes "nasi goreng". Unmatched references get no estimate."""
    unused = sorted((e for e in estimated if _norm(e[0])), key=lambda e: -len(_norm(e[0])))
    hits: dict[int, tuple[str, float]] = {}

    def pair(index: int, matches: Callable[[str, str], bool]) -> None:
        want = _norm(refs[index].name)
        hit = next((e for e in unused if matches(want, _norm(e[0]))), None)
        if hit is not None:
            unused.remove(hit)
            hits[index] = hit

    named = [i for i, ref in enumerate(refs) if _norm(ref.name)]
    for index in named:
        pair(index, lambda want, got: want == got)
    for index in sorted(
        (i for i in named if i not in hits), key=lambda i: -len(_norm(refs[i].name))
    ):
        pair(index, lambda want, got: want in got or got in want)
    return tuple(
        ItemResult(ref.name, ref.kcal, *hits.get(i, (None, None))) for i, ref in enumerate(refs)
    )


def _images(set_dir: Path, case: Case, max_side: int) -> tuple[Image, ...]:
    root = set_dir.resolve()
    images = []
    for name in case.photos:
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise EvalError(f"case {case.id}: photo {name!r} is outside the set directory")
        try:
            images.append(preprocess(path.read_bytes(), max_side))
        except OSError as exc:
            raise EvalError(f"case {case.id}: cannot read {name!r}: {exc.strerror}") from exc
        except PhotoError as exc:
            raise EvalError(f"case {case.id}: photo {name!r} rejected: {exc.reason}") from exc
    return tuple(images)


async def run_case(
    model: ModelClient,
    model_id: str,
    case: Case,
    images: tuple[Image, ...],
    settings: CalorieSettings,
) -> CaseResult:
    """One estimate, the same call the bot makes; a model error is a result, not a crash."""
    schema = estimate_schema(SUPPORTED_INTENTS)
    try:
        est = await estimate(model, model_id=model_id, schema=schema, text=case.text, images=images)
    except ModelError as exc:
        return CaseResult(case.id, type(exc).__name__, case.total_kcal, None, ())
    outcome = type(decide(est, settings.min_confidence)).__name__
    if est.intent != LOG_MEAL or not est.items:
        return CaseResult(case.id, outcome, case.total_kcal, None, ())
    # Scored on the raw estimate, so a low-confidence answer still says how far off it was.
    estimated = [(i.name, i.kcal) for i in est.items]
    items = match_items(case.items, estimated)
    return CaseResult(case.id, outcome, case.total_kcal, est.total_kcal, items)


def summarize(results: Sequence[CaseResult]) -> Summary:
    errs = [(r.abs_err, r.ref_kcal) for r in results if r.abs_err is not None]
    item_errs = [i.abs_err for r in results for i in r.items if i.abs_err is not None]
    pct = [e / ref * 100 for e, ref in errs if ref > 0]
    return Summary(
        cases=len(results),
        estimated=len(errs),
        total_mae_kcal=sum(e for e, _ in errs) / len(errs) if errs else None,
        total_mape_pct=sum(pct) / len(pct) if pct else None,
        items_matched=len(item_errs),
        items_total=sum(len(r.items) for r in results),
        item_mae_kcal=sum(item_errs) / len(item_errs) if item_errs else None,
    )


def _num(value: float | None, suffix: str = "") -> str:
    return "-" if value is None else f"{value:.0f}{suffix}"


def table(results: Sequence[CaseResult], summary: Summary) -> str:
    lines = [
        "| case | outcome | ref kcal | est kcal | abs err | items matched | item MAE |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        item_errs = [i.abs_err for i in r.items if i.abs_err is not None]
        item_mae = sum(item_errs) / len(item_errs) if item_errs else None
        lines.append(
            f"| {r.id} | {r.outcome} | {_num(r.ref_kcal)} | {_num(r.est_kcal)}"
            f" | {_num(r.abs_err)} | {len(item_errs)}/{len(r.items)} | {_num(item_mae)} |"
        )
    lines += [
        "",
        f"Total kcal MAE: {_num(summary.total_mae_kcal)} kcal,"
        f" MAPE {_num(summary.total_mape_pct, '%')}"
        f" ({summary.estimated}/{summary.cases} cases estimated)",
        f"Item kcal MAE: {_num(summary.item_mae_kcal)} kcal"
        f" ({summary.items_matched}/{summary.items_total} reference items matched)",
    ]
    return "\n".join(lines)


def prompt_version() -> str:
    """Changes with anything the model is sent besides the case itself."""
    template = "\n".join(build_prompt("{text}", n) for n in (0, 1))
    schema = json.dumps(estimate_schema(SUPPORTED_INTENTS).model_json_schema(), sort_keys=True)
    parts = (SYSTEM_PROMPT, template, schema)
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:8]


def write_results(
    set_dir: Path,
    config: dict[str, str | int | float | bool | None],
    results: Sequence[CaseResult],
    summary: Summary,
    now: datetime,
) -> Path:
    out_dir = set_dir / RESULTS_DIR
    out_dir.mkdir(exist_ok=True)
    model = str(config["model"]).replace("/", "_")
    path = out_dir / f"{now:%Y%m%dT%H%M%SZ}-{model}-{config['prompt_version']}.json"
    body = {
        "config": config,
        "summary": asdict(summary),
        "cases": [
            asdict(r)
            | {"abs_err": r.abs_err, "items": [asdict(i) | {"abs_err": i.abs_err} for i in r.items]}
            for r in results
        ],
    }
    path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def compare(set_dir: Path) -> str:
    """One row per saved run, oldest first, to compare prompt versions and models."""
    lines = [
        "| run | model | prompt | label | total MAE | MAPE | item MAE | estimated |",
        "|---|---|---|---|---:|---:|---:|---:|",
    ]
    for path in sorted((set_dir / RESULTS_DIR).glob("*.json")):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            c, s = body["config"], body["summary"]
            lines.append(
                f"| {path.stem} | {c['model']} | {c['prompt_version']} | {c.get('label') or ''}"
                f" | {_num(s['total_mae_kcal'])} | {_num(s['total_mape_pct'], '%')}"
                f" | {_num(s['item_mae_kcal'])} | {s['estimated']}/{s['cases']} |"
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EvalError(f"{path}: not a results file: {exc}") from exc
    return "\n".join(lines)


async def evaluate(
    model: ModelClient,
    model_id: str,
    set_dir: Path,
    settings: CalorieSettings,
    results: list[CaseResult],
) -> None:
    """Appends to results as each case finishes, so an interrupted run keeps what it paid for."""
    manifest = load_manifest(set_dir)
    # Every photo is checked before the first model call: a typo fails fast, not mid-run.
    images = [_images(set_dir, c, settings.photo_max_side_px) for c in manifest.cases]
    for case, case_images in zip(manifest.cases, images, strict=True):
        results.append(await run_case(model, model_id, case, case_images, settings))


def _client(home: Path) -> ClaudeCliModelClient:
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if not token:
        raise EvalError("CLAUDE_CODE_OAUTH_TOKEN is not set (from `claude setup-token`)")
    claude = shutil.which("claude")
    if claude is None:
        raise EvalError("claude CLI not found on PATH")
    configure_logging(logging.WARNING, secrets=[token])
    return ClaudeCliModelClient(Path(claude), SecretStr(token), home)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("set_dir", type=Path, help=f"directory with {MANIFEST} and the photos")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--label", help="free-form note stored with the results")
    parser.add_argument("--compare", action="store_true", help="tabulate the saved runs only")
    args = parser.parse_args(argv)
    settings = CalorieSettings()
    results: list[CaseResult] = []
    try:
        if args.compare:
            print(compare(args.set_dir))
            return 0
        # A fresh CLI home per run: nothing from the bot's ./data/claude is read or written.
        with tempfile.TemporaryDirectory(prefix="eval-claude-") as home:
            client = _client(Path(home))
            asyncio.run(evaluate(client, args.model, args.set_dir, settings, results))
    except EvalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (KeyboardInterrupt, Exception):
        if results:
            path = _save(args, settings, results, partial=True)
            print(f"Stopped early; saved {len(results)} case(s) to {path}", file=sys.stderr)
        raise
    path = _save(args, settings, results, partial=False)
    print(table(results, summarize(results)))
    print(f"\nSaved {path}")
    return 0


def _save(
    args: argparse.Namespace, settings: CalorieSettings, results: list[CaseResult], *, partial: bool
) -> Path:
    config: dict[str, str | int | float | bool | None] = {
        "model": args.model,
        "prompt_version": prompt_version(),
        "label": args.label,
        "photo_max_side_px": settings.photo_max_side_px,
        "min_confidence": settings.min_confidence,
        "partial": partial,
    }
    return write_results(args.set_dir, config, results, summarize(results), datetime.now(UTC))


if __name__ == "__main__":
    sys.exit(main())
