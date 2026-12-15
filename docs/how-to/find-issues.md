# Find issues to work on

The TUI has two issue tabs. **Assigned issues** lists the open issues assigned to you. **Claimable issues** lists the open issues that nobody is assigned to. Both cover the repositories you watch, on GitHub and on GitLab.

## See your assigned issues

1. Start the TUI with `reviewbot tui`.
2. Press `4`.
3. Press `o` to open the selected issue in the browser.

## Claim an issue

1. Press `5` to show **Claimable issues**.
2. Select an issue with the arrow keys.
3. Press `s`.

ReviewBot assigns the issue to you on its forge. Other assignees stay. ReviewBot posts no comment and does not ask first. The issue leaves **Claimable issues** at once, and shows in **Assigned issues** the next time you press `4`.

To undo a claim, unassign yourself on GitHub or GitLab. ReviewBot cannot unassign you.

## Show only labeled issues

By default, **Claimable issues** lists every unassigned issue. To list only issues that ask for help, name their labels in `[filters]`:

```toml
[filters]
claimable_labels = ["help wanted", "good first issue"]
```

An issue then needs at least one of these labels. To list every unassigned issue again, remove the key or set it to `[]`. See [Filters](../reference/configuration.md#filters).

## Limits

- With `watch = ["*"]`, **Claimable issues** shows no GitHub issues. A search of all of GitHub would find no useful work. Watch owners or repositories instead.
- Each GitHub search returns at most 200 issues. Each GitLab request returns at most 100.
- The dashboard and the MCP tools do not show issues.
