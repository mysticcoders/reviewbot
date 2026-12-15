"""GitHub access through the `gh` CLI: the queues, PR status classification, and launch helpers."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Scope
from .models import (
    AuthoredPR,
    AuthoredStatus,
    ForgeError,
    Issue,
    Notification,
    QueueStatus,
    ReviewCandidate,
    ReviewerStatus,
)
from .process import run_command

NAME, CHANGE, CHANGE_ABBR = "GitHub", "pull request", "PR"


class GhError(ForgeError):
    """A `gh` command failed, or GitHub returned data ReviewBot cannot read."""


_TRANSIENT_MARKERS = (
    "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
    "unexpected end of JSON input", "timed out after",
)


def _transient(error: GhError) -> bool:
    """GitHub 5xx responses, truncated bodies, and timeouts are worth retrying."""
    return any(marker in str(error) for marker in _TRANSIENT_MARKERS)


async def _run_once(*args: str, timeout: float) -> str:
    """Run one `gh` command; a timeout or a cancelled caller kills and reaps the process."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        if proc.returncode is None:
            proc.kill()
            await asyncio.shield(proc.wait())
        if isinstance(error, TimeoutError):
            raise GhError(f"timed out after {timeout}s: {' '.join(args)}") from None
        raise
    if proc.returncode != 0:
        message = stderr.decode("utf-8", errors="replace").strip()
        raise GhError(message or f"exit {proc.returncode}: {' '.join(args)}")
    return stdout.decode("utf-8", errors="replace")


async def _run(*args: str, timeout: float = 60.0, attempts: int = 3) -> str:
    """Run a gh command, retrying transient GitHub failures with a short backoff."""
    for attempt in range(1, attempts + 1):
        try:
            return await _run_once(*args, timeout=timeout)
        except GhError as error:
            if attempt == attempts or not _transient(error):
                raise
            await asyncio.sleep(attempt)
    raise AssertionError("unreachable")


async def current_login() -> str:
    return (await _run("gh", "api", "user", "--jq", ".login")).strip()


