"""Upgrade ReviewBot in place, the way it was installed with `uv tool install`.

uv records how a tool was installed in `uv-receipt.toml` in the tool's environment. An
install from a clone is pulled first, one pinned to a release tag is reinstalled at the
newest tag, and anything else is left to `uv tool upgrade`.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .process import run_command

RECEIPT = "uv-receipt.toml"
RELEASE_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
REINSTALLABLE = {"requirements", "entrypoints", "python"}


class UpgradeError(Exception):
    pass


@dataclass(frozen=True)
class Installed:
    """What is installed now: the version, and the commit when it is known."""

    version: str
    commit: str | None = None

    def __str__(self) -> str:
        return f"{self.version} ({self.commit[:7]})" if self.commit else self.version


@dataclass(frozen=True)
class Install:
    """How uv installed ReviewBot: from a clone or a Git URL, perhaps pinned to a revision."""

    prefix: Path
    clone: Path | None = None
    url: str | None = None
    rev: str | None = None
    extras: tuple[str, ...] = ()
    receipt: dict[str, Any] = field(default_factory=dict)

    @property
    def release(self) -> tuple[int, ...] | None:
        """The release version this install is pinned to, if its revision is a release tag."""
        return _release(self.rev or "")

    def installed(self) -> Installed:
        """Read the installed version from disk, since the running process may be older."""
        found = sorted(self.prefix.glob("lib/python*/site-packages/reviewbot-*.dist-info"))
        if not found:
            raise UpgradeError(f"ReviewBot is not installed in {self.prefix}")
        version = found[-1].name.removeprefix("reviewbot-").removesuffix(".dist-info")
        if self.clone:
            return Installed(version, run_command("git", "-C", str(self.clone), "rev-parse", "HEAD"))
        try:
            origin = json.loads((found[-1] / "direct_url.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Installed(version)
        return Installed(version, origin.get("vcs_info", {}).get("commit_id"))


def _release(tag: str) -> tuple[int, ...] | None:
    match = RELEASE_TAG.fullmatch(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def find_install(prefix: Path | None = None) -> Install:
    """Read uv's receipt for the environment ReviewBot is running from."""
    prefix = prefix or Path(sys.prefix)
    try:
        receipt = tomllib.loads((prefix / RECEIPT).read_text(encoding="utf-8"))["tool"]
        requirement = next(r for r in receipt["requirements"] if r["name"] == "reviewbot")
    except FileNotFoundError:
        raise UpgradeError(
            f"ReviewBot is running from {prefix}, which `uv tool install` did not create; "
            "upgrade it the way you installed it"
        ) from None
    except (OSError, tomllib.TOMLDecodeError, KeyError, StopIteration) as error:
        raise UpgradeError(f"could not read {prefix / RECEIPT}: {error!r}") from None
    extras = tuple(requirement.get("extras", ()))
    source = requirement.get("editable") or requirement.get("directory")
    if source:
        return Install(prefix, clone=Path(source), extras=extras, receipt=receipt)
    if "git" not in requirement:
        return Install(prefix, extras=extras, receipt=receipt)
    parts = urlsplit(requirement["git"])
    query = parse_qs(parts.query)
    rev = next((query[key][0] for key in ("rev", "tag", "branch") if key in query), None)
    url = urlunsplit(parts._replace(query="", fragment=""))
    return Install(prefix, url=url, rev=rev, extras=extras, receipt=receipt)


def _pull(clone: Path) -> None:
    """Fast-forward the clone's `main`, refusing to touch any other branch or local changes."""
    branch = run_command("git", "-C", str(clone), "branch", "--show-current")
    if branch != "main":
        raise UpgradeError(
            f"{clone} is on {f'`{branch}`' if branch else 'a detached commit'}, not `main`; "
            "switch to `main` and run this again"
        )
    if run_command("git", "-C", str(clone), "status", "--porcelain", "--untracked-files=no"):
        raise UpgradeError(f"{clone} has uncommitted changes; commit or stash them first")
    run_command("git", "-C", str(clone), "pull", "--ff-only", timeout=300)


def latest_release(url: str) -> str:
    """The highest `vX.Y.Z` tag in the repository; other tags, such as `tsnet-v*`, are ignored."""
    refs = run_command("git", "ls-remote", "--tags", "--refs", url)
    tags = [line.rsplit("refs/tags/", 1)[-1] for line in refs.splitlines()]
    releases = [tag for tag in tags if _release(tag)]
    if not releases:
        raise UpgradeError(f"{url} has no release tags")
    return max(releases, key=lambda tag: _release(tag) or ())


def _reinstall_command(install: Install, tag: str) -> list[str]:
    """The `uv tool install` for a new tag, repeating the extras, `--with` and Python in use.

    Refuses a receipt with anything it cannot repeat, rather than drop it silently.
    """
    extras = f"[{','.join(install.extras)}]" if install.extras else ""
    command = ["uv", "tool", "install", "--force", f"reviewbot{extras} @ git+{install.url}@{tag}"]
    others = [r for r in install.receipt["requirements"] if r["name"] != "reviewbot"]
    if set(install.receipt) - REINSTALLABLE or any(
        set(other) - {"name", "extras", "specifier"} for other in others
    ):
        raise UpgradeError(
            f"this install has uv settings that ReviewBot cannot repeat (see "
            f"{install.prefix / RECEIPT}); reinstall it yourself, starting from:\n"
            f"uv tool install --force '{command[-1]}'"
        )
    for other in others:
        more = f"[{','.join(other['extras'])}]" if other.get("extras") else ""
        command += ["--with", f"{other['name']}{more}{other.get('specifier', '')}"]
    if install.receipt.get("python"):
        command += ["--python", install.receipt["python"]]
    return command


def upgrade(install: Install) -> None:
    """Move the install to the newest version; uv's own output goes to the terminal."""
    command = ["uv", "tool", "upgrade", "reviewbot"]
    if install.clone:
        _pull(install.clone)
        command += ["--reinstall-package", "reviewbot"]
    elif install.url and install.release:
        tag = latest_release(install.url)
        if (_release(tag) or ()) <= install.release:
            return
        command = _reinstall_command(install, tag)
    try:
        code = subprocess.run(command, check=False).returncode
    except OSError as error:
        raise UpgradeError(f"could not run uv: {error}") from error
    if code:
        raise UpgradeError(f"`{' '.join(command[:3])}` exited {code}")
