"""#25: the offline evaluation script, run here against a scripted model (never the real one)."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from bridge.core.model import ModelAPIError
from scripts import eval_calorie
from scripts.eval_calorie import EvalError, RefItem, load_manifest, match_items
from tests.fakes import ScriptedModel
from tests.test_calorie_handler import item, meal_payload
from tests.test_calorie_photos import jpeg

SAMPLE = Path(__file__).parent.parent / "eval" / "sample"


def make_set(tmp_path: Path, cases: list[dict[str, Any]]) -> Path:
    set_dir = tmp_path / "set"
    set_dir.mkdir()
    (set_dir / "manifest.yaml").write_text(yaml.safe_dump({"cases": cases}), encoding="utf-8")
    (set_dir / "a.jpg").write_bytes(jpeg())
    return set_dir


CASES = [
    {
        "id": "photo",
        "photos": ["a.jpg"],
        "text": "1 piring",
        "total_kcal": 600,
        "items": [{"name": "Nasi Goreng", "kcal": 500}, {"name": "kerupuk", "kcal": 100}],
    },
    {"id": "text", "text": "es teh 1 gelas", "total_kcal": 100},
    {"id": "down", "text": "soto", "total_kcal": 300},
]


def scripted(monkeypatch: pytest.MonkeyPatch, *responses: Any) -> ScriptedModel:
    model = ScriptedModel(*responses)
    monkeypatch.setattr(eval_calorie, "_client", lambda home: model)
    return model


def test_one_command_prints_the_error_table_and_saves_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_dir = make_set(tmp_path, CASES)
    model = scripted(
        monkeypatch,
        meal_payload(item("nasi goreng", 300, 550), item("telur", 50, 90)),
        meal_payload(item("es teh manis", 250, 80), confidence=0.3),
        ModelAPIError("down"),
    )
    code = eval_calorie.main([str(set_dir), "--model", "claude-haiku-5-5", "--label", "base"])
    assert code == 0
    out = capsys.readouterr().out
    assert "| photo | MealDraft | 600 | 640 | 40 | 1/2 | 50 |" in out
    assert "| text | Clarify | 100 | 80 | 20 | 0/0 | - |" in out
    assert "| down | ModelAPIError | 300 | - | - | 0/0 | - |" in out
    assert "Total kcal MAE: 30 kcal, MAPE 13% (2/3 cases estimated)" in out
    assert "Item kcal MAE: 50 kcal (1/2 reference items matched)" in out
    # The same call as the bot: one photo, the caption as data, the group's model choice.
    first = model.calls[0]
    assert (first.model, len(first.images)) == ("claude-haiku-5-5", 1)
    assert "<user_text>\n1 piring\n</user_text>" in first.prompt
    [saved] = (set_dir / "results").glob("*.json")
    assert saved.name.endswith(f"-claude-haiku-5-5-{eval_calorie.prompt_version()}.json")
    body = json.loads(saved.read_text(encoding="utf-8"))
    assert body["config"]["label"] == "base"
    assert body["summary"]["total_mae_kcal"] == 30
    assert body["cases"][0]["items"][0] == {
        "ref_name": "Nasi Goreng",
        "ref_kcal": 500,
        "est_name": "nasi goreng",
        "est_kcal": 550,
        "abs_err": 50,
    }
    assert eval_calorie.main([str(set_dir), "--compare"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 3
    assert (
        f"| claude-haiku-5-5 | {eval_calorie.prompt_version()} | base | 30 | 13% | 50 | 2/3 |"
        in rows[2]
    )


def test_out_of_scope_has_no_estimate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    set_dir = make_set(tmp_path, [CASES[1]])
    scripted(monkeypatch, meal_payload(intent="out_of_scope"))
    assert eval_calorie.main([str(set_dir)]) == 0
    [saved] = (set_dir / "results").glob("*.json")
    case = json.loads(saved.read_text(encoding="utf-8"))["cases"][0]
    assert (case["outcome"], case["est_kcal"]) == ("OutOfScope", None)


def test_items_match_by_name_once_each() -> None:
    refs = [
        RefItem(name="nasi", kcal=200),
        RefItem(name="nasi", kcal=100),
        RefItem(name="x", kcal=1),
    ]
    got = match_items(refs, [("Nasi  Putih", 210), ("sayur", 50)])
    assert [(i.est_name, i.abs_err) for i in got] == [
        ("Nasi  Putih", 10),
        (None, None),
        (None, None),
    ]


def test_exact_names_match_before_containment() -> None:
    refs = [RefItem(name="nasi", kcal=140), RefItem(name="nasi goreng", kcal=500)]
    got = match_items(refs, [("nasi goreng", 520), ("nasi", 130)])
    assert [(i.ref_name, i.est_name) for i in got] == [
        ("nasi", "nasi"),
        ("nasi goreng", "nasi goreng"),
    ]


def test_containment_pairs_the_longest_names_first() -> None:
    refs = [RefItem(name="nasi", kcal=140), RefItem(name="nasi goreng", kcal=500)]
    got = match_items(refs, [("nasi goreng spesial", 520), ("nasi putih", 130), ("  ", 9)])
    assert [(i.ref_name, i.est_name) for i in got] == [
        ("nasi", "nasi putih"),
        ("nasi goreng", "nasi goreng spesial"),
    ]


def test_empty_estimated_names_never_match() -> None:
    [got] = match_items([RefItem(name="teh", kcal=80)], [("", 5), (" ", 6)])
    assert got.est_name is None


@pytest.mark.parametrize(
    ("cases", "message"),
    [
        ([{"id": "a", "total_kcal": 1}], "needs photos or text"),
        ([{"id": "a", "text": "x", "total_kcal": 1}] * 2, "unique"),
        ([{"id": "a b", "text": "x", "total_kcal": 1}], "cases.0.id"),
        ([{"id": "a", "text": "x", "total_kcal": -1}], "total_kcal"),
        ([], "cases"),
    ],
)
def test_bad_manifest_is_rejected(tmp_path: Path, cases: list[Any], message: str) -> None:
    with pytest.raises(EvalError, match=message):
        load_manifest(make_set(tmp_path, cases))


@pytest.mark.parametrize(
    ("photo", "message"), [("../a.jpg", "outside"), ("missing.jpg", "cannot read")]
)
def test_bad_photo_stops_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    photo: str,
    message: str,
) -> None:
    set_dir = make_set(tmp_path, [{"id": "a", "photos": [photo], "total_kcal": 1}])
    (tmp_path / "a.jpg").write_bytes(jpeg())
    scripted(monkeypatch)
    assert eval_calorie.main([str(set_dir)]) == eval_calorie.EXIT_USAGE
    assert message in capsys.readouterr().err
    assert not (set_dir / "results").exists()


def test_photos_are_checked_before_the_first_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = {"id": "late", "photos": ["missing.jpg"], "total_kcal": 1}
    set_dir = make_set(tmp_path, [CASES[1], bad])
    model = scripted(monkeypatch, meal_payload())
    assert eval_calorie.main([str(set_dir)]) == eval_calorie.EXIT_USAGE
    assert "case late" in capsys.readouterr().err
    assert model.calls == []


class StopsAfterOne(ScriptedModel):
    def __init__(self, exc: BaseException, *responses: Any) -> None:
        super().__init__(*responses)
        self.exc = exc

    async def complete(self, schema: Any, **kw: Any) -> Any:
        if self.calls:
            raise self.exc
        return await super().complete(schema, **kw)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), RuntimeError("bug")])
def test_interrupted_run_saves_the_cases_done_so_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    set_dir = make_set(tmp_path, CASES)
    model = StopsAfterOne(exc, meal_payload(item("nasi goreng", 300, 550)))
    monkeypatch.setattr(eval_calorie, "_client", lambda home: model)
    with pytest.raises(type(exc)):
        eval_calorie.main([str(set_dir)])
    [saved] = (set_dir / "results").glob("*.json")
    body = json.loads(saved.read_text(encoding="utf-8"))
    assert body["config"]["partial"] is True
    assert [c["id"] for c in body["cases"]] == ["photo"]


def test_missing_token_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    assert eval_calorie.main([str(make_set(tmp_path, [CASES[1]]))]) == eval_calorie.EXIT_USAGE
    assert "CLAUDE_CODE_OAUTH_TOKEN" in capsys.readouterr().err


def test_tracked_sample_is_a_valid_set() -> None:
    manifest = load_manifest(SAMPLE)
    assert manifest.cases
    assert all(not c.photos for c in manifest.cases)  # no photos in git


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
@pytest.mark.parametrize(("extra", "has_flag"), [([], False), (["MODEL=claude-haiku-5-5"], True)])
def test_make_eval_passes_a_model_only_when_set(extra: list[str], has_flag: bool) -> None:
    root = SAMPLE.parent.parent
    dry = subprocess.run(  # noqa: S603
        ["make", "-n", "eval", "SET=eval/sample", *extra],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        env={k: v for k, v in os.environ.items() if k != "MODEL"},
    ).stdout
    assert ("--model" in dry) == has_flag


def test_prompt_version_changes_with_the_prompt_template_and_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = eval_calorie.prompt_version()
    monkeypatch.setattr(eval_calorie, "build_prompt", lambda text, n: f"v2 {text} {n}")
    template = eval_calorie.prompt_version()
    monkeypatch.undo()
    monkeypatch.setattr(eval_calorie, "estimate_schema", lambda intents: eval_calorie.RefItem)
    schema = eval_calorie.prompt_version()
    assert len({base, template, schema}) == 3


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    ("path", "ignored"),
    [
        ("eval/sample/manifest.yaml", False),
        ("eval/README.md", False),
        ("eval/sample/a.jpg", True),
        ("eval/sample/results/x.json", True),
        ("eval/mine/manifest.yaml", True),
    ],
)
def test_only_the_eval_notes_and_sample_manifest_are_tracked(path: str, ignored: bool) -> None:
    check = subprocess.run(  # noqa: S603
        ["git", "check-ignore", "-q", "--no-index", path],  # noqa: S607
        cwd=SAMPLE.parent.parent,
        check=False,
    )
    assert check.returncode == (0 if ignored else 1)
