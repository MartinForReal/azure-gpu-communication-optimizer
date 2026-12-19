# Issue tracker: GitHub

Use [GitHub Issues](https://github.com/MartinForReal/azure-gpu-communication-optimizer/issues)
for issues, planning specs, and Wayfinder maps. Use the `gh` CLI from this
checkout. Before creating issues, run `gh repo view --json nameWithOwner`
and verify the target is `MartinForReal/azure-gpu-communication-optimizer`.
Stop if it differs. Publish only public information and evidence.

## Conventions

Replace placeholders in commands with the corresponding values. Use issue
numbers for CLI arguments, not database IDs.

- Publish: `gh issue create --title "..." --body-file <file>`.
- Fetch: `gh issue view <number> --json number,title,body,labels,comments`.
- List: `gh issue list --state open --json number,title,labels,assignees`.
- Comment: `gh issue comment <number> --body-file <file>`.
- Update: `gh issue edit <number> --body-file <file>`. Re-read before editing
  to preserve concurrent changes.
- Apply or remove [triage labels](triage-labels.md) with
  `gh issue edit <number> --add-label <label>` or `--remove-label <label>`.
- Close: post the explanation first, then `gh issue close <number>`.

## Pull requests as a triage surface

**PRs as a request surface: no.** External pull requests do not enter the
issue triage queue.

## Wayfinding operations

### Map

Create a single issue with `gh issue create --label wayfinder:map --title "..." --body-file <file>`.
Use the headings `Destination`, `Notes`, `Decisions so far`, `Not yet specified`,
and `Out of scope`. Keep the map an index. Link to tickets by title and keep
the details on the tickets themselves.

### Decision tickets and blocking

Create each ticket as a sub-issue of the map. Give it a `## Question` section
and exactly one label: `wayfinder:research`, `wayfinder:prototype`,
`wayfinder:grilling`, or `wayfinder:task`. Do not add triage labels.
Create the tickets first, then wire native blocking relationships. Each research
ticket blocks a grilling ticket where its findings will be discussed.

```text
gh issue create --parent <map> --label wayfinder:<type> --title "..." --body-file <file>
gh issue edit <map> --add-sub-issue <existing-child>
gh issue edit <child> --add-blocked-by <blocker>
```

For older CLI versions, use the REST API. For each child or blocker, look up
its numeric database `id` (not the issue number or `node_id`) for the POST body.
Keep the issue number in the URL. The CLI fills `{owner}` and `{repo}`.

```text
gh api 'repos/{owner}/{repo}/issues/<number>' --jq .id
gh api --method POST 'repos/{owner}/{repo}/issues/<map>/sub_issues' -F sub_issue_id=<child-db-id>
gh api --method POST 'repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by' -F issue_id=<blocker-db-id>
```

Only if the tracker lacks sub-issues, keep a task list on the map and put
`Part of #<map>` on each child. Only if it lacks native dependencies, add
`Blocked by: #<blocker>` to the child. An access or API error is not evidence
that a relationship is unsupported.

### Frontier and claim

Take the first open, unassigned child in map order with no open blockers.
The following query prints eligible titles and URLs. If the dependency summary
is missing, check blockers separately rather than assuming the ticket is free.

```sh
gh api --paginate 'repos/{owner}/{repo}/issues/<map>/sub_issues' --jq '
  .[] | select(.state == "open" and (.assignees | length) == 0
    and .issue_dependencies_summary.blocked_by == 0) | [.title, .html_url] | @tsv'
```

For fallback relationships, check the task list and confirm every listed
blocker is closed. Claim the ticket before working on it with
`gh issue edit <number> --add-assignee @me` when signed in as the developer
driving the session. Verify the assignment.

### Resolution

1. Post the answer as a resolution comment with links to supporting evidence.
2. Close the ticket.
3. Add a linked ticket title and one-line summary under `Decisions so far`.
4. Create newly identified decision tickets, wire dependencies, and remove
   the corresponding questions from `Not yet specified`.

### Research

Use temporary `research/<name>` branches for public-source research only.
Push the branch and link the artifact from its ticket. Do not open a pull
request or merge the branch into the default branch.
