import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from reviewbot import cli, upgrade
from reviewbot.process import LaunchError

URL = "https://github.com/mysticcoders/reviewbot"


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def commit(path: Path, text: str) -> None:
    (path / "file").write_text(text, encoding="utf-8")
    git(path, "add", "file")
    git(path, "commit", "-q", "-m", text)


def receipt(prefix: Path, requirement: str, extra: str = "", others: str = "") -> upgrade.Install:
    """Write uv's receipt as uv 0.13 does, and an installed 0.5.0, then read it back."""
    (prefix / upgrade.RECEIPT).write_text(
        f'[tool]\nrequirements = [{{ name = "reviewbot", {requirement} }}{others}]\n{extra}'
        'entrypoints = [{ name = "reviewbot", install-path = "/b/reviewbot", from = "reviewbot" }]\n',
        encoding="utf-8",
    )
    info = prefix / "lib/python3.13/site-packages/reviewbot-0.5.0.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "direct_url.json").write_text(
        json.dumps({"url": URL, "vcs_info": {"vcs": "git", "commit_id": "abcdef123456"}}),
        encoding="utf-8",
    )
    return upgrade.find_install(prefix)


@pytest.fixture
def uv(monkeypatch):
    """Record uv commands instead of running them; everything else runs for real."""
    calls = []
    real = subprocess.run

    def fake_run(command, **kwargs):
        if command[0] != "uv":
            return real(command, **kwargs)
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(upgrade.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def clone(tmp_path):
    """A clone one commit behind its origin's `main`."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    commit(origin, "one")
    path = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True)
    commit(origin, "two")
    return path


def test_an_unpinned_install_is_left_to_uv(tmp_path, uv):
    install = receipt(tmp_path, f'git = "{URL}"')
    assert (install.url, install.rev, install.clone) == (URL, None, None)
    assert str(install.installed()) == "0.5.0 (abcdef1)"
    upgrade.upgrade(install)
    assert uv == [["uv", "tool", "upgrade", "reviewbot"]]


def test_a_clone_is_pulled_and_reinstalled(tmp_path, uv, clone):
    install = receipt(tmp_path, f'editable = "{clone}"')
    before = install.installed()
    upgrade.upgrade(install)
    assert (clone / "file").read_text(encoding="utf-8") == "two"
    assert install.installed() != before
    assert uv == [["uv", "tool", "upgrade", "reviewbot", "--reinstall-package", "reviewbot"]]


def test_a_clone_on_another_branch_or_with_changes_is_refused(tmp_path, uv, clone):
    install = receipt(tmp_path, f'editable = "{clone}"')
    (clone / "file").write_text("mine", encoding="utf-8")
    with pytest.raises(upgrade.UpgradeError, match="uncommitted changes"):
        upgrade.upgrade(install)
    assert (clone / "file").read_text(encoding="utf-8") == "mine"
    git(clone, "checkout", "-q", "--", "file")
    git(clone, "switch", "-q", "-c", "fix")
    with pytest.raises(upgrade.UpgradeError, match="on `fix`, not `main`"):
        upgrade.upgrade(install)
    git(clone, "switch", "-q", "--detach", "main")
    with pytest.raises(upgrade.UpgradeError, match="detached commit"):
        upgrade.upgrade(install)
    assert uv == []


def test_a_clone_that_diverged_is_refused(tmp_path, uv, clone):
    commit(clone, "local")
    with pytest.raises(LaunchError):
        upgrade.upgrade(receipt(tmp_path, f'editable = "{clone}"'))
    assert uv == []


def test_a_pinned_install_moves_to_the_newest_tag_and_keeps_its_options(tmp_path, uv, monkeypatch):
    tags = ["v0.9.0", "v0.10.0", "tsnet-v1.0.0", "v0.11.0-rc1"]
    monkeypatch.setattr(upgrade, "run_command", lambda *args: "\n".join(
        f"abc\trefs/tags/{tag}" for tag in tags
    ))
    install = receipt(
        tmp_path, f'extras = ["tailnet"], git = "{URL}?rev=v0.9.0"', 'python = "3.13"\n',
        ', { name = "httpx", specifier = ">=0.27" }',
    )
    upgrade.upgrade(install)
    assert uv == [[
        "uv", "tool", "install", "--force", f"reviewbot[tailnet] @ git+{URL}@v0.10.0",
        "--with", "httpx>=0.27", "--python", "3.13",
    ]]
    uv.clear()
    upgrade.upgrade(receipt(tmp_path, f'git = "{URL}?rev=v0.10.0"'))
    assert uv == []


def test_a_pinned_install_with_settings_it_cannot_repeat_is_refused(tmp_path, uv, monkeypatch):
    monkeypatch.setattr(upgrade, "run_command", lambda *args: "abc\trefs/tags/v0.6.0")
    pinned = f'git = "{URL}?rev=v0.5.0"'
    for install in (
        receipt(tmp_path, pinned, others=', { name = "x", editable = "/x" }'),
        receipt(tmp_path, pinned, 'constraints = [{ name = "rich", specifier = "<15" }]\n'),
    ):
        with pytest.raises(upgrade.UpgradeError, match="cannot repeat"):
            upgrade.upgrade(install)
    assert uv == []


def test_running_outside_a_uv_tool_is_explained(tmp_path):
    with pytest.raises(upgrade.UpgradeError, match="did not create"):
        upgrade.find_install(tmp_path)


class FakeInstall:
    """An install whose version is read once before and once after the upgrade."""

    def __init__(self, *versions):
        self.versions = [upgrade.Installed(version) for version in versions]

    def installed(self):
        return self.versions.pop(0)


def invoke(monkeypatch, install, doctor_exit=0):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, doctor_exit)

    monkeypatch.setattr(upgrade, "find_install", lambda: install)
    monkeypatch.setattr(upgrade, "upgrade", lambda install: None)
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    return CliRunner().invoke(cli.cli, ["upgrade"]), commands


def test_command_reports_the_change_and_runs_the_new_doctor(monkeypatch):
    result, commands = invoke(monkeypatch, FakeInstall("0.5.0", "0.6.0"))
    assert result.exit_code == 0, result.output
    assert "Upgraded ReviewBot 0.5.0 -> 0.6.0" in result.output
    assert "Restart" in result.output
    assert [command[1:] for command in commands] == [["-m", "reviewbot.cli", "doctor"]]


def test_command_says_when_doctor_finds_a_problem(monkeypatch):
    result, _ = invoke(monkeypatch, FakeInstall("0.5.0", "0.6.0"), doctor_exit=1)
    assert result.exit_code == 1
    assert "Restart" in result.output
    assert "upgraded, but" in result.output


def test_command_stops_when_nothing_changed(monkeypatch):
    result, commands = invoke(monkeypatch, FakeInstall("0.5.0", "0.5.0"))
    assert result.exit_code == 0
    assert "already up to date: 0.5.0" in result.output
    assert commands == []
