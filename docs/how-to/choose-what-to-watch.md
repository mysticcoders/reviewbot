# Choose which repositories to watch

The `watch` list in `config.toml` controls which repositories both queues come from. It is required, so there is no implicit scope.

## Set the list

Each entry is an owner (an organization or a user) or an `OWNER/REPO`:

```toml
watch = ["*"]                       # every GitHub repository you can access
watch = ["acme"]                    # everything owned by the acme org
watch = ["acme/api", "acme/web"]    # only these two repositories
watch = ["acme", "someone/tool"]    # an entire org plus one outside repo
```

You can also paste entries as GitHub URLs.

`*` covers GitHub only. To watch a GitLab server as well, add its entries next to `*`, as [Watch GitLab](#watch-gitlab) shows.

## Watch GitLab

ReviewBot can also watch merge requests and issues on GitLab servers, through the `glab` CLI. This table shows what each view shows from GitLab:

| View | GitLab |
| --- | --- |
| **Open PRs**, `requested` and `stale` | MRs that list you as a reviewer. |
| **Open PRs**, `involves` and `all` | Nothing. These filters show GitHub PRs only. |
| **My PRs**, every filter | MRs that you authored or are assigned to. |
| **My PRs**, keys `a` and `e` | Not available. You request reviewers on GitLab itself. |
| **Notifications** | Nothing. This tab shows GitHub notifications only. |
| **Assigned issues** and **Claimable issues** | GitLab issues. |
| `reviewbot launch` | Any open MR by someone else. |

In **My PRs**, ReviewBot does not read GitLab approvals or requested changes yet. An MR that has reviewers, no conflicts and no failed pipeline shows as `waiting`. For each status, see [Queue statuses](../reference/statuses.md#gitlab-merge-requests).

1. Install `glab`, and sign in to each server:

   ```sh
   glab auth login --hostname gitlab.example.org
   ```

2. Add watch entries that start with the host. An entry can be the whole host, a group, a subgroup, or one project:

   ```toml
   watch = ["acme", "gitlab.example.org/team", "gitlab.example.org/other/sub/project"]
   ```

3. Add one `[[forges]]` entry for each host:

   ```toml
   [[forges]]
   host = "gitlab.example.org"
   kind = "gitlab"
   ```

4. Run `reviewbot doctor`. It checks that `glab` is installed and signed in to each host.

`reviewbot init -w gitlab.example.org/team` writes steps 2 and 3 for you. It assumes that each host is a GitLab server.

Entries without a host are GitHub entries. A watch list with only GitLab entries does not query GitHub.

If one forge does not answer, for example because a `glab` sign-in expired, the rows from the other forges still show. The TUI status line, the dashboard and `reviewbot status` name the host that failed.

Prompt copies that `reviewbot init` installed before GitLab support say "GitHub pull request". To get the wording that names the forge, see [Prompts installed by an older version](write-prompts.md#prompts-installed-by-an-older-version).

A GitLab MR appears as `host/group/project!12`. For how its status is decided, see [Queue statuses](../reference/statuses.md#gitlab-merge-requests).

## Override the list for one run

Each command that reads the queues accepts options that replace the configured list for that run:

```sh
reviewbot tui --watch acme/api            # one repository
reviewbot tui -w acme -w other-org        # two orgs
reviewbot status --all                    # all of GitHub; ignore the config
```

`--all` watches all of GitHub and drops the GitLab entries for that run.

## What to expect

- Searches include only open PRs in repositories that are not archived.
- ReviewBot searches each owner separately and merges the results. So each watched owner costs one GitHub search.
- When everything you watch has one owner, the tables show bare repository names. Otherwise they show `owner/repo`.
