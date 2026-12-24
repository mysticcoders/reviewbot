# Upgrade ReviewBot

Wait until your background runs finish (`reviewbot runs`), and then run:

```sh
reviewbot upgrade
```

It upgrades ReviewBot the way you installed it, prints the old and new versions, and runs `reviewbot doctor` with the new version. Then restart any open TUI, dashboard server or MCP server, because they still run the old version.

| Installed with | What `reviewbot upgrade` does |
| --- | --- |
| `uv tool install git+https://github.com/mysticcoders/reviewbot` | Moves to the latest commit on `main`. |
| a release tag, `...reviewbot@v0.2.0` | Reinstalls at the newest release tag. It keeps extras such as `tailnet`, `--with` packages and the Python version. If the install has other uv settings, it stops and tells you. |
| `uv tool install --editable .` from a clone | Pulls `main` in the clone, and reinstalls. It stops if the clone is on another branch, has uncommitted changes, or has diverged. |

It does not change your installed prompts. See [Prompts installed by an older version](write-prompts.md#prompts-installed-by-an-older-version).

## Upgrade by hand

Versions before `reviewbot upgrade` existed, and installs made without `uv tool install`, need this.

| Installed with | Upgrade with |
| --- | --- |
| `uv tool install git+https://github.com/mysticcoders/reviewbot` | `uv tool upgrade reviewbot`. This moves to the latest release on `main`. |
| a release tag, `...reviewbot@v0.2.0` | `uv tool install --force git+https://github.com/mysticcoders/reviewbot@v0.2.1`, with the new tag. `uv tool upgrade` keeps a tagged install where it is and reports "Nothing to upgrade". |
| `uv tool install --editable .` from a clone | `git pull` in the clone. Changes apply immediately. Reinstall only if the dependencies changed. |

Releases are tagged `vX.Y.Z` on GitHub. After an upgrade by hand, check the version and the config:

```sh
reviewbot --version
reviewbot doctor
```

## When a release needs a new setting

A release can make a new config setting necessary. Each such release has a section below that says what to do: some add the setting to your config themselves, and for others the old config does not load until you add it, the error names the missing setting, and `reviewbot doctor`, at a terminal, offers to add it for you.

### Upgrade to the next release

The next release adds the **Assigned issues** and **Claimable issues** tabs to the TUI. It takes the TUI keys `4`, `5` and `s` for them. An agent, group or combat with one of these keys must move to another key; the config does not load until it does. `claimable_labels` in `[filters]` is optional, so no other change is needed.

The next release also lists GitLab MRs in **My PRs**: the MRs you authored or are assigned to on each watched GitLab host. `watch = ["*"]` covers GitHub only. If you watch a GitLab server, check that its entries and its `[[forges]]` entry are in the config; see [Watch GitLab](choose-what-to-watch.md#watch-gitlab).

### Upgrade to 0.5

0.5 adds filters for each view and requires a `[filters]` table. You don't need to do anything: the first time 0.5 loads a config without the table, it adds it to the end of `config.toml`, set to show the views as they were before. It keeps the previous file as `config.toml.before-0.5`, and prints one line saying so. A config that fails to load for another reason is left alone until that is fixed.

If ReviewBot cannot write the file, it stops with an error instead. Then add this table at the end of `~/.config/reviewbot/config.toml` by hand:

```toml
[filters]
open = "requested"
mine = "all"
notifications = "all"
notification_kinds = ["pr", "issue"]
stale_days = 14
```

Other changes in 0.5:

- The **Review requests** tab is now **Open PRs**. With `open = "requested"` it shows the same PRs as before.
- **My PRs** also lists PRs assigned to you, with a **Role** column.
- `f` is now a TUI key. An agent, group or combat with `key = "f"` must move to another key. The same goes for `3`, which 0.4 took for the Notifications tab.
- The MCP tool `list_review_queue` is now `list_open_prs`. The old name still works.

### Keep reviews for retrospectives

Configs written before `init` turned saving on have no `[output]` table, and prompts installed before the **Recurring patterns** section existed don't ask for it. Neither changes on upgrade. To adopt both:

1. Add `[output]` to `~/.config/reviewbot/config.toml`. See [Save finished reviews](save-reviews.md).
2. Get the new `review.md` template, as described in [Prompts installed by an older version](write-prompts.md#prompts-installed-by-an-older-version).

### Upgrade to 0.2

0.2 adds Rex support and makes `multiplexer` a required setting. A config from 0.1 does not load until you add it.

1. Run `reviewbot doctor` at a terminal.
2. Answer which multiplexer you use. `doctor` adds the line, and keeps the old file as `config.toml.bak`.
3. If you chose Rex, `doctor` also offers to give each agent a `command`.

To make the change by hand, add one line near the top of `~/.config/reviewbot/config.toml`, above the first `[[agents]]`:

```toml
multiplexer = "herdr"     # keep using Herdr; nothing else changes
```

To move to Rex, write `multiplexer = "rex"` and give each agent a `command`. See [Choose a multiplexer](choose-a-multiplexer.md).
