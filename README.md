# gh-pr-mcp

[![PyPI](https://img.shields.io/pypi/v/gh-pr-mcp.svg)](https://pypi.org/project/gh-pr-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/gh-pr-mcp.svg)](https://pypi.org/project/gh-pr-mcp/)
[![CI](https://github.com/gordon-to/gh-pr-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/gordon-to/gh-pr-mcp/actions/workflows/ci.yml)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![MCP](https://img.shields.io/badge/MCP-server-1f6feb.svg)](https://modelcontextprotocol.io)

A minimal MCP (Model Context Protocol) server exposing a focused set of GitHub PR and review helpers that the `gh` CLI doesn't cover well: structured PR review threads, GraphQL thread resolve/unresolve, inline-comment review submission, and per-comment edit/delete via the REST API.

> Published to PyPI as `gh-pr-mcp`. The console script and MCP server are both named `gh-pr-mcp`.

## Philosophy

`git` and `gh` are already great at what they do. Wrapping them tool-by-tool just bloats the agent's tool list and gets in the way. The tools that earn a spot here are the ones that:

1. **Reduce token spend** by composing verbose `gh` JSON output into a tight summary (e.g. `pr_view`, `pr_list`, `run_view`, `run_job_view`, `pr_checks`), or
2. **Use the GitHub API directly** for operations the `gh` CLI can't do in a single call (review-thread resolve/unresolve via GraphQL, replying to a specific review comment, editing/deleting review comments, posting a review with inline comments at specific lines).

Everything else — `git status`, `git diff`, `gh pr create`, `gh issue list`, etc. — is faster, simpler, and more flexible to call via the shell directly.

## Tools

| Tool | What it does | Why it's here |
|------|--------------|--------------|
| `gh_pr_view` | PR details, body, reviews, comments, checks rollup, review decision + pending reviewers | Token-reducing summary |
| `gh_pr_list` | Open/closed PRs with mergeable state | Token-reducing summary |
| `gh_pr_checks` | CI check status | Token-reducing summary |
| `gh_pr_files` | Changed-files diffstat (status, +adds/-dels, renames), no patch blobs | Token-reducing summary for un-checked-out PRs |
| `gh_run_view` | Workflow run status + job list | Token-reducing summary |
| `gh_run_job_view` | Per-job details and (large) step logs | Helps when CI logs are massive |
| `gh_pr_review_threads` | Inline review comments grouped into threads, filterable by bot/human/active/outdated/resolved/unresolved | REST + GraphQL combined, all pages; unchanged comment pages are cached by ETag |
| `gh_pr_resolve_thread` | Mark a review thread resolved | GraphQL mutation only |
| `gh_pr_unresolve_thread` | Mark a review thread unresolved | GraphQL mutation only |
| `gh_pr_resolve_threads` | Reply to and resolve selected threads, dry run by default | Checks head and threads before each write; one call for the batch |
| `gh_pr_reply_comment` | Reply to a specific inline review comment by id | REST; no `gh` equivalent |
| `gh_pr_edit_comment` | Edit an existing review comment | REST; no `gh` equivalent |
| `gh_pr_delete_comment` | Delete a review comment | REST; no `gh` equivalent |
| `gh_pr_add_review` | Submit a review with inline comments at specific lines | REST; `gh pr review` only supports top-level body |

Recommended permission setup: allow everything in this server, and (separately) deny `Bash(gh api …)` so the model is funnelled through these helpers rather than rolling its own API calls.

### Resolving several threads

`gh_pr_resolve_threads` takes the PR number, the full head SHA you reviewed, and the threads you selected. Copy each `resolve_id` from `gh_pr_review_threads`. This example replies to one thread and only resolves another:

```json
{
  "pr": 42,
  "expected_head_sha": "4f0c2a9d8e7b6a5c4d3e2f1a0b9c8d7e6f5a4b3c",
  "threads": [
    {"resolve_id": "PRRT_kwDOAbc123", "reply": "Fixed in 4f0c2a9."},
    {"resolve_id": "PRRT_kwDOAbc456"}
  ],
  "dry_run": true
}
```

- `dry_run` defaults to `true`. It checks the whole batch and writes nothing. After you approve the planned actions, send the same input with `"dry_run": false`. The tool cannot verify approval, so your client's confirmation rules still apply, including for human threads.
- The batch is not atomic. It stops at the first changed head or unconfirmed write, fails the call, and lists the items to retry in `unfinished`. A reply or resolution reported as `unknown` may have reached GitHub.
- On retry, an identical reply that you already posted on the thread is reused. This also applies to an identical reply from an earlier conversation on that thread.
- Already resolved threads are skipped. `"reply_status": "not_posted"` marks a reply that was not posted.
- Replies to bot threads are rejected, as are replies while you have a pending review on the PR.

### GitHub Enterprise

Every tool picks the API host from the checkout's git remotes (gh's own remote order: `upstream`, `github`, `origin`), so enterprise repos work with no configuration as long as `gh auth login --hostname <host>` has been done. `GH_HOST` overrides the detection. The `repo` argument also accepts the three-part `host/owner/name` form when you need to target a different host than the checkout you're standing in.

## Development

```bash
uv sync
uv run pytest          # tests
uv run pyrefly check   # type check
uv run gh-pr-mcp       # run the server over stdio
```

## MCP configuration

### Project-scoped (worktree under active development)

`.mcp.json` in your project root points at the worktree:

```json
{
  "mcpServers": {
    "gh-pr-mcp-dev": {
      "command": "uvx",
      "args": ["--from", "/path/to/gh-pr-mcp-dev", "gh-pr-mcp"]
    }
  }
}
```

### Global config (stable)

From PyPI:

```json
{
  "mcpServers": {
    "gh-pr-mcp": {
      "command": "uvx",
      "args": ["gh-pr-mcp"]
    }
  }
}
```

Or straight from the repo without PyPI:

```json
{
  "mcpServers": {
    "gh-pr-mcp": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/gordon-to/gh-pr-mcp", "gh-pr-mcp"]
    }
  }
}
```

`gh` must be installed and authenticated (`gh auth login`) — the tools shell out to it.

## Architecture

```
src/gh_mcp/
├── server.py        # FastMCP app + tool registration
├── app.py           # mcp + @tool decorator
├── run.py           # subprocess helpers + input validation
└── tools/gh/
    ├── _api.py                # gh api GET/POST/PATCH/DELETE + GraphQL helpers
    ├── pr_view.py             # pr_view, pr_checks, pr_files, pr_review_threads
    ├── pr_list.py             # pr_list
    ├── pr_review.py           # pr_add_review, pr_reply_comment
    ├── pr_resolve_thread.py   # pr_resolve_thread, pr_unresolve_thread
    ├── pr_resolve_threads.py  # pr_resolve_threads
    ├── pr_edit_comment.py
    ├── pr_delete_comment.py
    └── run_view.py            # run_view, run_job_view
```

## License

[AGPL-3.0-only](LICENSE). If you run a modified version as a network service, the AGPL requires you to offer that modified source to its users.
