"""Stand-in for `podman` in deploy script tests: image state in $FAKE_PODMAN_STATE (JSON)."""

import itertools
import json
import os
import sys
from pathlib import Path
from typing import Any

State = dict[str, Any]


def _image(state: State, ref: str) -> dict[str, Any]:
    # Untagged images stay addressable by ID, as in podman.
    by_id = state.get("untagged", {}) | {
        i.get("id", i["digest"]): i for i in state["images"].values()
    }
    image: dict[str, Any] = state["images"].get(ref) or by_id[ref]
    return image


def _inspect(state: State, fmt: str, ref: str) -> str:
    if ref not in state["images"]:
        sys.exit(125)
    image = _image(state, ref)
    if "RepoDigests" in fmt:
        return "".join(f"{d}\n" for d in image.get("repo_digests", []))
    if fmt == "{{.Id}}":
        return str(image.get("id", image["digest"])) + "\n"
    if ".Digest" in fmt:
        return str(image["digest"]) + "\n"
    label = fmt.split('"')[1]
    return str(image.get("labels", {}).get(label, "<no value>")) + "\n"


def _tag(state: State, src: str, dst: str) -> None:
    if dst in state["images"]:
        old = state["images"][dst]
        state.setdefault("untagged", {})[old.get("id", old["digest"])] = old
    state["images"][dst] = dict(_image(state, src))


def _build(state: State, args: list[str]) -> None:
    labels = {}
    tag = ""
    for flag, value in itertools.pairwise(args):
        if flag == "--label":
            key, _, val = value.partition("=")
            labels[key] = val
        elif flag == "-t":
            tag = value
    if state.get("build_fails"):
        sys.exit(1)
    state["images"][tag] = {"digest": f"sha256:built-{len(state['calls'])}", "labels": labels}


def main(argv: list[str]) -> None:
    path = Path(os.environ["FAKE_PODMAN_STATE"])
    state: State = json.loads(path.read_text())
    state["calls"].append(argv)
    out = ""
    try:
        match argv:
            case ["pull", ref]:
                if state.get("pull_failures", 0) > 0:
                    state["pull_failures"] -= 1
                    sys.exit(125)
                if ref not in state["images"]:
                    sys.exit(125)
            case ["image", "inspect", "--format", fmt, ref]:
                out = _inspect(state, fmt, ref)
            case ["image", "exists", ref]:
                if ref not in state["images"]:
                    sys.exit(1)
            case ["tag", src, dst]:
                _tag(state, src, dst)
            case ["untag", ref, name]:
                assert ref == name, "untag without the name drops every tag"
                del state["images"][name]
            case ["build", *rest]:
                _build(state, rest)
            case _:
                out = state.get("outputs", {}).get(" ".join(argv[:2]), "")
                code = state.get("exit_codes", {}).get(" ".join(argv[:2]), 0)
                if code:
                    sys.stdout.write(out)
                    path.write_text(json.dumps(state))
                    sys.exit(code)
    finally:
        path.write_text(json.dumps(state))
    sys.stdout.write(out)


if __name__ == "__main__":
    main(sys.argv[1:])
