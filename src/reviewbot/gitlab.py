"""GitLab access through the `glab` CLI: the review queue, MR status, issues, and launch helpers.

A GitLab repository is named with its host first, `host/group/project`, so it cannot be
mistaken for a GitHub `owner/repo`. Every API call names the host with `--hostname`, so
several GitLab servers can be watched at once.

GitLab records no "review at commit X". The status rules therefore compare times: the
user's latest approval or change request counts as a review, and a push after it makes
the MR `updated`. See `classify`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .models import (
    AuthoredPR,
    AuthoredStatus,
    ForgeError,
    Issue,
    QueueStatus,
    ReviewCandidate,
    ReviewerStatus,
)
from .process import run_command

REVIEW_NOTES = {
    "approved this merge request": "APPROVED",
    "requested changes": "CHANGES_REQUESTED",
}
PASSING = {"success", "skipped"}
FAILING = {"failed", "canceled"}


NAME, CHANGE, CHANGE_ABBR = "GitLab", "merge request", "MR"


class GlabError(ForgeError):
    """A `glab` command failed, or GitLab returned data ReviewBot cannot read."""


async def _glab(host: str, *args: str) -> str:
    """Run `glab` with `host` in GITLAB_HOST and return its output.

    Raises GlabError when `glab` cannot start, takes over 60 seconds, or exits non-zero.
    """
    command = " ".join(args)
    try:
        process = await asyncio.create_subprocess_exec(
            "glab", *args, env={**os.environ, "GITLAB_HOST": host},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise GlabError(f"could not run glab: {error}") from None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    except TimeoutError:
        process.kill()
        raise GlabError(f"glab {command} on {host} timed out after 60s") from None
    if process.returncode:
        raise GlabError(stderr.decode().strip() or f"glab {command} exited {process.returncode}")
    return stdout.decode()


async def _api(host: str, endpoint: str) -> Any:
    """GET one GitLab API endpoint on `host` through `glab api`, parsed from JSON."""
    raw = await _glab(host, "api", "--hostname", host, endpoint)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise GlabError(f"GitLab returned invalid JSON for {endpoint}: {error}") from None


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _utc(text: str) -> str:
    """An API time as UTC with a `Z`, so it sorts as text alongside GitHub's times."""
    if not text:
        return ""
    return _instant(text).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify(
    *, draft: bool, reviews: list[dict[str, str]], versions: list[dict[str, str]]
) -> tuple[QueueStatus, str | None, str | None]:
    """Decide an MR's queue status from the user's reviews and the MR's pushes.

    `reviews` holds `{"state", "at"}` items, with state `APPROVED` or `CHANGES_REQUESTED`.
    `versions` holds `{"at", "sha"}` items, one per push. Times may carry any UTC offset.
    Returns the status, the latest review's state, and the head commit it reviewed (the
    newest push at or before the review), or None for the last two when nothing applies.
    """
    if draft:
        return QueueStatus.DRAFT, None, None
    if not reviews:
        return QueueStatus.READY, None, None
    latest = max(reviews, key=lambda review: _instant(review["at"]))
    reviewed_at = _instant(latest["at"])
    pushes = sorted(versions, key=lambda version: _instant(version["at"]))
    before = [version for version in pushes if _instant(version["at"]) <= reviewed_at]
    sha = before[-1]["sha"] if before else None
    if any(_instant(version["at"]) > reviewed_at for version in pushes):
        return QueueStatus.UPDATED, latest["state"], sha
    if latest["state"] == "CHANGES_REQUESTED":
        return QueueStatus.CHANGES_REQUESTED, latest["state"], sha
    return QueueStatus.REVIEWED, latest["state"], sha


def _checks(pipeline: dict[str, Any] | None) -> str:
    status = (pipeline or {}).get("status")
    if not status:
        return "none"
    if status in PASSING:
        return "passing"
    if status in FAILING:
        return "failing"
    return "pending"


def _mr_endpoint(path: str, iid: int) -> str:
    return f"projects/{quote(path, safe='')}/merge_requests/{iid}"


async def _details(host: str, path: str, iid: int, login: str) -> ReviewCandidate:
    return await _candidate(host, path, iid, login, await _api(host, _mr_endpoint(path, iid)))


