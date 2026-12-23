import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from reviewbot import rex
from reviewbot.config import FILTERS_TABLE, load
from reviewbot.github import QueueStatus, ReviewCandidate
from reviewbot.launch import LaunchError

LABEL = "acme/demo #12 abcdef1 claude review"


def candidate(number: int = 12, repo: str = "acme/demo") -> ReviewCandidate:
    return ReviewCandidate(
        repo=repo, number=number, title="Fix", author="author",
        url="https://github.com/acme/demo/pull/12", updated_at="now",
        head_sha="abcdef123456", head_branch="fix", base_branch="main",
        is_draft=False, review_decision="REVIEW_REQUIRED", request_source="direct",
        last_review_state=None, last_review_sha=None,
        commits_since_review=0, checks="passing", status=QueueStatus.READY,
    )


def window(label: str, block: str) -> dict:
    return {
        "window_id": f"window:{block}", "label": label,
        "layers": [{"blocks": [{"block_id": block}]}],
    }


class FakeRex:
    """Stands in for the rex CLI and the bundled scripts: scripted windows, exits, results."""

    def __init__(self, windows=(), exited=None, script=(0, "block block:new\n")):
        self.calls = []
        self.scripts = []
        self.windows = list(windows)
        self.exited = exited
        self.result = script

    def run(self, *args, timeout=120, input=None):
        self.calls.append(args)
        if args[:2] == ("rex", "ls"):
            return json.dumps({"sessions": [{"session_id": "session:s"}]})
        if args[-1] == "session.view":
            return json.dumps({"windows": self.windows})
        if args[-1] == "process":
            return json.dumps({"last_exit": self.exited})
        return ""

    def script(self, name, target, args, timeout):
        self.scripts.append((name, target, args))
        return self.result


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("REX_SESSION", "session:s")

    def install(**kwargs):
        runner = FakeRex(**kwargs)
        monkeypatch.setattr(rex, "_run", runner.run)
        monkeypatch.setattr(rex, "_script", runner.script)
        return runner

    return install


def rex_config(tmp_path: Path, extra: str = ""):
    path = tmp_path / "config.toml"
    path.write_text(
        'watch = ["*"]\nmultiplexer = "rex"\nprompt = "p.md"\n' + extra
        + '[[agents]]\nname = "claude"\nkind = "claude"\ncommand = "claude"\n'
        'args = ["--model", "opus"]\n' + FILTERS_TABLE,
        encoding="utf-8",
    )
    return load(path)


def launch(tmp_path, extra: str = ""):
    config = rex_config(tmp_path, extra)
    return rex.open_session(config, candidate(), agent=config.agents[0], checkout=tmp_path)


def test_open_session_runs_launch_script_with_the_agent_command(tmp_path, fake):
    runner = fake()
    result = launch(tmp_path, 'rex_session = "reviews"\n')
    assert (result.handle, result.tab_label) == ("block:new", LABEL)
    assert runner.scripts == [("launch.lua", ("-s", "reviews"), {
        "label": LABEL, "cwd": str(tmp_path), "command": ["claude", "--model", "opus"],
    })]


def test_open_session_reports_an_unexpected_script_exit(tmp_path, fake):
    fake(script=(9, "block block:new\n"))
    with pytest.raises(LaunchError, match="exited 9"):
        launch(tmp_path)


def test_open_session_refuses_a_tab_whose_agent_is_still_running(tmp_path, fake):
    runner = fake(windows=[window(LABEL, "block:old")])
    with pytest.raises(LaunchError, match="already has an agent running"):
        launch(tmp_path)
    assert runner.scripts == []


def test_open_session_replaces_a_tab_whose_agent_exited(tmp_path, fake):
    runner = fake(windows=[window(LABEL, "block:old")], exited={"exit_code": 0})
    launch(tmp_path)
    assert ("rex", "window", "close", "-s", "session:s", "window:block:old") in runner.calls


def test_open_session_needs_a_session(tmp_path, fake, monkeypatch):
    fake()
    monkeypatch.delenv("REX_SESSION")
    with pytest.raises(LaunchError, match="set `rex_session`"):
        launch(tmp_path)


def test_send_prompt_detaches_the_prompt_script(tmp_path, monkeypatch):
    seen = {}

    def fake_popen(command, **kwargs):
        seen.update(kwargs, command=command, args=json.load(kwargs["stdin"]))

    monkeypatch.setattr(rex.subprocess, "Popen", fake_popen)
    config = replace(rex_config(tmp_path), work_dir=tmp_path / "work")
    rex.send_prompt(config, "block:b", "line one\nline two")
    assert seen["command"][:4] == ["rex", "do", "-b", "block:b"]
    assert Path(seen["command"][4]).name == "prompt.lua"
    assert seen["args"] == {"text": "line one\nline two", "wait": False}
    assert seen["start_new_session"] is True
    assert (tmp_path / "work" / rex.PROMPT_LOG).is_file()


