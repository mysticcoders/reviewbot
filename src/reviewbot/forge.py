"""Pick the forge (GitHub or GitLab) that hosts a repository, and merge their queues.

Each forge is a module with the same functions: `clone`, `head_ref`, `parse_target`, `one_pr`,
`auth_status`, `web_command` and `review_queue`. Each also names itself for prompts:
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
from .models import ForgeError, ReviewCandidate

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


def _hosted_queues(config: Config) -> list[Any]:
    """One review-request query for each non-GitHub host, with that host's watch entries."""
    scope = config.scope
    return [
        backend(config, host + "/").review_queue(
            host, tuple(entry for entry in scope.hosted if entry.split("/", 1)[0] == host),
        )
        for host in scope.hosts
    ]


async def _merged(queries: list[Any]) -> list[ReviewCandidate]:
    batches = await asyncio.gather(*queries)
    found = [item for batch in batches for item in batch]
    return sorted(found, key=lambda item: item.updated_at, reverse=True)


async def review_queue(config: Config) -> list[ReviewCandidate]:
    """Every watched forge's review requests, merged and sorted newest first.

    GitHub is queried only when the watch list includes GitHub entries (or `*`). Each
    other host is queried once, with its watch entries.
    """
    github_part = [github.review_queue(config.scope)] if config.scope.watches_github else []
    return await _merged(github_part + _hosted_queues(config))


async def _stale(queue: Any, cutoff: str) -> list[ReviewCandidate]:
    return [item for item in await queue if item.updated_at[:10] < cutoff]


async def open_prs(config: Config, view: str, stale_days: int) -> list[ReviewCandidate]:
    """Open PRs and MRs for one Open PRs filter, newest first.

    `requested` merges every watched forge's review requests. `stale` keeps the requests
    with no activity for `stale_days`, from every forge. `involves` and `all` query GitHub
    only, and return nothing when no GitHub entry is watched.
    """
    if view == "requested":
        return await review_queue(config)
    scope = config.scope
    github_part = [github.open_prs(scope, view, stale_days)] if scope.watches_github else []
    if view != "stale":
        # shortcut: GitLab has no involves/all search here; add it when someone needs it.
        return await _merged(github_part)
    cutoff = github.stale_cutoff(stale_days)
    return await _merged(github_part + [_stale(q, cutoff) for q in _hosted_queues(config)])