def _check_status(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return "none"
    if any(
        check.get("status") != "COMPLETED"
        and check.get("state") not in {"SUCCESS", "FAILURE", "ERROR"}
        for check in checks
    ):
        return "pending"
    outcomes = {
        str(check.get("conclusion") or check.get("state") or "").upper()
        for check in checks
    }
    if outcomes & {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"}:
        return "failing"
    return "passing"


def _request_source(requests: list[dict[str, Any]], login: str, requested: bool = True) -> str:
    """How the user was asked to review: `direct`, `team:<slug>`, or `none` when not asked."""
    if not requested:
        return "none"
    if any(request.get("login") == login for request in requests):
        return "direct"
    teams = [
        request.get("slug") or request.get("name")
        for request in requests
        if request.get("__typename") == "Team"
    ]
    return f"team:{teams[0]}" if teams and teams[0] else "team"


def _classify(
    *, is_draft: bool, head_sha: str, reviews: list[dict[str, Any]], login: str
) -> tuple[QueueStatus, str | None, str | None]:
    mine = [review for review in reviews if (review.get("author") or {}).get("login") == login]
    mine.sort(key=lambda review: review.get("submittedAt") or "")
    latest = mine[-1] if mine else None
    if is_draft:
        return QueueStatus.DRAFT, None, None
    if latest is None:
        return QueueStatus.READY, None, None
    state = str(latest.get("state") or "").upper()
    review_sha = (latest.get("commit") or {}).get("oid")
    if review_sha != head_sha:
        return QueueStatus.UPDATED, state, review_sha
    status = (
        QueueStatus.CHANGES_REQUESTED
        if state == "CHANGES_REQUESTED"
        else QueueStatus.REVIEWED
    )
    return status, state, review_sha


DETAIL_CONCURRENCY = 8


async def _details(
    summary: dict[str, Any], login: str, requested: bool, gate: asyncio.Semaphore,
) -> ReviewCandidate:
    repo = summary["repository"]["nameWithOwner"]
    number = summary["number"]
    async with gate:
        raw = await _details_raw(repo, number)
    return _candidate(repo, number, json.loads(raw), login, requested)


async def _details_raw(repo: str, number: int) -> str:
    return await _run(
        "gh", "pr", "view", str(number), "--repo", repo, "--json",
        "number,title,state,isDraft,headRefOid,headRefName,baseRefName,"
        "reviewDecision,reviewRequests,reviews,statusCheckRollup,commits,"
        "updatedAt,url,author",
    )


def _candidate(
    repo: str, number: int, data: dict[str, Any], login: str, requested: bool,
) -> ReviewCandidate:
    status, review_state, review_sha = _classify(
        is_draft=data.get("isDraft", False), head_sha=data.get("headRefOid", ""),
        reviews=data.get("reviews") or [], login=login,
    )
    commits = [commit.get("oid") for commit in data.get("commits") or []]
    if review_sha and review_sha != data.get("headRefOid"):
        commits_since = (
            len(commits) - commits.index(review_sha) - 1
            if review_sha in commits else len(commits)
        )
    else:
        commits_since = 0
    return ReviewCandidate(
        repo=repo, number=number, title=data.get("title", ""),
        author=(data.get("author") or {}).get("login", "unknown"),
        url=data.get("url", ""), updated_at=data.get("updatedAt", ""),
        head_sha=data.get("headRefOid", ""), head_branch=data.get("headRefName", ""),
        base_branch=data.get("baseRefName", ""), is_draft=data.get("isDraft", False),
        review_decision=data.get("reviewDecision", "") or "",
        request_source=_request_source(data.get("reviewRequests") or [], login, requested),
        last_review_state=review_state, last_review_sha=review_sha,
        commits_since_review=commits_since,
        checks=_check_status(data.get("statusCheckRollup") or []), status=status,
    )


def _search_filters(scope: Scope) -> list[list[str]]:
    """One `gh search` filter per owner plus one for all listed repos; one empty filter for everything."""
    if scope.is_all:
        return [[]]
    filters = [["--owner", owner] for owner in scope.owners]
    if scope.repos:
        filters.append([arg for repo in scope.repos for arg in ("--repo", repo)])
    return filters


OPEN_SEARCH: dict[str, list[str]] = {
    "requested": ["--review-requested", "@me"],
    "stale": ["--review-requested", "@me"],
    "involves": ["--involves", "@me"],
    "all": [],
}


def stale_cutoff(stale_days: int) -> str:
    """The date before which a PR with no activity counts as stale."""
    return (datetime.now(UTC) - timedelta(days=stale_days)).date().isoformat()


async def _open_summaries(filters: list[str], person: list[str]) -> list[dict[str, Any]]:
    raw = await _run(
        "gh", "search", "prs", *filters, *person,
        "--state", "open", "--archived=false",
        "--limit", "200", "--sort", "updated", "--order", "desc",
        "--json", "number,repository,author",
    )
    return json.loads(raw)


async def _requested_summaries(filters: list[str]) -> list[dict[str, Any]]:
    return await _open_summaries(filters, OPEN_SEARCH["requested"])


def _dedupe(items: list[dict[str, Any]], key) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result = []
    for item in items:
        identity = key(item)
        if identity not in seen:
            seen.add(identity)
            result.append(item)
    return result


TEAM_SEARCH_SECONDS = 15.0


async def one_pr(repo: str, number: int) -> ReviewCandidate:
    """Look one PR up directly, for launching it: it must be open and not the user's own.

    A review request naming the user is read from the PR itself, and settles it. Only
    otherwise is the Open PRs search for the repository asked, to find a request through
    one of the user's teams; that search is best effort and limited to a few seconds, so
    if it fails or is slow the PR still launches, marked as not requested.
    """
    login, raw = await asyncio.gather(current_login(), _details_raw(repo, number))
    data = json.loads(raw)
    state = str(data.get("state") or "").upper()
    if state != "OPEN":
        raise GhError(f"{repo}#{number} is {state.lower() or 'not found'}, not open")
    if (data.get("author") or {}).get("login") == login:
        raise GhError(f"{repo}#{number} is your own PR")
    requests = data.get("reviewRequests") or []
    requested = any(request.get("login") == login for request in requests)
    if not requested and requests:
        try:
            asked = await asyncio.wait_for(
                _requested_summaries(["--repo", repo]), TEAM_SEARCH_SECONDS,
            )
        except (GhError, OSError, TimeoutError):
            asked = []
        requested = any(item.get("number") == number for item in asked)
    return _candidate(repo, number, data, login, requested)


def _summary_key(item: dict[str, Any]) -> str:
    return f"{item['repository']['nameWithOwner']}#{item['number']}".lower()


async def open_prs(scope: Scope, view: str, stale_days: int) -> list[ReviewCandidate]:
    """Open PRs in scope for one Open PRs filter, newest activity first.

    `requested` asks for the user's review; `stale` is the same with no activity for
    `stale_days`; `involves` is any PR the user is part of; `all` is every open PR in the
    watched repositories. The last two leave out the user's own PRs, which My PRs shows,
    and mark the rows that do not request the user's review.
    """
    if view not in OPEN_SEARCH:
        raise GhError(f"unknown Open PRs filter `{view}`")
    if view == "all" and scope.is_all:
        raise GhError(
            'the `all` filter needs owners or repositories in `watch`; with "*" it would '
            "search every open PR on GitHub"
        )
    person = list(OPEN_SEARCH[view])
    if view == "stale":
        person += ["--updated", f"<{stale_cutoff(stale_days)}"]
    filters = _search_filters(scope)
    asks = [_open_summaries(f, person) for f in filters]
    if view in ("involves", "all"):
        asks += [_requested_summaries(f) for f in filters]
    login, *batches = await asyncio.gather(current_login(), *asks)
    found = [item for batch in batches[:len(filters)] for item in batch]
    requested = (
        {_summary_key(item) for batch in batches[len(filters):] for item in batch}
        if view in ("involves", "all") else None
    )
    summaries = _dedupe(
        [
            item for item in found
            if requested is None or (item.get("author") or {}).get("login") != login
        ],
        _summary_key,
    )
    gate = asyncio.Semaphore(DETAIL_CONCURRENCY)
    candidates = await asyncio.gather(*(
        _details(item, login, requested is None or _summary_key(item) in requested, gate)
        for item in summaries
    ))
    return sorted(candidates, key=lambda item: item.updated_at, reverse=True)


async def review_queue(scope: Scope) -> list[ReviewCandidate]:
    """Open PRs in scope currently requesting the authenticated user's review."""
    return await open_prs(scope, "requested", 1)


_AUTHORED_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    nodes {
      ... on PullRequest {
        number title url updatedAt isDraft reviewDecision mergeable
        headRefName baseRefName headRefOid
        repository { nameWithOwner }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
        reviewRequests(first: 50) {
          nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
        }
        latestReviews(first: 50) { nodes { author { login } state submittedAt commit { oid } } }
        suggestedReviewers { reviewer { login } }
      }
    }
  }
}
"""


def _rollup_status(node: dict[str, Any]) -> str:
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = ((commits[0].get("commit") or {}).get("statusCheckRollup") if commits else None)
    state = str((rollup or {}).get("state") or "").upper()
    if not state:
        return "none"
    if state in {"FAILURE", "ERROR"}:
        return "failing"
    if state == "SUCCESS":
        return "passing"
    return "pending"


def _reviewers(node: dict[str, Any], head_sha: str) -> list[ReviewerStatus]:
    """Merge pending requests and latest reviews into one row per reviewer."""
    result: dict[str, ReviewerStatus] = {}
    for review in (node.get("latestReviews") or {}).get("nodes") or []:
        login = (review.get("author") or {}).get("login")
        if not login:
            continue
        result[login] = ReviewerStatus(
            name=login, is_team=False, state=str(review.get("state") or "").upper(),
            requested=False,
            stale=(review.get("commit") or {}).get("oid") != head_sha,
        )
    for request in (node.get("reviewRequests") or {}).get("nodes") or []:
        reviewer = request.get("requestedReviewer") or {}
        is_team = reviewer.get("__typename") == "Team"
        name = reviewer.get("slug") if is_team else reviewer.get("login")
        if not name:
            continue
        previous = result.get(name)
        result[name] = ReviewerStatus(
            name=name, is_team=is_team,
            state=previous.state if previous else "PENDING",
            requested=True, stale=previous.stale if previous else False,
        )
    return sorted(result.values(), key=lambda item: (not item.requested, item.name.lower()))


def _authored_status(
    *, is_draft: bool, mergeable: str, review_decision: str, checks: str,
    reviewers: list[ReviewerStatus],
) -> AuthoredStatus:
    if is_draft:
        return AuthoredStatus.DRAFT
    if mergeable == "CONFLICTING":
        return AuthoredStatus.CONFLICTS
    if review_decision == "CHANGES_REQUESTED":
        if any(reviewer.needs_rerequest for reviewer in reviewers):
            return AuthoredStatus.RE_REVIEW
        return AuthoredStatus.CHANGES_REQUESTED
    if checks == "failing":
        return AuthoredStatus.CHECKS_FAILING
    if not reviewers:
        return AuthoredStatus.NEEDS_REVIEWERS
    if review_decision == "APPROVED":
        return AuthoredStatus.APPROVED
    if any(reviewer.needs_rerequest for reviewer in reviewers):
        return AuthoredStatus.RE_REVIEW
    return AuthoredStatus.WAITING


def _authored_pr(node: dict[str, Any]) -> AuthoredPR:
    head_sha = node.get("headRefOid", "")
    reviewers = _reviewers(node, head_sha)
    checks = _rollup_status(node)
    mergeable = str(node.get("mergeable") or "")
    review_decision = str(node.get("reviewDecision") or "")
    is_draft = bool(node.get("isDraft"))
    taken = {reviewer.name for reviewer in reviewers}
    suggested = [
        login for item in node.get("suggestedReviewers") or []
        if (login := (item.get("reviewer") or {}).get("login")) and login not in taken
    ]
    return AuthoredPR(
        repo=node["repository"]["nameWithOwner"], number=node["number"],
        title=node.get("title", ""), url=node.get("url", ""),
        updated_at=node.get("updatedAt", ""), head_sha=head_sha,
        head_branch=node.get("headRefName", ""), base_branch=node.get("baseRefName", ""),
        is_draft=is_draft, review_decision=review_decision, mergeable=mergeable,
        checks=checks, reviewers=reviewers, suggested=suggested,
        status=_authored_status(
            is_draft=is_draft, mergeable=mergeable, review_decision=review_decision,
            checks=checks, reviewers=reviewers,
        ),
    )


MINE_ROLES = ("author", "assignee")


def _authored_queries(scope: Scope, role: str = "author") -> list[str]:
    """GitHub search strings for the user's open PRs, one per owner plus one for listed repos."""
    base = f"is:pr is:open archived:false {role}:@me sort:updated-desc"
    if scope.is_all:
        return [base]
    queries = [f"{base} user:{owner}" for owner in scope.owners]
    if scope.repos:
        queries.append(f"{base} " + " ".join(f"repo:{repo}" for repo in scope.repos))
    return queries


