import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "is-latest-release"
TAGS = ["v0.3.0", "v0.4.0", "v0.4.1", "v0.5.0", "v0.10.0-rc1", "v0.9.0", "other"]


def _run(tag: str, tags: list[str]) -> str:
    listing = "".join(f"{i:040x}\trefs/tags/{t}\n" for i, t in enumerate(tags))
    result = subprocess.run(  # noqa: S603
        ["bash", str(SCRIPT), tag],  # noqa: S607
        input=listing,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.9.0", "true"),  # 0.9 > 0.5 by version, not by string
        ("v0.4.1", "false"),  # a backport after v0.5.0 must not move stable back
        ("v0.5.0", "false"),
        ("v0.10.0-rc1", "false"),  # pre-releases never move stable
    ],
)
def test_only_the_highest_final_release_moves_stable(tag: str, expected: str) -> None:
    assert _run(tag, TAGS) == expected


def test_a_new_highest_release_moves_stable() -> None:
    assert _run("v0.10.0", [*TAGS, "v0.10.0"]) == "true"


def test_the_first_release_moves_stable() -> None:
    assert _run("v0.1.0", ["v0.1.0"]) == "true"