async def _candidate(
    host: str, path: str, iid: int, login: str, mr: dict[str, Any], source: str = "direct",
) -> ReviewCandidate:
    """Build the queue row for one MR from its record, its notes and its versions.

    `source` is the request source: `direct` when the MR lists the user as a reviewer.
    """
    base = _mr_endpoint(path, iid)
    notes, versions = await asyncio.gather(
        _api(host, f"{base}/notes?sort=desc&per_page=100"),
        _api(host, f"{base}/versions"),
    )
    reviews = [
        {"state": REVIEW_NOTES[note["body"]], "at": note["created_at"]}
        for note in notes
        if note.get("system") and (note.get("author") or {}).get("username") == login
        and note.get("body") in REVIEW_NOTES
    ]
    pushes = [{"at": item["created_at"], "sha": item["head_commit_sha"]} for item in versions]
    draft = bool(mr.get("draft"))
    status, review_state, review_sha = classify(draft=draft, reviews=reviews, versions=pushes)
    return ReviewCandidate(
        repo=f"{host}/{path}", number=iid, title=mr.get("title", ""),
        author=(mr.get("author") or {}).get("username", "unknown"),
        url=mr.get("web_url", ""), updated_at=_utc(mr.get("updated_at", "")),
        head_sha=mr.get("sha", ""), head_branch=mr.get("source_branch", ""),
        base_branch=mr.get("target_branch", ""), is_draft=draft,
        # shortcut: GitLab approvals are not mapped to a review decision, and commits since
        # the review are not counted; add both when a view needs them.
        review_decision="", request_source=source,
        last_review_state=review_state, last_review_sha=review_sha, commits_since_review=0,
        checks=_checks(mr.get("head_pipeline")), status=status, forge="gitlab",
    )


async def one_pr(repo: str, number: int) -> ReviewCandidate:
    """Look one MR up directly, for launching it: it must be open and not the user's own.

    `repo` is `host/path`. The request source is `direct` when the MR lists the user as a
    reviewer, else `none`. Raises GlabError for a closed, merged or own MR, or a failed call.
    """
    host, path = repo.split("/", 1)
    login, mr = await asyncio.gather(
        _api(host, "user"), _api(host, _mr_endpoint(path, number)),
    )
    login = login["username"]
    state = mr.get("state") or "not found"
    if state != "opened":
        raise GlabError(f"{repo}!{number} is {state}, not open")
    if (mr.get("author") or {}).get("username") == login:
        raise GlabError(f"{repo}!{number} is your own MR")
    reviewers = {(item or {}).get("username") for item in mr.get("reviewers") or []}
    source = "direct" if login in reviewers else "none"
    return await _candidate(host, path, number, login, mr, source)


def _watched(repo: str, entries: tuple[str, ...]) -> bool:
    wanted = repo.lower()
    return any(
        wanted == entry.lower() or wanted.startswith(entry.lower() + "/") for entry in entries
    )


async def review_queue(host: str, entries: tuple[str, ...]) -> list[ReviewCandidate]:
    """Open MRs on `host` that list the signed-in user as a reviewer, newest first.

    `entries` are watch entries on this host (`host`, `host/group` or `host/group/project`);
    an MR is kept when its project is one of them or lies below one.
    """
    login = (await _api(host, "user"))["username"]
    # shortcut: one page of 100 MRs; paginate when a reviewer has more open requests.
    listed = await _api(
        host, f"merge_requests?scope=all&state=opened&reviewer_username={login}&per_page=100",
    )
    wanted = []
    for item in listed:
        path = item["references"]["full"].rsplit("!", 1)[0]
        if _watched(f"{host}/{path}", entries):
            wanted.append((path, item["iid"]))
    candidates = await asyncio.gather(
        *(_details(host, path, iid, login) for path, iid in wanted)
    )
    return sorted(candidates, key=lambda item: item.updated_at, reverse=True)


MINE_ROLES = {"author": "author_username", "assignee": "assignee_username"}