async def _authored_nodes(query: str) -> list[dict[str, Any]]:
    raw = await _run(
        "gh", "api", "graphql", "-f", f"query={_AUTHORED_QUERY}", "-F", f"q={query}",
    )
    return json.loads(raw).get("data", {}).get("search", {}).get("nodes") or []


def _keep_mine(pr: AuthoredPR, view: str, cutoff: str) -> bool:
    if view == "ready":
        return not pr.is_draft
    if view == "needs-action":
        return pr.needs_action
    if view == "stale":
        return pr.updated_at[:10] < cutoff
    return True


async def my_prs(scope: Scope, view: str, stale_days: int) -> list[AuthoredPR]:
    """Open PRs in scope the user authored or is assigned to, for one My PRs filter.

    `all` shows every one; `ready` leaves out drafts; `needs-action` keeps PRs with changes
    requested, failing checks, conflicts, no reviewers, or reviewers to ask again; `stale`
    keeps PRs with no activity for `stale_days`.
    """
    if view not in ("all", "ready", "needs-action", "stale"):
        raise GhError(f"unknown My PRs filter `{view}`")
    queries = [(role, query) for role in MINE_ROLES for query in _authored_queries(scope, role)]
    batches = await asyncio.gather(*(_authored_nodes(query) for _, query in queries))
    roles: dict[str, list[str]] = {}
    nodes: dict[str, dict[str, Any]] = {}
    for (role, _), batch in zip(queries, batches, strict=True):
        for node in batch:
            if not node.get("number"):
                continue
            key = f"{node['repository']['nameWithOwner']}#{node['number']}".lower()
            nodes.setdefault(key, node)
            if role not in roles.setdefault(key, []):
                roles[key].append(role)
    cutoff = stale_cutoff(stale_days) if view == "stale" else ""
    prs = [
        pr for key, node in nodes.items()
        if _keep_mine(pr := replace(_authored_pr(node), roles=tuple(roles[key])), view, cutoff)
    ]
    return sorted(prs, key=lambda pr: pr.updated_at, reverse=True)


