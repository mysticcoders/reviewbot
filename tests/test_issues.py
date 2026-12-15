"""Assigned issues and Claimable issues: listing on each forge, claiming, config and the TUI tabs."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from reviewbot.config import FILTERS_TABLE, ConfigError, Filters, Scope, load

DATA = Path(__file__).parent / "data"
GITHUB_CASES = json.loads((DATA / "github_issues.json").read_text())
GITLAB_CASES = json.loads((DATA / "gitlab_issues.json").read_text())
GITLAB_API = json.loads((DATA / "gitlab" / "issues.json").read_text())
HOST = "gitlab.example.org"
FORGES = f'[[forges]]\nhost = "{HOST}"\nkind = "gitlab"\n'
GITHUB_ROW = {
    "number": 5, "repository": {"nameWithOwner": "acme/api"}, "title": "Parser drops tabs",
    "url": "https://github.com/acme/api/issues/5", "updatedAt": "2026-11-05T09:00:00Z",
    "labels": [{"name": "bug"}], "assignees": [{"login": "me"}, {"login": "noa"}],
}


def issue(repo="acme/demo", number=5, forge="github", updated_at="2026-11-05T09:00:00Z", **changes):
    from reviewbot.models import Issue

    fields = {
        "repo": repo, "number": number, "title": "Fix it", "url": f"https://x/{number}",
        "updated_at": updated_at, "labels": ("help wanted",), "assignees": (), "forge": forge,
    }
    return Issue(**{**fields, **changes})


@pytest.mark.parametrize("case", GITHUB_CASES, ids=[case["name"] for case in GITHUB_CASES])
def test_github_issues(monkeypatch, case):
    from reviewbot import github

    searches = []

    async def run(*args, **kwargs):
        assert args[:3] == ("gh", "search", "issues")
        searches.append(list(args[3:args.index("--state")]))
        return json.dumps([GITHUB_ROW])

    monkeypatch.setattr(github, "_run", run)
    found = asyncio.run(github.issues(Scope.parse(case["watch"]), case["view"], tuple(case["labels"])))
    assert searches == case["searches"]
    assert [item.key for item in found] == case["expected"]


def test_github_issue_fields(monkeypatch):
    from reviewbot import github

    async def run(*args, **kwargs):
        return json.dumps([GITHUB_ROW])

    monkeypatch.setattr(github, "_run", run)
    [item] = asyncio.run(github.issues(Scope.parse(["acme"]), "assigned", ()))
    assert (item.repo, item.number, item.title, item.url, item.updated_at, item.forge) == (
        "acme/api", 5, "Parser drops tabs", "https://github.com/acme/api/issues/5",
        "2026-11-05T09:00:00Z", "github",
    )
    assert (item.labels, item.assignees) == (("bug",), ("me", "noa"))


def test_github_claim_adds_me(monkeypatch):
    from reviewbot import github

    seen = []

    async def run(*args, **kwargs):
        seen.append(args)
        return ""

    monkeypatch.setattr(github, "_run", run)
    asyncio.run(github.claim("acme/api", 5))
    assert seen == [("gh", "issue", "edit", "5", "--repo", "acme/api", "--add-assignee", "@me")]


def fake_gitlab(monkeypatch):
    from reviewbot import gitlab

    async def api(host, endpoint):
        assert host == HOST
        if endpoint not in GITLAB_API:
            raise gitlab.GlabError("404 Not Found")
        return GITLAB_API[endpoint]

    monkeypatch.setattr(gitlab, "_api", api)


@pytest.mark.parametrize("case", GITLAB_CASES, ids=[case["name"] for case in GITLAB_CASES])
def test_gitlab_issues(monkeypatch, case):
    from reviewbot import gitlab

    fake_gitlab(monkeypatch)
    entries = tuple(f"{HOST}/{entry}" if entry else HOST for entry in case["entries"])
    query = gitlab.issues(HOST, entries, case["view"], tuple(case["labels"]))
    if "error" in case:
        with pytest.raises(gitlab.GlabError, match=case["error"]):
            asyncio.run(query)
        return
    assert [item.key for item in asyncio.run(query)] == [f"{HOST}/{key}" for key in case["expected"]]


def test_gitlab_issue_fields(monkeypatch):
    from reviewbot import gitlab

    fake_gitlab(monkeypatch)
    [item] = asyncio.run(gitlab.issues(HOST, (f"{HOST}/camp",), "assigned", ()))
    assert (item.repo, item.number, item.title, item.forge) == (
        f"{HOST}/camp/tool", 5, "Parser drops tabs", "gitlab")
    assert item.url == "https://gitlab.example.org/camp/tool/-/issues/5"
    assert item.updated_at == "2026-11-05T09:00:00Z"
    assert (item.labels, item.assignees) == (("bug",), ("dana", "noa"))


def test_gitlab_claim_adds_me_and_keeps_others(monkeypatch):
    from reviewbot import gitlab

    fake_gitlab(monkeypatch)
    seen = []

    async def glab(host, *args):
        seen.append((host, args))
        return ""

    monkeypatch.setattr(gitlab, "_glab", glab)
    asyncio.run(gitlab.claim(f"{HOST}/camp/tool", 5))
    assert seen == [(HOST, ("issue", "update", "5", "-R", f"https://{HOST}/camp/tool", "--assignee", "+dana"))]


def write(tmp_path, watch=("acme",), filters=FILTERS_TABLE, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(
        f'multiplexer = "herdr"\nwatch = {json.dumps(list(watch))}\n{extra}{filters}', encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(("line", "expected"), [
    ("", ()),
    ("claimable_labels = []", ()),
    ('claimable_labels = ["help wanted", "good first issue"]', ("help wanted", "good first issue")),
])
def test_claimable_labels(tmp_path, line, expected):
    assert load(write(tmp_path, filters=FILTERS_TABLE + line + "\n")).filters.claimable_labels == expected


@pytest.mark.parametrize("line", [
    'claimable_labels = "help wanted"', 'claimable_labels = [""]', "claimable_labels = [1]",
])
def test_bad_claimable_labels(tmp_path, line):
    with pytest.raises(ConfigError, match="`claimable_labels` must be a list of label names"):
        load(write(tmp_path, filters=FILTERS_TABLE + line + "\n"))


def test_forge_issues_merge_both_forges_with_the_configured_labels(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab

    labels = 'claimable_labels = ["help wanted", "good first issue"]\n'
    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], FILTERS_TABLE + labels, FORGES))
    seen = []

    async def github_issues(scope, view, labels):
        seen.append(("github", scope.owners, view, labels))
        return [issue(updated_at="2026-11-01T00:00:00Z")]

    async def gitlab_issues(host, entries, view, labels):
        seen.append(("gitlab", entries, view, labels))
        return [issue(repo=f"{HOST}/camp/tool", forge="gitlab", updated_at="2026-11-02T00:00:00Z")]

    monkeypatch.setattr(github, "issues", github_issues)
    monkeypatch.setattr(gitlab, "issues", gitlab_issues)
    found = asyncio.run(forge.issues(config, "claimable"))
    assert [item.key for item in found] == [f"{HOST}/camp/tool#5", "acme/demo#5"]
    both = ("help wanted", "good first issue")
    assert sorted(seen) == [
        ("github", ("acme",), "claimable", both), ("gitlab", (f"{HOST}/camp",), "claimable", both),
    ]


def test_one_failing_forge_keeps_the_other_issues(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], extra=FORGES))

    async def github_issues(*args):
        return [issue()]

    async def gitlab_issues(*args):
        raise gitlab.GlabError("401 Unauthorized")

    monkeypatch.setattr(github, "issues", github_issues)
    monkeypatch.setattr(gitlab, "issues", gitlab_issues)
    found = asyncio.run(forge.issues(config, "assigned"))
    assert [item.key for item in found] == ["acme/demo#5"]
    assert found.errors == (f"{HOST}: 401 Unauthorized",)


def test_forge_claim_routes_to_the_issues_forge(monkeypatch, tmp_path):
    from reviewbot import forge, github, gitlab

    config = load(write(tmp_path, ["acme", f"{HOST}/camp"], extra=FORGES))
    seen = []

    async def claim(name, repo, number):
        seen.append((name, repo, number))

    monkeypatch.setattr(github, "claim", lambda repo, number: claim("github", repo, number))
    monkeypatch.setattr(gitlab, "claim", lambda repo, number: claim("gitlab", repo, number))
    asyncio.run(forge.claim(config, issue(repo=f"{HOST}/camp/tool", forge="gitlab")))
    asyncio.run(forge.claim(config, issue()))
    assert seen == [("gitlab", f"{HOST}/camp/tool", 5), ("github", "acme/demo", 5)]


def tui_app(monkeypatch, tmp_path, labels=("help wanted",), claim_error=None):
    from reviewbot.tui import app as tui

    asked, claimed = [], []
    lists = {
        "assigned": [issue(number=1, assignees=("me",))],
        "claimable": [issue(number=7), issue(number=8, updated_at="2026-11-01T00:00:00Z")],
    }

    async def nothing(*args):
        return []

    async def issues(config, view):
        asked.append(view)
        return list(lists[view])

    async def claim(config, item):
        if claim_error:
            raise claim_error
        claimed.append(item.key)

    for name in ("open_prs", "my_prs", "notifications"):
        monkeypatch.setattr(tui, name, nothing)
    monkeypatch.setattr(tui, "issues", issues)
    monkeypatch.setattr(tui, "claim", claim)
    monkeypatch.setattr(tui, "active_review_keys", lambda config, candidates: set())
    config = SimpleNamespace(
        scope=Scope.parse(["acme"]), launchers=[], agents=[], path=tmp_path, multiplexer_name="rex",
        filters=Filters("requested", "all", "all", ("pr", "issue"), 14, claimable_labels=labels),
    )
    return tui, tui.ReviewQueueApp(config), asked, claimed


def label(app, tab):
    return str(app.query_one("#tabs").get_tab(tab).label)


def test_tui_assigned_and_claimable_tabs_and_claim(monkeypatch, tmp_path):
    tui, app, asked, claimed = tui_app(monkeypatch, tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("4")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app._assigned_table.row_count == 1
            assert label(app, tui.ASSIGNED_TAB) == "Assigned issues (1) [4]"
            await pilot.press("s")
            await pilot.pause()
            assert claimed == []
            await pilot.press("5")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert label(app, tui.CLAIMABLE_TAB) == "Claimable issues (2) [5]"
            await pilot.press("s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert claimed == ["acme/demo#7"]
            assert app._claimable_table.row_count == 1
            assert "Claimed acme/demo#7" in str(app._status_line.render())
            assert label(app, tui.CLAIMABLE_TAB) == "Claimable issues (1) [5]"
            assert set(asked) == {"assigned", "claimable"}

    asyncio.run(scenario())


def test_tui_failed_claim_keeps_the_row(monkeypatch, tmp_path):
    from reviewbot.models import ForgeError

    _, app, _, _ = tui_app(monkeypatch, tmp_path, claim_error=ForgeError("no permission"))

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.press("5")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app._claimable_table.row_count == 2
            assert "no permission" in str(app._status_line.render())

    asyncio.run(scenario())


def test_tui_without_claimable_labels_lists_every_unassigned_issue(monkeypatch, tmp_path):
    tui, app, asked, _ = tui_app(monkeypatch, tmp_path, labels=())

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.press("5")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert asked == ["claimable"]
            assert label(app, tui.CLAIMABLE_TAB) == "Claimable issues (2) [5]"

    asyncio.run(scenario())
