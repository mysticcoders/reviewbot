"""Pick the forge (GitHub or GitLab) that hosts a repository, and merge their queues.

Each forge is a module with the same functions: `clone`, `head_ref`, `parse_target`, `one_pr`,
`auth_status`, `web_command`, `review_queue`, `my_prs`, `issues` and `claim`. Each also names itself for prompts:
`NAME` (GitHub), `CHANGE` (pull request) and `CHANGE_ABBR` (PR). This mirrors how
`multiplexer.py` routes to Herdr or Rex.

A repository whose first part contains a dot (`host/group/project`) lives on the forge
that `[[forges]]` names for that host. Any other repository (`owner/repo`) is on GitHub.
"""

from __future__ import annotations

import asyncio
from types import ModuleType
from typing import Any

from . import github, gitlab
from .config import Config
from .models import ForgeError, Issue, ReviewCandidate

FORGES: dict[str, ModuleType] = {"github": github, "gitlab": gitlab}


def backend(config: Config, repo: str) -> ModuleType:
    """Return the forge module for `owner/repo` (GitHub) or `host/path` (a `[[forges]]` host)."""
    host = repo.split("/", 1)[0].lower()
    if "." not in host:
        return github
    kind = config.forges.get(host)
    if kind is None:
        raise ForgeError(f"no `[[forges]]` entry for `{host}`; add one to the config")
    return FORGES[kind]


class Queue(list[Any]):
    """Merged PRs and MRs, or merged issues, with one message for each forge that failed to answer.

    A failing forge (for example an expired `glab` sign-in) must not hide the rows of the
    forges that answered, so its error travels with the rows instead of being raised.
    """

    errors: tuple[str, ...] = ()


def _host_entries(config: Config, host: str) -> tuple[str, ...]:
    return tuple(entry for entry in config.scope.hosted if entry.split("/", 1)[0] == host)


def _hosted_queues(config: Config) -> list[tuple[str, Any]]:
    """One review-request query for each non-GitHub host, labeled with the host."""
    return [
        (host, backend(config, host + "/").review_queue(host, _host_entries(config, host)))
        for host in config.scope.hosts
    ]


async def _merged(queries: list[tuple[str, Any]]) -> Queue:
    """Run the labeled queries together and merge their rows, newest first.

    A query that raises ForgeError or OSError adds `label: message` to `errors`. Raises
    ForgeError with every message when no query answered.
    """
    results = await asyncio.gather(*(query for _, query in queries), return_exceptions=True)
    errors, found = [], []
    for (label, _), result in zip(queries, results, strict=True):
        if isinstance(result, ForgeError | OSError):
            errors.append(f"{label}: {result}")
        elif isinstance(result, BaseException):
            raise result
        else:
            found.extend(result)
    if errors and len(errors) == len(queries):
        raise ForgeError("; ".join(errors))
    merged = Queue(sorted(found, key=lambda item: item.updated_at, reverse=True))
    merged.errors = tuple(errors)
    return merged


def _github(config: Config, query: Any) -> list[tuple[str, Any]]:
    if config.scope.watches_github:
        return [(github.NAME, query)]
    query.close()
    return []


async def review_queue(config: Config) -> Queue:
    """Every watched forge's review requests, merged and sorted newest first.

    GitHub is queried only when the watch list includes GitHub entries (or `*`). Each
    other host is queried once, with its watch entries. See `_merged` for failures.
    """
    return await _merged(
        _github(config, github.review_queue(config.scope)) + _hosted_queues(config)
    )


async def _stale(queue: Any, cutoff: str) -> list[ReviewCandidate]:
    return [item for item in await queue if item.updated_at[:10] < cutoff]


async def open_prs(config: Config, view: str, stale_days: int) -> Queue:
    """Open PRs and MRs for one Open PRs filter, newest first.

    `requested` merges every watched forge's review requests. `stale` keeps the requests
    with no activity for `stale_days`, from every forge. `involves` and `all` query GitHub
    only, and return nothing when no GitHub entry is watched. See `_merged` for failures.
    """
    if view == "requested":
        return await review_queue(config)
    github_part = _github(config, github.open_prs(config.scope, view, stale_days))
    if view != "stale":
        # shortcut: GitLab has no involves/all search here; add it when someone needs it.
        return await _merged(github_part)
    cutoff = github.stale_cutoff(stale_days)
    hosted = [(label, _stale(query, cutoff)) for label, query in _hosted_queues(config)]
    return await _merged(github_part + hosted)


async def my_prs(config: Config, view: str, stale_days: int) -> Queue:
    """Every watched forge's open PRs and MRs that the user authored or is assigned to.

    One My PRs filter applies to every forge. Rows are merged newest first; see `_merged`
    for failures.
    """
    hosted = [
        (host, backend(config, host + "/").my_prs(host, _host_entries(config, host), view, stale_days))
        for host in config.scope.hosts
    ]
    return await _merged(_github(config, github.my_prs(config.scope, view, stale_days)) + hosted)


async def issues(config: Config, view: str) -> Queue:
    """Every watched forge's open issues for one issue tab, `assigned` or `claimable`.

    Claimable issues carry one of the configured `claimable_labels`. Rows are merged
    newest first; see `_merged` for failures.
    """
    labels = config.filters.claimable_labels
    hosted = [
        (host, backend(config, host + "/").issues(host, _host_entries(config, host), view, labels))
        for host in config.scope.hosts
    ]
    return await _merged(_github(config, github.issues(config.scope, view, labels)) + hosted)


async def claim(config: Config, issue: Issue) -> None:
    """Assign `issue` to the user on its forge, keeping any other assignees."""
    await backend(config, issue.repo).claim(issue.repo, issue.number)