def _authored_status(mr: dict[str, Any], checks: str, reviewers: list) -> AuthoredStatus:
    """Map an MR onto the My PRs statuses.

    GitLab approvals and requested changes are not read, so an MR with reviewers and no
    other problem is `waiting`; see the `shortcut:` below.
    """
    if mr.get("draft"):
        return AuthoredStatus.DRAFT
    if mr.get("has_conflicts"):
        return AuthoredStatus.CONFLICTS
    if checks == "failing":
        return AuthoredStatus.CHECKS_FAILING
    if not reviewers:
        return AuthoredStatus.NEEDS_REVIEWERS
    return AuthoredStatus.WAITING


async def _authored(host: str, path: str, item: dict[str, Any], roles: tuple[str, ...]) -> AuthoredPR:
    """Build the My PRs row for one MR; its detail record holds the head pipeline."""
    mr = await _api(host, _mr_endpoint(path, item["iid"]))
    checks = _checks(mr.get("head_pipeline"))
    # shortcut: reviewers show as requested; map GitLab approvals when a view needs them.
    reviewers = [
        ReviewerStatus(name=person["username"], is_team=False, state="PENDING", requested=True, stale=False)
        for person in mr.get("reviewers") or ()
    ]
    return AuthoredPR(
        repo=f"{host}/{path}", number=item["iid"], title=mr.get("title", ""),
        url=mr.get("web_url", ""), updated_at=_utc(mr.get("updated_at", "")),
        head_sha=mr.get("sha", ""), head_branch=mr.get("source_branch", ""),
        base_branch=mr.get("target_branch", ""), is_draft=bool(mr.get("draft")),
        review_decision="", mergeable="CONFLICTING" if mr.get("has_conflicts") else "",
        checks=checks, reviewers=reviewers, suggested=[],
        status=_authored_status(mr, checks, reviewers), roles=roles, forge="gitlab",
    )


async def my_prs(host: str, entries: tuple[str, ...], view: str, stale_days: int) -> list[AuthoredPR]:
    """Open MRs on `host` under the watch `entries` that the user authored or is assigned to.

    The filters match GitHub's My PRs: `all`, `ready` (no drafts), `needs-action` and
    `stale` (no activity for `stale_days`). Rows are newest first.
    """
    if view not in ("all", "ready", "needs-action", "stale"):
        raise GlabError(f"unknown My PRs filter `{view}`")
    login = (await _api(host, "user"))["username"]
    # shortcut: one page of 100 MRs per role; paginate when someone has more.
    pages = await asyncio.gather(*(
        _api(host, f"merge_requests?scope=all&state=opened&{field}={login}&per_page=100")
        for field in MINE_ROLES.values()
    ))
    found: dict[tuple[str, int], tuple[dict[str, Any], list[str]]] = {}
    for role, page in zip(MINE_ROLES, pages, strict=True):
        for item in page:
            path = item["references"]["full"].rsplit("!", 1)[0]
            if _watched(f"{host}/{path}", entries):
                found.setdefault((path, item["iid"]), (item, []))[1].append(role)
    prs = await asyncio.gather(*(
        _authored(host, path, item, tuple(roles)) for (path, _), (item, roles) in found.items()
    ))
    cutoff = (datetime.now(UTC) - timedelta(days=stale_days)).date().isoformat()
    kept = [pr for pr in prs if {
        "all": True, "ready": not pr.is_draft, "needs-action": pr.needs_action,
        "stale": pr.updated_at[:10] < cutoff,
    }[view]]
    return sorted(kept, key=lambda pr: pr.updated_at, reverse=True)


def _issue(host: str, item: dict[str, Any]) -> Issue:
    return Issue(
        repo=f"{host}/{item['references']['full'].rsplit('#', 1)[0]}", number=item["iid"],
        title=item.get("title", ""), url=item.get("web_url", ""),
        updated_at=_utc(item.get("updated_at", "")), labels=tuple(item.get("labels") or ()),
        assignees=tuple(person["username"] for person in item.get("assignees") or ()),
        forge="gitlab",
    )


async def _entry_issues(host: str, entry: str, query: str) -> list[dict[str, Any]]:
    """Issues under one watch entry: the whole host, else a group, else a project.

    A watch entry does not say whether its path is a group or a project, so a 404 for the
    group means the path is a project. Any other error is raised.
    """
    path = entry[len(host) + 1:]
    if not path:
        return await _api(host, f"issues?scope=all&{query}")
    try:
        return await _api(host, f"groups/{quote(path, safe='')}/issues?{query}")
    except GlabError as error:
        if "404" not in str(error):
            raise
    return await _api(host, f"projects/{quote(path, safe='')}/issues?{query}")


