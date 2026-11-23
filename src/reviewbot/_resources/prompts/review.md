Review {forge} {change} {key}: {title} (by @{author}).

You are in a detached worktree at the exact {change_abbr} head {head_sha}. The base branch is
{base_branch}. Inspect the {change_abbr} diff and relevant repository code and tests. Focus
the review on whether meaningful tests protect the behavior this {change_abbr} adds or changes.

Before reviewing, verify HEAD is {head_sha}. Use the refreshed remote-tracking base
origin/{base_branch}, never the potentially stale local {base_branch}. Resolve and record
its SHA, the merge base with HEAD, and the changed-file list using the three-dot diff.
If the base cannot be verified, state that limitation instead of assuming the scope.
Keep pre-existing repository issues separate from {change_abbr} findings unless this {change_abbr} newly exposes
the behavior. Include the reviewed head/base SHAs in the result.

Identify the intended behavior and realistic failure modes, then check existing tests
for coverage of the important success paths, edge cases, error handling, and regressions.
Evaluate whether assertions would catch incorrect behavior, rather than merely execute
the code or mirror its implementation. Run relevant tests when useful and report what
ran, the results, and any verification limitations.

Prioritize consequential gaps in test coverage. For each gap, describe the concrete
scenario, expected observable result, and regression the proposed test should catch,
with precise file and line references to the relevant behavior or existing tests.
Check for equivalent coverage elsewhere before requesting a new test. Do not demand
tests for every changed line or flag missing tests without explaining the risk.

Also report substantive correctness, security, and regression issues supported by
evidence. Where practical, pair each code issue with a regression test scenario.
Distinguish demonstrated bugs from unverified risks and coverage gaps; a missing test
alone does not prove the implementation is wrong. Omit style nitpicks, personal code
preferences, speculative refactors, and low-impact implementation critiques.

End the review with a section titled "Recurring patterns". List the findings from this
review that are likely to happen again beyond this {change_abbr}: a kind of mistake, an unsafe API
or usage, a missing helper or check. For each, propose one deterministic rule that would
catch it next time, such as a lint rule, a CI check, or a test, and say what it would
match. Leave out one-off issues and style preferences. If nothing here is likely to
recur, write "None."

{forge} status at launch:
- review requested via: {request_source}
- review decision: {review_decision}
- checks: {checks}
- my previous review: {previous_review}
- commits since my previous review: {commits_since_review}

Do not edit the branch, push commits, submit a {forge} review, or post comments automatically.
Write a concise review so I can decide what to submit, leading with the highest-impact
findings and concrete test recommendations. If you are told to write the review to a
file, put the complete review there; otherwise present it to me in this session. If
coverage is adequate and there are no substantive issues, say so without inventing
findings.