def test_prompt_and_wait_maps_script_exits_to_errors(tmp_path, fake):
    config = rex_config(tmp_path)
    runner = fake(script=(0, ""))
    rex.prompt_and_wait(config, "block:b", "review it")
    assert runner.scripts[0][2] == {"text": "review it", "wait": True}
    fake(script=(2, "error rate limited\n"))
    with pytest.raises(LaunchError, match="reported an error: rate limited"):
        rex.prompt_and_wait(config, "block:b", "review it")
    fake(script=(3, ""))
    with pytest.raises(LaunchError, match="exited mid-turn"):
        rex.prompt_and_wait(config, "block:b", "review it")
    fake(script=(4, ""))
    with pytest.raises(LaunchError, match="exited before it was ready"):
        rex.prompt_and_wait(config, "block:b", "review it")


def test_active_review_keys_matches_tab_labels_in_any_session(tmp_path, fake):
    fake(windows=[window(LABEL, "block:a"), window("notes", "block:n")])
    candidates = [candidate(), candidate(13), candidate(repo="other/demo")]
    keys = rex.active_review_keys(rex_config(tmp_path), candidates)
    assert keys == {"acme/demo#12"}


def test_script_passes_args_as_a_json_file_and_raises_on_script_failure(monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["args"] = json.loads(Path(command[-1][1:]).read_text(encoding="utf-8"))
        assert Path(command[4]).name == "prompt.lua" and Path(command[4]).is_file()
        return subprocess.CompletedProcess(command, 1, "", "Error: boom")

    monkeypatch.setattr(rex.subprocess, "run", fake_run)
    with pytest.raises(LaunchError, match="prompt.lua failed: Error: boom"):
        rex._script("prompt.lua", ("-b", "block:b"), {"text": "hi"}, None)
    assert seen["command"][:3] == ["rex", "do", "-b"]
    assert seen["args"] == {"text": "hi"}
    assert not Path(seen["command"][-1][1:]).exists()


live = pytest.mark.skipif(
    not (shutil.which("rex") and os.environ.get("REX_SESSION")),
    reason="needs a running Rex server and session",
)


@pytest.fixture
def slow_agent(tmp_path):
    """A real Rex tab whose fake agent reports OSC 7501 status only once `answered` exists.

    Until then it is silent, like Codex asking about an update. Yields its block ID.
    """
    agent = tmp_path / "agent.sh"
    agent.write_text(
        "#!/bin/sh\n"
        "status() { printf '\\033]7501;state=%s:app=fake\\033\\\\' \"$1\"; }\n"
        "while [ ! -e answered ]; do sleep 0.1; done\n"
        "status idle\n"
        "while IFS= read -r line; do\n"
        "  case \"$line\" in *go*) status working; sleep 1; echo \"$line\" >> out.txt;"
        " status done;; esac\n"
        "done\n",
        encoding="utf-8",
    )
    agent.chmod(0o755)
    session = os.environ["REX_SESSION"]
    began = time.monotonic()
    code, output = rex._script(
        "launch.lua", ("-s", session),
        {"label": "reviewbot live test", "cwd": str(tmp_path), "command": [str(agent)]},
        timeout=40,
    )
    assert code == 0 and time.monotonic() - began < 10
    block = output.split()[1]
    yield block
    for window, blocks in rex._windows(rex._view(session)):
        if block in blocks:
            rex._run("rex", "window", "close", "-s", session, window["window_id"])


def wait_for(condition, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


@live
def test_live_prompts_wait_for_a_slow_agent_then_for_each_turn(tmp_path, slow_agent):
    config = rex_config(tmp_path)
    out = tmp_path / "out.txt"
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(rex.prompt_and_wait, config, slow_agent, "go one")
        time.sleep(1.5)
        assert not turn.done() and not out.exists()
        (tmp_path / "answered").touch()
        turn.result(timeout=20)
    assert "go one" in out.read_text(encoding="utf-8")
    rex.prompt_and_wait(config, slow_agent, "go two")
    assert "go two" in out.read_text(encoding="utf-8")


@live
def test_live_send_prompt_returns_before_the_agent_is_ready(tmp_path, slow_agent):
    config = replace(rex_config(tmp_path), work_dir=tmp_path)
    out = tmp_path / "out.txt"
    began = time.monotonic()
    rex.send_prompt(config, slow_agent, "go now")
    assert time.monotonic() - began < 1
    time.sleep(1.5)
    assert not out.exists()
    (tmp_path / "answered").touch()
    assert wait_for(out.exists), (tmp_path / rex.PROMPT_LOG).read_text(encoding="utf-8")
    assert "go now" in out.read_text(encoding="utf-8")


@live
def test_live_closing_the_tab_ends_the_wait(tmp_path, slow_agent):
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(rex.prompt_and_wait, rex_config(tmp_path), slow_agent, "go")
        time.sleep(1)
        rex._run("rex", "api", "call", "-s", os.environ["REX_SESSION"], "block.close",
                 json.dumps({"block_id": slow_agent}))
        with pytest.raises(LaunchError, match="exited before it was ready"):
            turn.result(timeout=20)