async def issues(
    host: str, entries: tuple[str, ...], view: str, labels: tuple[str, ...],
) -> list[Issue]:
    """Open issues on `host` under the watch `entries`, for one issue tab, newest first.

    `assigned` keeps issues assigned to the user, from one search of the whole host.
    `claimable` keeps issues with no assignee and at least one of `labels`, or every
    unassigned issue when `labels` is empty. It asks each entry once per label, because
    GitLab's label filter needs all the labels it is given.
    """
    # shortcut: one page of 100 issues per call; paginate when someone has more.
    if view == "assigned":
        login = (await _api(host, "user"))["username"]
        listed = await _api(
            host, f"issues?scope=all&state=opened&assignee_username={login}&per_page=100",
        )
    elif view == "claimable":
        filters = [f"&labels={quote(label, safe='')}" for label in labels] or [""]
        pages = await asyncio.gather(*(
            _entry_issues(host, entry, f"state=opened&assignee_id=None{each}&per_page=100")
            for entry in entries for each in filters
        ))
        listed = [item for page in pages for item in page]
    else:
        raise GlabError(f"unknown issue view `{view}`")
    found: dict[str, Issue] = {}
    for item in (_issue(host, raw) for raw in listed):
        found.setdefault(item.key, item)
    kept = [item for item in found.values() if _watched(item.repo, entries)]
    return sorted(kept, key=lambda item: item.updated_at, reverse=True)


async def claim(repo: str, number: int) -> None:
    """Add the user to the issue's assignees on GitLab; other assignees stay.

    `repo` is `host/path`. Raises GlabError when the call fails.
    """
    host = repo.split("/", 1)[0]
    login = (await _api(host, "user"))["username"]
    await _glab(
        host, "issue", "update", str(number), "-R", f"https://{repo}", "--assignee", f"+{login}",
    )


TARGET = re.compile(
    r"(?:https://)?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/((?:[^/\s!]+/)+[^/\s!]+)"
    r"(?:!|/-/merge_requests/)(\d+)/?"
)


def parse_target(text: str) -> tuple[str, int] | None:
    """Read `host/group/project!iid` or a GitLab MR URL into `host/path` and the MR number.

    Surrounding spaces are ignored. Returns None when the text is neither form.
    """
    match = TARGET.fullmatch(text.strip())
    if not match:
        return None
    return f"{match.group(1).lower()}/{match.group(2)}", int(match.group(3))


def head_ref(number: int) -> str:
    """The ref that holds an MR's head commit on GitLab."""
    return f"merge-requests/{number}/head"


def clone(repo: str, destination: Path) -> None:
    """Clone `host/path` with `glab` when it is installed, else with plain `git` over SSH.

    `glab` gets the path and the host in GITLAB_HOST, so it keeps its configured protocol;
    given an https:// URL it would clone over HTTPS. Without `glab`, SSH is used, because
    ReviewBot is meant for projects where the user has write access and an SSH key.
    Raises LaunchError when the clone fails or takes longer than ten minutes.
    """
    host, path = repo.split("/", 1)
    if shutil.which("glab"):
        run_command(
            "glab", "repo", "clone", path, str(destination), timeout=600,
            env={"GITLAB_HOST": host},
        )
    else:
        run_command("git", "clone", f"git@{host}:{path}.git", str(destination), timeout=600)


def auth_status(host: str) -> tuple[bool, str]:
    """Whether `glab` is signed in to `host`, with a short detail for `reviewbot doctor`."""
    result = subprocess.run(
        ["glab", "auth", "status", "--hostname", host], capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        return True, "authenticated"
    return False, f"run `glab auth login --hostname {host}`"


def web_command(kind: str, repo: str, number: int) -> list[str] | None:
    """The `glab` command that opens an MR (`kind` "pr") or issue ("issue") in the browser.

    Returns None when `glab` is not installed; the caller then opens the URL itself.
    """
    if shutil.which("glab") is None:
        return None
    command = "mr" if kind == "pr" else "issue"
    return ["glab", command, "view", str(number), "-R", f"https://{repo}", "--web"]
