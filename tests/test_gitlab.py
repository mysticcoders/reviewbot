"""GitLab as a second forge: config, keys, status rules, targets, commands and the queue."""
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

DATA = Path(__file__).parent / "data"
TARGETS = json.loads((DATA / "gitlab_targets.json").read_text())
CLASSIFY = json.loads((DATA / "gitlab_classify.json").read_text())
QUEUE = json.loads((DATA / "gitlab" / "queue.json").read_text())
HOST = "gitlab.example.org"

FORGES = f'''
[[forges]]
host = "{HOST}"
kind = "gitlab"
'''


def write(tmp_path, watch, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(f'multiplexer = "herdr"\nwatch = {json.dumps(watch)}\n{extra}', encoding="utf-8")
    return path


def test_watch_splits_github_and_hosted_entries(tmp_path):
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp", f"{HOST}/camp/sub/tool"], FORGES))
    assert config.scope.owners == ("acme",)
    assert config.scope.hosted == (f"{HOST}/camp", f"{HOST}/camp/sub/tool")
    assert config.scope.watches_github
    assert config.forges == {HOST: "gitlab"}


def test_hosted_only_watch_skips_github(tmp_path):
    from reviewbot.config import load

    config = load(write(tmp_path, [f"{HOST}/camp"], FORGES))
    assert not config.scope.watches_github
    assert not config.scope.is_all


@pytest.mark.parametrize(("watch", "extra", "message"), [
    ([f"{HOST}/camp"], "", f"no `[[forges]]` entry for `{HOST}`"),
    (["acme"], '[[forges]]\nhost = "x.example.org"\nkind = "gitea"\n', "kind must be one of"),
    (["acme"], '[[forges]]\nhost = "github.com"\nkind = "gitlab"\n', "github.com"),
    (["acme"], FORGES + FORGES, "more than once"),
])
def test_invalid_forges(tmp_path, watch, extra, message):
    from reviewbot.config import ConfigError, load

    with pytest.raises(ConfigError, match=re.escape(message)):
        load(write(tmp_path, watch, extra))


def candidate(**changes):
    from reviewbot.models import QueueStatus, ReviewCandidate

    fields = {
        "repo": f"{HOST}/camp/tool", "number": 7, "title": "t", "author": "noa", "url": "u",
        "updated_at": "", "head_sha": "b" * 40, "head_branch": "h", "base_branch": "develop",
        "is_draft": False, "review_decision": "", "request_source": "direct",
        "last_review_state": None, "last_review_sha": None, "commits_since_review": 0,
        "checks": "none", "status": QueueStatus.READY, "forge": "gitlab",
    }
    return ReviewCandidate(**{**fields, **changes})


def test_gitlab_key_and_tab_marker_use_bang():
    from reviewbot.launch import review_marker

    item = candidate()
    assert item.key == f"{HOST}/camp/tool!7"
    assert review_marker(item) == f"{HOST}/camp/tool !7 "


def test_github_key_is_unchanged():
    from reviewbot.launch import review_marker

    item = candidate(repo="acme/api", number=12, forge="github")
    assert item.key == "acme/api#12"
    assert review_marker(item) == "acme/api #12 "


@pytest.mark.parametrize("case", CLASSIFY, ids=[case["name"] for case in CLASSIFY])
def test_classify(case):
    from reviewbot import gitlab

    status, state, sha = gitlab.classify(
        draft=case["draft"], reviews=case["reviews"], versions=case["versions"],
    )
    assert [status.value, state, sha] == case["expected"]


@pytest.mark.parametrize("case", TARGETS, ids=[case["text"] for case in TARGETS])
def test_gitlab_parses_targets(case):
    from reviewbot import gitlab

    expected = tuple(case["expected"]) if case["expected"] else None
    assert gitlab.parse_target(case["text"]) == expected


def test_gitlab_head_ref():
    from reviewbot import gitlab

    assert gitlab.head_ref(7) == "merge-requests/7/head"


@pytest.mark.parametrize(("installed", "expected"), [
    (True, ["glab", "mr", "view", "7", "-R", f"https://{HOST}/camp/tool", "--web"]),
    (False, None),
])
def test_gitlab_web_command_needs_glab(monkeypatch, installed, expected):
    from reviewbot import gitlab

    monkeypatch.setattr(gitlab.shutil, "which", lambda name: f"/bin/{name}" if installed else None)
    assert gitlab.web_command("pr", f"{HOST}/camp/tool", 7) == expected


@pytest.mark.parametrize(("installed", "expected"), [
    # glab keeps its configured protocol (SSH or HTTPS) only when given the path, with the
    # host in GITLAB_HOST; given an https:// URL, it clones over HTTPS.
    (True, (("glab", "repo", "clone", "camp/tool", "DEST"), {"GITLAB_HOST": HOST})),
    (False, (("git", "clone", f"git@{HOST}:camp/tool.git", "DEST"), None)),
])
def test_gitlab_clone_prefers_glab(monkeypatch, installed, expected):
    from reviewbot import gitlab

    seen = []
    monkeypatch.setattr(gitlab.shutil, "which", lambda name: f"/bin/{name}" if installed else None)
    monkeypatch.setattr(
        gitlab, "run_command", lambda *args, **kwargs: seen.append((args, kwargs.get("env"))),
    )
    gitlab.clone(f"{HOST}/camp/tool", Path("DEST"))
    assert seen == [expected]


@pytest.mark.parametrize(("code", "expected"), [
    (0, (True, "authenticated")),
    (1, (False, f"run `glab auth login --hostname {HOST}`")),
])
def test_gitlab_auth_status(monkeypatch, code, expected):
    from reviewbot import gitlab

    seen = []

    def run(args, **kwargs):
        seen.append(args)
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(gitlab.subprocess, "run", run)
    assert gitlab.auth_status(HOST) == expected
    assert seen == [["glab", "auth", "status", "--hostname", HOST]]


def fake_api(monkeypatch, data=QUEUE):
    from reviewbot import gitlab

    calls = []

    async def api(host, endpoint):
        calls.append((host, endpoint))
        return data[endpoint]

    monkeypatch.setattr(gitlab, "_api", api)
    return calls


def test_review_queue_reads_watched_merge_requests(monkeypatch):
    from reviewbot import gitlab

    calls = fake_api(monkeypatch)
    [item] = asyncio.run(gitlab.review_queue(HOST, (f"{HOST}/camp",)))
    assert {host for host, _ in calls} == {HOST}
    assert item.key == f"{HOST}/camp/sub/tool!7"
    assert item.forge == "gitlab"
    assert (item.title, item.author, item.head_branch, item.base_branch) == (
        "Add the parser", "noa", "parser", "develop")
    assert item.head_sha == "b" * 40
    assert item.status.value == "updated"
    assert (item.last_review_state, item.last_review_sha) == ("APPROVED", "a" * 40)
    assert item.checks == "passing"
    assert item.request_source == "direct"
    assert item.url == "https://gitlab.example.org/camp/sub/tool/-/merge_requests/7"


def test_review_queue_watching_the_whole_host(monkeypatch):
    from reviewbot import gitlab

    detail = QUEUE["projects/camp%2Fsub%2Ftool/merge_requests/7"]
    fake_api(monkeypatch, {
        **QUEUE,
        "projects/other%2Fthing/merge_requests/3": {
            **detail, "iid": 3, "updated_at": "2026-11-06T09:00:00Z"},
        "projects/other%2Fthing/merge_requests/3/notes?sort=desc&per_page=100": [],
        "projects/other%2Fthing/merge_requests/3/versions": [],
    })
    items = asyncio.run(gitlab.review_queue(HOST, (HOST,)))
    assert [item.key for item in items] == [f"{HOST}/other/thing!3", f"{HOST}/camp/sub/tool!7"]


def test_backend_routes_by_host():
    from reviewbot import forge, github, gitlab

    config = SimpleNamespace(forges={HOST: "gitlab"})
    assert forge.backend(config, f"{HOST}/camp/tool") is gitlab
    assert forge.backend(config, "acme/api") is github


def test_forge_queue_merges_github_and_gitlab(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    seen = []

    async def github_queue(scope):
        seen.append(("github", scope.owners))
        return [candidate(repo="acme/api", number=1, forge="github", updated_at="2026-11-01")]

    async def gitlab_queue(host, paths):
        seen.append(("gitlab", host, paths))
        return [candidate(updated_at="2026-11-02")]

    monkeypatch.setattr(github, "review_queue", github_queue)
    monkeypatch.setattr(gitlab, "review_queue", gitlab_queue)
    items = asyncio.run(forge.review_queue(config))
    assert [item.key for item in items] == [f"{HOST}/camp/tool!7", "acme/api#1"]
    assert sorted(seen) == [("github", ("acme",)), ("gitlab", HOST, (f"{HOST}/camp",))]


def test_forge_queue_skips_unwatched_github(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab
    from reviewbot.config import load

    config = load(write(tmp_path, [f"{HOST}/camp"], FORGES))

    async def github_queue(scope):
        raise AssertionError("GitHub is not watched")

    async def gitlab_queue(host, paths):
        return []

    monkeypatch.setattr(github, "review_queue", github_queue)
    monkeypatch.setattr(gitlab, "review_queue", gitlab_queue)
    assert asyncio.run(forge.review_queue(config)) == []


WORDS = json.loads((DATA / "forge_words.json").read_text())
TEMPLATES = sorted((Path(__file__).parents[1] / "src/reviewbot/_resources/prompts").glob("*.md"))


@pytest.mark.parametrize("case", WORDS, ids=[case["forge"] for case in WORDS])
def test_prompt_fields_name_the_forge(case):
    from reviewbot.launch import prompt_fields

    fields = prompt_fields(candidate(forge=case["forge"], repo=case["repo"]), "fake")
    assert {name: fields[name] for name in case["expected"]} == case["expected"]


@pytest.mark.parametrize("template", TEMPLATES, ids=[path.name for path in TEMPLATES])
def test_bundled_prompts_do_not_say_github_for_gitlab(template):
    from reviewbot.launch import render_prompt

    text = render_prompt(template.read_text(encoding="utf-8"), candidate(), "fake")
    assert "{forge}" not in text and "{change" not in text
    assert not re.search(r"GitHub|pull request|\bPRs?\b", text), text


ONE_PR = json.loads((DATA / "gitlab_one_pr.json").read_text())
MR_7 = "projects/camp%2Fsub%2Ftool/merge_requests/7"


@pytest.mark.parametrize("case", ONE_PR, ids=[case["name"] for case in ONE_PR])
def test_gitlab_one_pr(monkeypatch, case):
    from reviewbot import gitlab

    mr = case["mr"]
    fake_api(monkeypatch, {**QUEUE, MR_7: {
        **QUEUE[MR_7], "state": mr["state"], "author": {"username": mr["author"]},
        "reviewers": [{"username": name} for name in mr["reviewers"]],
    }})
    if "error" in case:
        with pytest.raises(gitlab.GlabError, match=re.escape(case["error"])):
            asyncio.run(gitlab.one_pr(f"{HOST}/camp/sub/tool", 7))
        return
    item = asyncio.run(gitlab.one_pr(f"{HOST}/camp/sub/tool", 7))
    assert (item.key, item.request_source) == (f"{HOST}/camp/sub/tool!7", case["expected"])


def test_launch_looks_a_gitlab_mr_up_directly(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from reviewbot import cli, gitlab
    from reviewbot import config as cfg

    path = tmp_path / "config.toml"
    monkeypatch.setattr(cfg, "CONFIG_PATH", path)
    init = ["init", "-w", "acme", "--multiplexer", "herdr", "--agent", "claude:c"]
    assert CliRunner().invoke(cli.cli, init).exit_code == 0
    path.write_text(path.read_text(encoding="utf-8") + FORGES, encoding="utf-8")
    asked, launched = [], []

    async def one_pr(repo, number):
        asked.append((repo, number))
        return candidate(request_source="none")

    monkeypatch.setattr(gitlab, "one_pr", one_pr)
    monkeypatch.setattr(cli, "_queue", lambda *args: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(cli, "_do_launch", lambda config, item, agent: launched.append(item.key))
    result = CliRunner().invoke(cli.cli, ["launch", f"{HOST}/camp/tool!7", "--agent", "claude"])
    assert result.exit_code == 0, result.output
    assert asked == [(f"{HOST}/camp/tool", 7)]
    assert launched == [f"{HOST}/camp/tool!7"]


def test_stale_open_prs_keep_old_gitlab_requests(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    seen = []

    async def github_open(scope, view, stale_days):
        seen.append((view, stale_days))
        return [candidate(repo="acme/api", number=1, forge="github", updated_at="2001-01-01T00:00:00Z")]

    async def gitlab_queue(host, paths):
        return [
            candidate(number=2, updated_at="2000-01-01T00:00:00Z"),
            candidate(number=3, updated_at="2999-01-01T00:00:00Z"),
        ]

    monkeypatch.setattr(github, "open_prs", github_open)
    monkeypatch.setattr(gitlab, "review_queue", gitlab_queue)
    items = asyncio.run(forge.open_prs(config, "stale", 14))
    assert [item.key for item in items] == ["acme/api#1", f"{HOST}/camp/tool!2"]
    assert seen == [("stale", 14)]


@pytest.mark.parametrize("view", ["involves", "all"])
def test_wide_open_prs_filters_are_github_only(monkeypatch, tmp_path, view):
    from reviewbot import forge, github, gitlab
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))

    async def github_open(scope, view, stale_days):
        return []

    async def gitlab_queue(host, paths):
        raise AssertionError("GitLab has no search for this filter yet")

    monkeypatch.setattr(github, "open_prs", github_open)
    monkeypatch.setattr(gitlab, "review_queue", gitlab_queue)
    assert asyncio.run(forge.open_prs(config, view, 14)) == []


def test_init_keeps_gitlab_entries_and_names_the_forge(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from reviewbot import cli
    from reviewbot import config as cfg

    path = tmp_path / "config.toml"
    monkeypatch.setattr(cfg, "CONFIG_PATH", path)
    init = ["init", "-w", "acme", "-w", f"{HOST}/camp", "--multiplexer", "herdr"]
    result = CliRunner().invoke(cli.cli, init)
    assert result.exit_code == 0, result.output
    config = cfg.load(path)
    assert (config.scope.owners, config.scope.hosted) == (("acme",), (f"{HOST}/camp",))
    assert config.forges == {HOST: "gitlab"}


def failing_gitlab(monkeypatch, github_items):
    from reviewbot import github, gitlab

    async def github_queue(scope):
        if github_items is None:
            raise github.GhError("GitHub is down")
        return github_items

    async def gitlab_queue(host, paths):
        raise gitlab.GlabError("401 Unauthorized")

    monkeypatch.setattr(github, "review_queue", github_queue)
    monkeypatch.setattr(gitlab, "review_queue", gitlab_queue)


def test_one_failing_forge_keeps_the_others(monkeypatch, tmp_path):
    from reviewbot import forge
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    failing_gitlab(monkeypatch, [candidate(repo="acme/api", number=1, forge="github")])
    items = asyncio.run(forge.open_prs(config, "requested", 14))
    assert [item.key for item in items] == ["acme/api#1"]
    assert items.errors == (f"{HOST}: 401 Unauthorized",)


def test_every_forge_failing_raises(monkeypatch, tmp_path):
    from reviewbot import forge
    from reviewbot.config import load
    from reviewbot.models import ForgeError

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    failing_gitlab(monkeypatch, None)
    message = f"GitHub: GitHub is down; {HOST}: 401 Unauthorized"
    with pytest.raises(ForgeError, match=re.escape(message)):
        asyncio.run(forge.open_prs(config, "requested", 14))


def test_board_shows_the_rows_and_the_failed_forge(monkeypatch, tmp_path):
    from reviewbot.board import Board
    from reviewbot.config import load

    board = Board(load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES)))
    failing_gitlab(monkeypatch, [candidate(repo="acme/api", number=1, forge="github")])
    monkeypatch.setattr("reviewbot.board.active_review_keys", lambda config, items: set())
    board.refresh(wanted={"queue": "requested"})
    snapshot = board.snapshot({"queue": "requested"})
    assert [row["key"] for row in snapshot["queue"]] == ["acme/api#1"]
    assert snapshot["errors"]["queue"] == f"{HOST}: 401 Unauthorized"


def test_status_prints_mr_keys_with_bang_and_warns_of_a_failed_forge(monkeypatch, tmp_path):
    from click.testing import CliRunner

    from reviewbot import cli, gitlab
    from reviewbot import config as cfg

    monkeypatch.setattr(cfg, "CONFIG_PATH", write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    failing_gitlab(monkeypatch, [candidate(repo="acme/api", number=1, forge="github")])
    result = CliRunner().invoke(cli.cli, ["status", "--filter", "requested"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    assert "api#1" in result.output
    assert f"{HOST}: 401 Unauthorized" in result.output

    async def one_mr(host, paths):
        return [candidate()]

    monkeypatch.setattr(gitlab, "review_queue", one_mr)
    monkeypatch.setattr(cli, "active_review_keys", lambda config, items: set())
    result = CliRunner().invoke(cli.cli, ["status", "-w", f"{HOST}/camp/tool"], env={"COLUMNS": "200"})
    assert "tool!7" in result.output and "tool#7" not in result.output, result.output


MINE = json.loads((DATA / "gitlab" / "mine.json").read_text())
MINE_CASES = json.loads((DATA / "gitlab_mine.json").read_text())


def stale_days(before: str) -> int:
    """Days back from today to `before`, so a fixed cutoff never expires."""
    from datetime import UTC, date, datetime

    return (datetime.now(UTC).date() - date.fromisoformat(before)).days


@pytest.mark.parametrize("case", MINE_CASES, ids=[case["name"] for case in MINE_CASES])
def test_gitlab_my_prs(monkeypatch, case):
    from reviewbot import gitlab

    fake_api(monkeypatch, MINE)
    entries = tuple(f"{HOST}/{entry}" if entry else HOST for entry in case["entries"])
    query = gitlab.my_prs(HOST, entries, case["view"], stale_days(case.get("stale_before", "2000-01-01")))
    if "error" in case:
        with pytest.raises(gitlab.GlabError, match=case["error"]):
            asyncio.run(query)
        return
    found = [[item.key, item.status.value, item.role_label] for item in asyncio.run(query)]
    assert found == [[f"{HOST}/{key}", status, role] for key, status, role in case["expected"]]


def test_gitlab_my_pr_fields(monkeypatch):
    from reviewbot import gitlab

    fake_api(monkeypatch, MINE)
    found = asyncio.run(gitlab.my_prs(HOST, (f"{HOST}/camp",), "all", 14))
    item = next(pr for pr in found if pr.number == 14)
    assert (item.repo, item.forge, item.key) == (f"{HOST}/camp/tool", "gitlab", f"{HOST}/camp/tool!14")
    assert (item.title, item.head_branch, item.base_branch) == ("Change 14", "b14", "develop")
    assert item.url == "https://gitlab.example.org/camp/tool/-/merge_requests/14"
    assert item.updated_at == "2026-11-08T09:00:00Z"
    assert (item.checks, [reviewer.name for reviewer in item.reviewers]) == ("failing", ["eli"])


def test_my_prs_merge_forges(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab
    from reviewbot.config import load

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FORGES))
    asked = []

    async def github_mine(scope, view, days):
        asked.append(("github", view))
        raise github.GhError("GitHub is down")

    async def gitlab_mine(host, entries, view, days):
        asked.append((host, entries, view))
        return []

    monkeypatch.setattr(github, "my_prs", github_mine)
    monkeypatch.setattr(gitlab, "my_prs", gitlab_mine)
    found = asyncio.run(forge.my_prs(config, "ready", 14))
    assert set(asked) == {("github", "ready"), (HOST, (f"{HOST}/camp",), "ready")}
    assert list(found) == []
    assert found.errors == ("GitHub: GitHub is down",)


@pytest.mark.parametrize("caller", ["reviewbot.board", "reviewbot.cli", "reviewbot.tui.app"])
def test_my_prs_callers_read_every_forge(caller):
    import importlib

    from reviewbot import forge

    assert importlib.import_module(caller).my_prs is forge.my_prs
