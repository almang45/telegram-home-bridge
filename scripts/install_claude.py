"""Download the pinned Claude Code CLI and check its SHA-256, for locally built images only.

Stdlib only: it runs in the Dockerfile's `claude` stage and, on the deploy host, on top of the
published `runtime` image (deploy/bundled/Containerfile). Never run it in CI.

    python install_claude.py /usr/local/bin/claude
"""

import hashlib
import platform
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

# Checksums are copied from the release's manifest.json after verifying manifest.json.sig against
# Anthropic's release key 31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE.
VERSION = "2.1.353"
SHA256 = {
    "linux-x64": "6c8bbf41f69362e84ab62bfc261cd6d191de8c8c004fe4c4a93774e4c08df399",
    "linux-arm64": "c0a351036fc325af165946ea617f801764388bfa24adf211f778fcbcefb5b75c",
}
_PLATFORMS = {"x86_64": "linux-x64", "amd64": "linux-x64", "aarch64": "linux-arm64"}
URL = "https://downloads.claude.ai/claude-code-releases/{version}/{platform}/claude"
TIMEOUT_S = 120

Opener = Callable[[str], BinaryIO]


class InstallError(Exception):
    """The download failed or did not match the pinned checksum; nothing was installed."""


def _open(url: str) -> BinaryIO:
    return urllib.request.urlopen(url, timeout=TIMEOUT_S)  # type: ignore[no-any-return]  # noqa: S310  # fixed https URL


def platform_for(machine: str) -> str:
    try:
        return _PLATFORMS[machine.lower()]
    except KeyError:
        raise InstallError(f"no Claude Code build for {machine!r}") from None


def install(dest: Path, machine: str, opener: Opener = _open) -> None:
    target = platform_for(machine)
    url = URL.format(version=VERSION, platform=target)
    partial = dest.with_name(dest.name + ".partial")
    digest = hashlib.sha256()
    try:
        with opener(url) as resp, partial.open("wb") as out:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise InstallError(f"download {url}: {exc}") from exc
    if digest.hexdigest() != SHA256[target]:
        partial.unlink()
        raise InstallError(f"claude {VERSION} {target}: sha256 {digest.hexdigest()} mismatch")
    partial.chmod(0o755)
    partial.replace(dest)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.exit("usage: install_claude.py DEST")
    try:
        install(Path(args[0]), platform.machine())
    except InstallError as exc:
        sys.exit(str(exc))
    print(f"installed claude {VERSION} at {args[0]}")


if __name__ == "__main__":
    main()