async def authored_prs(scope: Scope) -> list[AuthoredPR]:
    """Open PRs in scope the user authored or is assigned to, newest activity first."""
    return await my_prs(scope, "all", 1)


async def request_reviewers(repo: str, number: int, reviewers: list[str]) -> None:
    """Request (or re-request) review; entries containing '/' are treated as teams."""
    args = ["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers"]
    for reviewer in reviewers:
        if "/" in reviewer:
            args += ["-f", f"team_reviewers[]={reviewer.rsplit('/', 1)[-1]}"]
        else:
            args += ["-f", f"reviewers[]={reviewer.removeprefix('@')}"]
    await _run(*args)


NOTIFICATION_KINDS = {"PullRequest": "pr", "Issue": "issue"}


def _notification(thread: dict[str, Any]) -> Notification | None:
    """Build a Notification from a REST thread, or None for kinds ReviewBot does not show."""
    subject = thread.get("subject") or {}
    kind = NOTIFICATION_KINDS.get(subject.get("type", ""))
    repository = thread.get("repository") or {}
    number = (subject.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
    if kind is None or not number.isdigit() or not repository.get("full_name"):
        return None
    path = "pull" if kind == "pr" else "issues"
    return Notification(
        id=str(thread["id"]), repo=repository["full_name"], kind=kind, number=int(number),
        title=subject.get("title") or "", reason=thread.get("reason") or "",
        updated_at=thread.get("updated_at") or "",
        url=f"{repository.get('html_url') or 'https://github.com/' + repository['full_name']}"
            f"/{path}/{number}",
    )


REVIEW_REASONS = {"review_requested", "mention", "team_mention"}


async def notifications(
    scope: Scope, view: str = "all", kinds: tuple[str, ...] = ("pr", "issue"),
) -> list[Notification]:
    """Unread notifications in watched repositories for one Notifications filter, newest first.

    `all` keeps every one of `kinds`; `participating` asks GitHub for threads the user takes
    part in or was mentioned in; `reviews` keeps review requests and mentions.
    """
    if view not in ("all", "participating", "reviews"):
        raise GhError(f"unknown Notifications filter `{view}`")
    endpoint = "notifications?per_page=50"
    if view == "participating":
        endpoint += "&participating=true"
    raw = await _run("gh", "api", "--paginate", endpoint, "--jq", ".[]")
    threads = [json.loads(line) for line in raw.splitlines() if line.strip()]
    found = [
        item for item in map(_notification, threads)
        if item and scope.contains(item.repo) and item.kind in kinds
        and (view != "reviews" or item.reason in REVIEW_REASONS)
    ]
    return sorted(found, key=lambda item: item.updated_at, reverse=True)


async def mark_notification_read(thread_id: str) -> None:
    """Mark one notification thread read on GitHub."""
    if not thread_id.isdigit():
        raise GhError(f"not a notification thread ID: {thread_id}")
    await _run("gh", "api", "-X", "PATCH", f"notifications/threads/{thread_id}", "--silent")


ISSUE_FIELDS = "number,repository,title,url,updatedAt,labels,assignees"


def _issue(item: dict[str, Any]) -> Issue:
    return Issue(
        repo=item["repository"]["nameWithOwner"], number=item["number"], title=item["title"],
        url=item["url"], updated_at=item["updatedAt"],
        labels=tuple(label["name"] for label in item.get("labels") or ()),
        assignees=tuple(person["login"] for person in item.get("assignees") or ()),
    )


async def issues(scope: Scope, view: str, labels: tuple[str, ...]) -> list[Issue]:
    """Open issues in the watched repositories for one issue tab, newest first.

    `assigned` keeps issues assigned to the user. `claimable` keeps issues with no
    assignee and at least one of `labels`, or every unassigned issue when `labels` is
    empty. It searches once per label, because a search with several labels needs all of
    them. `claimable` returns nothing when all of GitHub is watched, since a search of
    every repository finds no useful work.
    """
    if view == "assigned":
        people = [["--assignee", "@me"]]
    elif view == "claimable":
        unassigned = [["--no-assignee", "--label", label] for label in labels] or [["--no-assignee"]]
        people = [] if scope.is_all else unassigned
    else:
        raise GhError(f"unknown issue view `{view}`")
    # shortcut: 200 issues per search; paginate when someone has more.
    outputs = await asyncio.gather(*(
        _run(
            "gh", "search", "issues", *where, *person, "--state", "open", "--archived=false",
            "--limit", "200", "--sort", "updated", "--order", "desc", "--json", ISSUE_FIELDS,
        )
        for where in _search_filters(scope) for person in people
    ))
    found = _dedupe(
        [item for raw in outputs for item in json.loads(raw)],
        lambda item: f"{item['repository']['nameWithOwner']}#{item['number']}",
    )
    return sorted(map(_issue, found), key=lambda item: item.updated_at, reverse=True)


async def claim(repo: str, number: int) -> None:
    """Add the user to the issue's assignees; other assignees stay."""
    await _run("gh", "issue", "edit", str(number), "--repo", repo, "--add-assignee", "@me")


TARGET = re.compile(r"(?:https://github\.com/)?([^/#\s]+/[^/#\s]+)(?:#|/pull/)(\d+)/?")


def parse_target(text: str) -> tuple[str, int] | None:
    """Read `owner/repo#number` or a GitHub PR URL into the repository and PR number.

    Surrounding spaces are ignored. Returns None when the text is neither form.
    """
    match = TARGET.fullmatch(text.strip())
    return (match.group(1), int(match.group(2))) if match else None


def head_ref(number: int) -> str:
    """The ref that holds a PR's head commit on GitHub."""
    return f"pull/{number}/head"


def clone(repo: str, destination: Path) -> None:
    """Clone a repository with `gh`, so its auth and protocol settings apply.

    Raises LaunchError when the clone fails or takes longer than ten minutes.
    """
    run_command("gh", "repo", "clone", repo, str(destination), timeout=600)


def auth_status() -> tuple[bool, str]:
    """Whether `gh` is signed in, with a short detail for `reviewbot doctor`."""
    result = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, check=False)
    return (True, "authenticated") if result.returncode == 0 else (False, "run `gh auth login`")


def web_command(kind: str, repo: str, number: int) -> list[str] | None:
    """The `gh` command that opens a PR (`kind` "pr") or issue ("issue") in the browser.

    Returns None when `gh` is not installed; the caller then opens the URL itself.
    """
    if shutil.which("gh") is None:
        return None
    return ["gh", kind, "view", str(number), "--repo", repo, "--web"]
