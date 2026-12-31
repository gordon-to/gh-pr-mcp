"""tests for GitHub tools.

gh tools wrap `gh` and the GitHub API so tests mock subprocess.run to avoid
hitting the real GitHub API. We verify that tools construct the right
commands/payloads and parse responses correctly.
"""

import asyncio
import json
import os
from unittest.mock import MagicMock, patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gh_mcp.app import mcp
from gh_mcp.run import CommandError, resolve_cwd
from gh_mcp.tools.gh import (
    pr_add_review,
    pr_checks,
    pr_delete_comment,
    pr_edit_comment,
    pr_files,
    pr_list,
    pr_reply_comment,
    pr_resolve_thread,
    pr_resolve_threads,
    pr_review_threads,
    pr_unresolve_thread,
    pr_view,
    run_job_view,
    run_view,
)
from gh_mcp.tools.gh._api import _page_cache, _remote_host, _repo_args, _url_host


def _mock_run(returncode: int = 0, stdout: str = "", stderr: str = ""):
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


@pytest.fixture(autouse=True)
def _empty_page_cache():
    _page_cache.clear()


@pytest.fixture(autouse=True)
def _unset_gh_host(monkeypatch):
    """a real GH_HOST in the dev environment would override host detection."""
    monkeypatch.delenv("GH_HOST", raising=False)


# ---------------------------------------------------------------------------
# resolve_cwd — repo auto-detection working directory
# ---------------------------------------------------------------------------


def test_resolve_cwd_explicit_path_wins(tmp_path):
    assert resolve_cwd(str(tmp_path)) == str(tmp_path)


def test_resolve_cwd_expands_tilde():
    assert resolve_cwd("~/somewhere") == os.path.expanduser("~/somewhere")


def test_resolve_cwd_falls_back_to_claude_project_dir(tmp_path):
    # "." would resolve to the server's own fixed cwd; instead we use the
    # client's launch dir that Claude Code exports.
    with patch.dict("os.environ", {"CLAUDE_PROJECT_DIR": str(tmp_path)}, clear=True):
        assert resolve_cwd(".") == str(tmp_path)
        assert resolve_cwd("") == str(tmp_path)
        assert resolve_cwd(None) == str(tmp_path)


def test_resolve_cwd_prefers_claude_project_dir_over_pwd(tmp_path):
    proj = tmp_path / "proj"
    pwd = tmp_path / "pwd"
    proj.mkdir()
    pwd.mkdir()
    env = {"CLAUDE_PROJECT_DIR": str(proj), "PWD": str(pwd)}
    with patch.dict("os.environ", env, clear=True):
        assert resolve_cwd(".") == str(proj)


def test_resolve_cwd_falls_back_to_pwd_when_no_project_dir(tmp_path):
    with patch.dict("os.environ", {"PWD": str(tmp_path)}, clear=True):
        assert resolve_cwd(".") == str(tmp_path)


def test_resolve_cwd_ignores_nonexistent_env_dirs():
    env = {"CLAUDE_PROJECT_DIR": "/no/such/dir/xyz", "PWD": "/also/missing"}
    with patch.dict("os.environ", env, clear=True):
        assert resolve_cwd(".") == "."


# ---------------------------------------------------------------------------
# pr_list
# ---------------------------------------------------------------------------


def test_pr_list_formats_output():
    prs = [
        {
            "number": 1,
            "title": "feat: add thing",
            "author": {"login": "alice"},
            "state": "OPEN",
            "headRefName": "feat/thing",
            "updatedAt": "2024-01-15T10:00:00Z",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
        }
    ]
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(prs))):
        result = pr_list()
    assert "#1" in result
    assert "feat: add thing" in result
    assert "alice" in result
    assert "mergeable: MERGEABLE" in result
    assert "state: CLEAN" in result


def test_pr_list_empty():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")):
        result = pr_list()
    assert "no pull requests" in result


def test_pr_list_draft_shown():
    prs = [
        {
            "number": 2,
            "title": "WIP",
            "author": {"login": "bob"},
            "state": "OPEN",
            "headRefName": "wip",
            "updatedAt": "2024-01-01T00:00:00Z",
            "isDraft": True,
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
        }
    ]
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(prs))):
        result = pr_list()
    assert "DRAFT" in result
    assert "CONFLICTING" in result
    assert "DIRTY" in result


def test_pr_list_missing_mergeable_fields_falls_back_to_unknown():
    prs = [
        {
            "number": 3,
            "title": "x",
            "author": {"login": "carol"},
            "state": "OPEN",
            "headRefName": "x",
            "updatedAt": "2024-01-01T00:00:00Z",
            "isDraft": False,
        }
    ]
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(prs))):
        result = pr_list()
    assert "mergeable: UNKNOWN" in result
    assert "state: UNKNOWN" in result


def test_pr_list_requests_mergeable_json_fields():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")) as mock:
        pr_list()
    cmd = mock.call_args[0][0]
    json_idx = cmd.index("--json")
    fields = cmd[json_idx + 1]
    assert "mergeable" in fields
    assert "mergeStateStatus" in fields


def test_pr_list_passes_state_flag():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")) as mock:
        pr_list(state="closed")
    cmd = mock.call_args[0][0]
    assert "--state" in cmd
    assert "closed" in cmd


def test_pr_list_invalid_base_raises():
    with pytest.raises(CommandError):
        pr_list(base="bad;base")


# ---------------------------------------------------------------------------
# pr_view
# ---------------------------------------------------------------------------


def test_pr_view_formats_output():
    pr_data = {
        "number": 5,
        "title": "fix bug",
        "author": {"login": "carol"},
        "state": "OPEN",
        "body": "fixes the thing",
        "baseRefName": "main",
        "headRefName": "fix/bug",
        "reviews": [],
        "comments": [],
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(pr_data))):
        result = pr_view("5")
    assert "PR #5" in result
    assert "fix bug" in result
    assert "fixes the thing" in result


def test_pr_view_shows_reviews():
    pr_data = {
        "number": 6,
        "title": "reviewed",
        "author": {"login": "dan"},
        "state": "OPEN",
        "body": "",
        "baseRefName": "main",
        "headRefName": "fix/x",
        "reviews": [{"author": {"login": "eve"}, "state": "APPROVED"}],
        "comments": [],
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(pr_data))):
        result = pr_view("6")
    assert "eve" in result
    assert "APPROVED" in result


def test_pr_view_shows_review_decision_and_pending_reviewers():
    pr_data = {
        "number": 7,
        "title": "needs review",
        "author": {"login": "dan"},
        "state": "OPEN",
        "body": "",
        "baseRefName": "main",
        "headRefName": "fix/y",
        "reviews": [],
        "comments": [],
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
        "reviewDecision": "CHANGES_REQUESTED",
        "reviewRequests": [{"login": "frank"}, {"slug": "backend"}],
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(pr_data))):
        result = pr_view("7")
    assert "review decision: CHANGES_REQUESTED" in result
    assert "awaiting review: frank, team/backend" in result


def test_pr_view_omits_review_lines_when_absent():
    pr_data = {
        "number": 8,
        "title": "no decision",
        "author": {"login": "dan"},
        "state": "OPEN",
        "body": "",
        "baseRefName": "main",
        "headRefName": "fix/z",
        "reviews": [],
        "comments": [],
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
        "reviewDecision": "",
        "reviewRequests": [],
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(pr_data))):
        result = pr_view("8")
    assert "review decision" not in result
    assert "awaiting review" not in result


def test_pr_view_requests_review_decision_fields():
    with patch("subprocess.run", return_value=_mock_run(stdout="{}")) as mock:
        pr_view("9")
    json_arg = mock.call_args[0][0][mock.call_args[0][0].index("--json") + 1]
    assert "reviewDecision" in json_arg
    assert "reviewRequests" in json_arg


# ---------------------------------------------------------------------------
# pr_files
# ---------------------------------------------------------------------------


def test_pr_files_formats_diffstat():
    files = [
        {"filename": "src/a.py", "status": "modified", "additions": 10, "deletions": 2},
        {"filename": "tests/b.py", "status": "added", "additions": 50, "deletions": 0},
        {"filename": "old.py", "status": "removed", "additions": 0, "deletions": 40},
    ]
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(files))):
        result = pr_files("5")
    assert "3 files  +60 -42" in result
    assert "M  src/a.py  +10 -2" in result
    assert "A  tests/b.py  +50 -0" in result
    assert "D  old.py  +0 -40" in result


def test_pr_files_shows_rename_origin():
    files = [
        {
            "filename": "src/new.py",
            "status": "renamed",
            "additions": 1,
            "deletions": 1,
            "previous_filename": "src/old.py",
        }
    ]
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(files))):
        result = pr_files("5")
    assert "R  src/new.py (from src/old.py)  +1 -1" in result


def test_pr_files_empty():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")):
        result = pr_files("5")
    assert result == "no files changed"


def test_pr_files_hits_paginated_files_endpoint():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")) as mock:
        pr_files("5")
    cmd = mock.call_args[0][0]
    assert "--paginate" in cmd
    assert any("pulls/5/files" in part for part in cmd)


# ---------------------------------------------------------------------------
# pr_checks
# ---------------------------------------------------------------------------


def test_pr_checks():
    with patch("subprocess.run", return_value=_mock_run(stdout="✓ ci/test passing")):
        result = pr_checks("10")
    assert "passing" in result


# ---------------------------------------------------------------------------
# run_view
# ---------------------------------------------------------------------------


def test_run_view_formats_output():
    run_data = {
        "databaseId": 456,
        "name": "CI",
        "status": "completed",
        "conclusion": "failure",
        "headBranch": "feat/x",
        "event": "pull_request",
        "jobs": [{"name": "test", "conclusion": "failure"}],
        "startedAt": "2024-03-01T10:00:00Z",
        "updatedAt": "2024-03-01T10:05:00Z",
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(run_data))):
        result = run_view("456")
    assert "failure" in result
    assert "test" in result


# ---------------------------------------------------------------------------
# run_job_view
# ---------------------------------------------------------------------------


def test_run_job_view_formats_steps():
    run_data = {
        "jobs": [
            {
                "name": "test",
                "conclusion": "failure",
                "status": "completed",
                "steps": [
                    {
                        "name": "checkout",
                        "conclusion": "success",
                        "status": "completed",
                    },
                    {
                        "name": "run tests",
                        "conclusion": "failure",
                        "status": "completed",
                    },
                ],
            }
        ]
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(run_data))):
        result = run_job_view("123")
    assert "test" in result
    assert "checkout" in result
    assert "run tests" in result
    assert "failure" in result


_JOBS_JSON = json.dumps(
    {
        "jobs": [
            {
                "databaseId": 42,
                "name": "OSS Licence Scan",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {"name": "Checkout", "conclusion": "success", "status": "completed"}
                ],
            },
            {
                "databaseId": 43,
                "name": "build (3.12)",
                "status": "completed",
                "conclusion": "failure",
                "steps": [],
            },
        ]
    }
)


def test_run_job_view_resolves_job_name_to_id():
    # gh's --job flag wants a numeric id; a name must resolve via the job list
    responses = [
        _mock_run(stdout=_JOBS_JSON),
        _mock_run(stdout="OSS Licence Scan\tCheckout\t2024-03-01T10:00:00Z hello"),
    ]
    with patch("subprocess.run", side_effect=responses) as mock:
        result = run_job_view("123", job_name="licence", log=True)
    cmd = mock.call_args[0][0]
    i = cmd.index("--job")
    assert cmd[i + 1] == "42"
    assert "--log" in cmd
    assert "hello" in result


def test_run_job_view_numeric_id_skips_resolution():
    with patch("subprocess.run", return_value=_mock_run(stdout="x\ty\tz")) as mock:
        run_job_view("123", job_name="42", log=True)
    assert mock.call_count == 1
    cmd = mock.call_args[0][0]
    i = cmd.index("--job")
    assert cmd[i + 1] == "42"
    assert "--log" in cmd


def test_run_job_view_name_match_composes_summary():
    # a matched name returns the composed step summary, not raw json
    with patch("subprocess.run", return_value=_mock_run(stdout=_JOBS_JSON)) as mock:
        result = run_job_view("123", job_name="licence")
    assert mock.call_count == 1
    assert "OSS Licence Scan" in result
    assert "Checkout" in result
    assert "build (3.12)" not in result
    assert not result.lstrip().startswith("{")


def test_run_job_view_exact_match_beats_substring():
    jobs = {
        "jobs": [
            {"databaseId": 1, "name": "build", "conclusion": "success", "steps": []},
            {
                "databaseId": 2,
                "name": "build-docs",
                "conclusion": "success",
                "steps": [],
            },
        ]
    }
    with patch("subprocess.run", return_value=_mock_run(stdout=json.dumps(jobs))):
        result = run_job_view("123", job_name="build")
    assert "id 1" in result
    assert "build-docs" not in result


def test_run_job_view_unknown_name_lists_jobs():
    with patch("subprocess.run", return_value=_mock_run(stdout=_JOBS_JSON)):
        with pytest.raises(CommandError, match="OSS Licence Scan"):
            run_job_view("123", job_name="nope")


def test_run_job_view_ambiguous_name_lists_matches():
    with patch("subprocess.run", return_value=_mock_run(stdout=_JOBS_JSON)):
        with pytest.raises(CommandError, match="matches multiple"):
            run_job_view("123", job_name="i")


def test_run_job_view_log_strips_timestamps_and_groups_steps():
    raw = "\n".join(
        [
            "CI\tSet up job\t﻿2024-03-01T10:00:00.1234567Z first",
            "CI\tSet up job\t2024-03-01T10:00:01.1234567Z second",
            "CI\tRun tests\t2024-03-01T10:00:02.1234567Z third",
        ]
    )
    with patch("subprocess.run", return_value=_mock_run(stdout=raw)):
        result = run_job_view("123", job_name="42", log=True)
    assert result.splitlines() == [
        "== CI / Set up job ==",
        "first",
        "second",
        "== CI / Run tests ==",
        "third",
    ]


def test_run_job_view_log_strips_ansi():
    raw = "CI\tRun tests\t2024-03-01T10:00:00Z \x1b[31merror\x1b[0m here"
    with patch("subprocess.run", return_value=_mock_run(stdout=raw)):
        result = run_job_view("123", job_name="42", log=True)
    assert "error here" in result
    assert "\x1b" not in result


def test_run_job_view_log_tails_long_output():
    raw = "\n".join(f"CI\tRun tests\t2024-03-01T10:00:00Z line {i}" for i in range(500))
    with patch("subprocess.run", return_value=_mock_run(stdout=raw)):
        result = run_job_view("123", job_name="42", log=True)
    lines = result.splitlines()
    assert "omitted" in lines[0]
    assert lines[1] == "== CI / Run tests =="
    assert lines[-1] == "line 499"
    assert "line 0" not in result
    assert len(lines) < 500


def test_run_job_view_empty_jobs():
    with patch("subprocess.run", return_value=_mock_run(stdout='{"jobs": []}')):
        result = run_job_view("123")
    assert "no jobs" in result


# ---------------------------------------------------------------------------
# pr_review_threads
# ---------------------------------------------------------------------------


def _make_comment(
    cid: int,
    login: str,
    body: str,
    path: str = "src/foo.py",
    line: int = 42,
    position: int | None = 5,
    user_type: str = "User",
    in_reply_to_id: int | None = None,
) -> dict:
    return {
        "id": cid,
        "user": {"login": login, "type": user_type},
        "body": body,
        "path": path,
        "line": line,
        "original_line": line,
        "position": position,
        "in_reply_to_id": in_reply_to_id,
    }


def _page(items: list | None, etag: str = '"v1"') -> MagicMock:
    """Stands in for `gh api --include`, where items=None is a 304."""
    if items is None:
        return _mock_run(
            returncode=1,
            stdout=f"HTTP/2.0 304 Not Modified\nEtag: {etag}\n\n",
            stderr="gh: HTTP 304",
        )
    return _mock_run(stdout=f"HTTP/2.0 200 OK\nEtag: {etag}\n\n{json.dumps(items)}")


def _git_remote(host: str = "") -> MagicMock:
    """stand-in for the `git remote -v` host probe each gh api call makes."""
    if not host:
        return _mock_run(stdout="")
    return _mock_run(stdout=f"origin\thttps://{host}/o/r.git (fetch)\n")


def _threads_side_effect(
    comments: list[dict], meta: dict | None = None, host: str = ""
) -> list:
    """side_effect for pr_review_threads: host probe + REST comments, then host
    probe + GraphQL threads.

    meta maps root comment databaseId -> {"resolve_id": str, "resolved": bool}.
    tests using this helper must pass repo="owner/name" to skip the repo-view call.
    """
    nodes = []
    for cid, info in (meta or {}).items():
        nodes.append(
            {
                "id": info.get("resolve_id", f"THREAD_{cid}"),
                "isResolved": info.get("resolved", False),
                "comments": {"nodes": [{"databaseId": cid}]},
            }
        )
    graphql = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        }
    }
    return [
        _git_remote(host),
        _page(comments),
        _git_remote(host),
        _mock_run(stdout=json.dumps(graphql)),
    ]


def test_pr_review_threads_groups_replies_under_root():
    comments = [
        _make_comment(10, "alice", "why not use X?"),
        _make_comment(11, "bob", "good point", in_reply_to_id=10),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    thread = data["threads"][0]
    assert thread["thread_id"] == 10
    assert thread["file"] == "src/foo.py"
    assert thread["line"] == 42
    assert thread["author"]["login"] == "alice"
    assert len(thread["replies"]) == 1
    assert thread["replies"][0]["author"]["login"] == "bob"


def test_pr_review_threads_outdated_when_position_null():
    comments = [
        _make_comment(20, "carol", "old comment", position=None),
        _make_comment(21, "dan", "current comment", position=3),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    threads = {t["thread_id"]: t for t in data["threads"]}
    assert threads[20]["outdated"] is True
    assert threads[21]["outdated"] is False
    assert data["summary"]["outdated"] == 1
    assert data["summary"]["active"] == 1


def test_pr_review_threads_bot_detection():
    comments = [
        _make_comment(30, "claude-bot", "automated feedback", user_type="Bot"),
        _make_comment(31, "alice", "human feedback", user_type="User"),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    threads = {t["thread_id"]: t for t in data["threads"]}
    assert threads[30]["author"]["type"] == "bot"
    assert threads[31]["author"]["type"] == "human"
    assert data["summary"]["bot"] == 1
    assert data["summary"]["human"] == 1


def test_pr_review_threads_filter_bot():
    comments = [
        _make_comment(40, "bot-reviewer", "style issue", user_type="Bot"),
        _make_comment(41, "alice", "logic issue", user_type="User"),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r", kind="bot")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["author"]["type"] == "bot"


def test_pr_review_threads_filter_human():
    comments = [
        _make_comment(50, "bot-reviewer", "style issue", user_type="Bot"),
        _make_comment(51, "alice", "logic issue", user_type="User"),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r", kind="human")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["author"]["login"] == "alice"


def test_pr_review_threads_filter_outdated():
    comments = [
        _make_comment(60, "alice", "old", position=None),
        _make_comment(61, "alice", "current", position=2),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r", kind="outdated")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["outdated"] is True


def test_pr_review_threads_filter_active():
    comments = [
        _make_comment(70, "alice", "old", position=None),
        _make_comment(71, "alice", "current", position=2),
    ]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r", kind="active")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["outdated"] is False


def test_pr_review_threads_invalid_kind_raises():
    with patch("subprocess.run", side_effect=_threads_side_effect([])):
        with pytest.raises(CommandError):
            pr_review_threads("5", repo="o/r", kind="nonsense")


def test_pr_review_threads_empty_returns_json():
    with patch("subprocess.run", side_effect=_threads_side_effect([])):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    assert data["threads"] == []
    assert data["summary"]["total"] == 0


def test_pr_review_threads_uses_api_endpoint():
    with patch("subprocess.run", side_effect=_threads_side_effect([])) as mock:
        pr_review_threads("7", repo="o/r")
    cmd = mock.call_args_list[1][0][0]
    assert "api" in cmd
    assert "pulls/7/comments" in " ".join(cmd)


def test_pr_review_threads_thread_id_usable_for_reply():
    """thread_id should be a plain int matching comment_id for pr_reply_comment."""
    comments = [_make_comment(99, "alice", "needs work")]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    assert data["threads"][0]["thread_id"] == 99


def test_pr_review_threads_includes_resolve_id_and_resolved_state():
    comments = [
        _make_comment(200, "alice", "nit: rename"),
        _make_comment(201, "alice", "refactor this"),
    ]
    meta = {
        200: {"resolve_id": "PRRT_abc", "resolved": True},
        201: {"resolve_id": "PRRT_xyz", "resolved": False},
    }
    with patch("subprocess.run", side_effect=_threads_side_effect(comments, meta)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    threads = {t["thread_id"]: t for t in data["threads"]}
    assert threads[200]["resolve_id"] == "PRRT_abc"
    assert threads[200]["resolved"] is True
    assert threads[201]["resolve_id"] == "PRRT_xyz"
    assert threads[201]["resolved"] is False
    assert data["summary"]["resolved"] == 1
    assert data["summary"]["unresolved"] == 1


def test_pr_review_threads_filter_unresolved():
    comments = [
        _make_comment(300, "alice", "done"),
        _make_comment(301, "alice", "still pending"),
    ]
    meta = {
        300: {"resolve_id": "PRRT_a", "resolved": True},
        301: {"resolve_id": "PRRT_b", "resolved": False},
    }
    with patch("subprocess.run", side_effect=_threads_side_effect(comments, meta)):
        result = pr_review_threads("5", repo="o/r", kind="unresolved")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["thread_id"] == 301


def test_pr_review_threads_filter_resolved():
    comments = [
        _make_comment(400, "alice", "done"),
        _make_comment(401, "alice", "still pending"),
    ]
    meta = {
        400: {"resolve_id": "PRRT_a", "resolved": True},
        401: {"resolve_id": "PRRT_b", "resolved": False},
    }
    with patch("subprocess.run", side_effect=_threads_side_effect(comments, meta)):
        result = pr_review_threads("5", repo="o/r", kind="resolved")
    data = json.loads(result)
    assert len(data["threads"]) == 1
    assert data["threads"][0]["thread_id"] == 400


def test_pr_review_threads_missing_meta_defaults_to_empty():
    """if GraphQL doesn't return a thread for a comment, resolve_id is '' and resolved is False."""
    comments = [_make_comment(500, "alice", "orphan")]
    with patch("subprocess.run", side_effect=_threads_side_effect(comments, meta=None)):
        result = pr_review_threads("5", repo="o/r")
    data = json.loads(result)
    assert data["threads"][0]["resolve_id"] == ""
    assert data["threads"][0]["resolved"] is False


# ---------------------------------------------------------------------------
# pr_add_review
# ---------------------------------------------------------------------------


def _threads_page(ids: list[int], end_cursor: str | None = None) -> MagicMock:
    threads = {
        "pageInfo": {"hasNextPage": bool(end_cursor), "endCursor": end_cursor},
        "nodes": [
            {
                "id": f"PRRT_{i}",
                "isResolved": True,
                "comments": {"nodes": [{"databaseId": i}]},
            }
            for i in ids
        ],
    }
    data = {"repository": {"pullRequest": {"reviewThreads": threads}}}
    return _mock_run(stdout=json.dumps({"data": data}))


def _read_threads(*responses: MagicMock) -> tuple[dict, list]:
    calls = []
    remaining = iter(responses)

    def run(args, **kwargs):
        if args[0] == "git":
            return _git_remote()
        calls.append((args, kwargs))
        return next(remaining)

    with patch("subprocess.run", side_effect=run):
        return json.loads(pr_review_threads("5", repo="o/r")), calls


def _comments(first: int, last: int) -> list[dict]:
    return [_make_comment(i, "alice", "x") for i in range(first, last + 1)]


def test_pr_review_threads_reads_every_page():
    result, calls = _read_threads(
        _page(_comments(1, 100)),
        _page(_comments(101, 101)),
        _threads_page([1], end_cursor="next"),
        _threads_page([101]),
    )
    assert result["summary"]["total"] == 101
    assert result["threads"][-1]["resolve_id"] == "PRRT_101"
    assert calls[1][0][-1].endswith("per_page=100&page=2")
    assert json.loads(calls[3][1]["input"])["variables"]["cursor"] == "next"


def test_pr_review_threads_revalidates_cached_comments():
    _read_threads(_page(_comments(1, 1)), _threads_page([]))
    result, calls = _read_threads(_page(None), _threads_page([1]))
    assert 'If-None-Match: "v1"' in calls[0][0]
    assert result["threads"][0]["body"] == "x"
    assert result["threads"][0]["resolved"] is True


def test_pr_review_threads_replaces_changed_page():
    _read_threads(_page(_comments(1, 1)), _threads_page([]))
    result, _ = _read_threads(_page(_comments(1, 2), etag='"v2"'), _threads_page([]))
    assert result["summary"]["total"] == 2


def test_pr_review_threads_finds_new_page_behind_unchanged_full_page():
    _read_threads(_page(_comments(1, 100)), _page([]), _threads_page([]))
    result, _ = _read_threads(
        _page(None), _page(_comments(101, 101), etag='"v2"'), _threads_page([])
    )
    assert result["summary"]["total"] == 101


def test_pr_review_threads_failed_revalidation_raises():
    _read_threads(_page(_comments(1, 1)), _threads_page([]))
    with pytest.raises(CommandError, match="HTTP 502"):
        _read_threads(_mock_run(returncode=1, stderr="HTTP 502"))


def test_pr_add_review_posts_to_reviews_endpoint():
    response = {
        "id": 99,
        "state": "COMMENT",
        "user": {"login": "claude"},
        "body": "looks good overall",
    }
    with patch(
        "subprocess.run", return_value=_mock_run(stdout=json.dumps(response))
    ) as mock:
        result = pr_add_review("5", event="COMMENT", body="looks good overall")
    cmd = mock.call_args[0][0]
    assert "api" in cmd
    assert "pulls/5/reviews" in " ".join(cmd)
    assert "#99" in result
    assert "COMMENT" in result


def test_pr_add_review_with_inline_comments():
    response = {
        "id": 100,
        "state": "REQUEST_CHANGES",
        "user": {"login": "reviewer"},
        "body": "",
    }
    inline = [{"path": "src/main.py", "line": 10, "body": "rename this"}]
    with patch(
        "subprocess.run", return_value=_mock_run(stdout=json.dumps(response))
    ) as mock:
        result = pr_add_review("5", event="REQUEST_CHANGES", inline_comments=inline)
    call_kwargs = mock.call_args
    stdin_data = call_kwargs[1]["input"]
    payload = json.loads(stdin_data)
    assert payload["event"] == "REQUEST_CHANGES"
    assert len(payload["comments"]) == 1
    assert payload["comments"][0]["path"] == "src/main.py"
    assert payload["comments"][0]["line"] == 10
    assert "#100" in result


def test_pr_add_review_invalid_event_raises():
    with pytest.raises(CommandError):
        pr_add_review("5", event="INVALID")


def test_pr_add_review_missing_inline_field_raises():
    with pytest.raises(CommandError):
        pr_add_review(
            "5", event="COMMENT", inline_comments=[{"path": "f.py", "body": "x"}]
        )


# ---------------------------------------------------------------------------
# pr_reply_comment
# ---------------------------------------------------------------------------


def test_pr_reply_comment_posts_with_in_reply_to():
    response = {"id": 55, "user": {"login": "me"}, "body": "fixed!"}
    with patch(
        "subprocess.run", return_value=_mock_run(stdout=json.dumps(response))
    ) as mock:
        result = pr_reply_comment("5", comment_id=10, body="fixed!")
    call_kwargs = mock.call_args
    stdin_data = call_kwargs[1]["input"]
    payload = json.loads(stdin_data)
    assert payload["in_reply_to"] == 10
    assert payload["body"] == "fixed!"
    assert "#55" in result


def test_pr_reply_comment_empty_body_raises():
    with pytest.raises(CommandError):
        pr_reply_comment("5", comment_id=10, body="  ")


# ---------------------------------------------------------------------------
# pr_resolve_thread / pr_unresolve_thread
# ---------------------------------------------------------------------------


def _graphql_response(mutation: str, thread_id: str, resolved: bool) -> str:
    return json.dumps(
        {"data": {mutation: {"thread": {"id": thread_id, "isResolved": resolved}}}}
    )


def test_pr_resolve_thread_calls_graphql_mutation():
    response = _graphql_response("resolveReviewThread", "PRRT_abc", True)
    with patch("subprocess.run", return_value=_mock_run(stdout=response)) as mock:
        result = pr_resolve_thread("PRRT_abc")
    cmd = mock.call_args[0][0]
    assert cmd[:4] == ["gh", "api", "graphql", "--input"]
    payload = json.loads(mock.call_args[1]["input"])
    assert "resolveReviewThread" in payload["query"]
    assert payload["variables"] == {"id": "PRRT_abc"}
    assert "resolved=True" in result


def test_pr_unresolve_thread_calls_graphql_mutation():
    response = _graphql_response("unresolveReviewThread", "PRRT_xyz", False)
    with patch("subprocess.run", return_value=_mock_run(stdout=response)) as mock:
        result = pr_unresolve_thread("PRRT_xyz")
    payload = json.loads(mock.call_args[1]["input"])
    assert "unresolveReviewThread" in payload["query"]
    assert payload["variables"] == {"id": "PRRT_xyz"}
    assert "resolved=False" in result


def test_pr_resolve_thread_empty_id_raises():
    with pytest.raises(CommandError):
        pr_resolve_thread("")


def test_pr_unresolve_thread_empty_id_raises():
    with pytest.raises(CommandError):
        pr_unresolve_thread("   ")


def test_pr_resolve_thread_surfaces_graphql_errors():
    response = json.dumps({"data": None, "errors": [{"message": "thread not found"}]})
    with patch("subprocess.run", return_value=_mock_run(stdout=response)):
        with pytest.raises(CommandError, match="thread not found"):
            pr_resolve_thread("PRRT_missing")


def test_pr_resolve_thread_surfaces_nonzero_exit():
    with (
        patch(
            "subprocess.run", return_value=_mock_run(returncode=1, stderr="HTTP 401")
        ),
        pytest.raises(CommandError, match="HTTP 401"),
    ):
        pr_resolve_thread("PRRT_abc")


# ---------------------------------------------------------------------------
# pr_edit_comment
# ---------------------------------------------------------------------------


def test_pr_edit_comment_patches_correct_endpoint():
    response = {"id": 77, "user": {"login": "me"}, "body": "updated text"}
    with patch(
        "subprocess.run", return_value=_mock_run(stdout=json.dumps(response))
    ) as mock:
        result = pr_edit_comment(comment_id=77, body="updated text")
    args = mock.call_args[0][0]
    assert "--method" in args
    assert "PATCH" in args
    assert "pulls/comments/77" in " ".join(args)
    stdin_data = mock.call_args[1]["input"]
    payload = json.loads(stdin_data)
    assert payload["body"] == "updated text"
    assert "#77" in result
    assert "me" in result


def test_pr_edit_comment_empty_body_raises():
    with pytest.raises(CommandError):
        pr_edit_comment(comment_id=77, body="   ")


def test_pr_edit_comment_nonzero_exit_raises():
    with (
        patch(
            "subprocess.run", return_value=_mock_run(returncode=1, stderr="HTTP 404")
        ),
        pytest.raises(CommandError, match="HTTP 404"),
    ):
        pr_edit_comment(comment_id=99, body="oops")


# ---------------------------------------------------------------------------
# pr_delete_comment
# ---------------------------------------------------------------------------


def test_pr_delete_comment_sends_delete_to_correct_endpoint():
    with patch("subprocess.run", return_value=_mock_run()) as mock:
        result = pr_delete_comment(comment_id=42)
    args = mock.call_args[0][0]
    assert "--method" in args
    assert "DELETE" in args
    assert "pulls/comments/42" in " ".join(args)
    assert result == "comment #42 deleted"


def test_pr_delete_comment_nonzero_exit_raises():
    with (
        patch(
            "subprocess.run", return_value=_mock_run(returncode=1, stderr="HTTP 404")
        ),
        pytest.raises(CommandError, match="HTTP 404"),
    ):
        pr_delete_comment(comment_id=99)


# ---------------------------------------------------------------------------
# enterprise host resolution — gh api ignores the checkout's host by default
# ---------------------------------------------------------------------------


def test_url_host_parses_https_ssh_and_scp_urls():
    assert (
        _url_host("https://ai-consortium.ghe.com/AI-Consortium/luminate.git")
        == "ai-consortium.ghe.com"
    )
    assert _url_host("git@github.com:ag/gh-mcp.git") == "github.com"
    assert _url_host("ssh://git@ghe.example.com:2222/o/r.git") == "ghe.example.com"
    assert _url_host("/local/path/repo.git") == ""
    assert _url_host('{"data":') == ""


def test_remote_host_prefers_origin_over_unranked_remotes():
    remotes = (
        "github-backup\tgit@github.com:o/r.git (fetch)\n"
        "origin\thttps://ghe.example.com/o/r.git (fetch)\n"
        "origin\thttps://ghe.example.com/o/r.git (push)\n"
    )
    with patch("subprocess.run", return_value=_mock_run(stdout=remotes)):
        assert _remote_host() == "ghe.example.com"


def test_remote_host_prefers_upstream_over_origin():
    remotes = (
        "origin\thttps://github.com/o/fork.git (fetch)\n"
        "upstream\thttps://ghe.example.com/o/r.git (fetch)\n"
    )
    with patch("subprocess.run", return_value=_mock_run(stdout=remotes)):
        assert _remote_host() == "ghe.example.com"


def test_remote_host_empty_outside_a_git_repo():
    with patch(
        "subprocess.run",
        return_value=_mock_run(returncode=128, stderr="not a git repository"),
    ):
        assert _remote_host() == ""


def test_remote_host_env_override_skips_git(monkeypatch):
    monkeypatch.setenv("GH_HOST", "ghe.example.com")
    with patch("subprocess.run", side_effect=AssertionError("should not run git")):
        assert _remote_host() == "ghe.example.com"


def test_gh_api_targets_the_checkouts_enterprise_host():
    with patch(
        "subprocess.run",
        side_effect=[_git_remote("ghe.example.com"), _mock_run(stdout="[]")],
    ) as mock:
        pr_files("7")
    assert mock.call_args[0][0][:4] == ["gh", "api", "--hostname", "ghe.example.com"]


def test_gh_api_omits_hostname_when_remote_is_unknown():
    with patch(
        "subprocess.run", side_effect=[_git_remote(), _mock_run(stdout="[]")]
    ) as mock:
        pr_files("7")
    assert "--hostname" not in mock.call_args[0][0]


def test_gh_api_takes_host_from_three_part_repo_spec():
    with patch("subprocess.run", return_value=_mock_run(stdout="[]")) as mock:
        pr_files("7", repo="ghe.example.com/o/r")
    cmd = mock.call_args[0][0]
    assert cmd[:4] == ["gh", "api", "--hostname", "ghe.example.com"]
    assert "repos/o/r/pulls/7/files" in " ".join(cmd)
    assert mock.call_count == 1


def test_pr_review_threads_uses_enterprise_host_for_rest_and_graphql():
    with patch(
        "subprocess.run", side_effect=_threads_side_effect([], host="ghe.example.com")
    ) as mock:
        pr_review_threads("5", repo="o/r")
    rest = mock.call_args_list[1][0][0]
    graphql = mock.call_args_list[3][0][0]
    assert rest[:4] == ["gh", "api", "--hostname", "ghe.example.com"]
    assert graphql[:5] == ["gh", "api", "--hostname", "ghe.example.com", "graphql"]


def test_pr_resolve_thread_uses_enterprise_host():
    response = _graphql_response("resolveReviewThread", "PRRT_abc", True)
    with patch(
        "subprocess.run",
        side_effect=[_git_remote("ghe.example.com"), _mock_run(stdout=response)],
    ) as mock:
        pr_resolve_thread("PRRT_abc")
    assert mock.call_args[0][0][:5] == [
        "gh",
        "api",
        "--hostname",
        "ghe.example.com",
        "graphql",
    ]


def test_repo_args_qualifies_repo_with_the_checkout_host():
    with patch("subprocess.run", return_value=_git_remote("ghe.example.com")):
        assert _repo_args("o/r") == ["-R", "ghe.example.com/o/r"]


def test_repo_args_passes_three_part_spec_through_without_probing():
    with patch("subprocess.run", side_effect=AssertionError("should not run git")):
        assert _repo_args("ghe.example.com/o/r") == ["-R", "ghe.example.com/o/r"]


def test_repo_args_empty_without_repo():
    with patch("subprocess.run", side_effect=AssertionError("should not run git")):
        assert _repo_args("") == []


def test_pr_review_threads_accepts_host_qualified_repo():
    _, rest_response, _, graphql_response = _threads_side_effect([])
    with patch("subprocess.run", side_effect=[rest_response, graphql_response]) as mock:
        pr_review_threads("5", repo="ghe.example.com/o/r")
    rest = mock.call_args_list[0][0][0]
    graphql = mock.call_args_list[1][0][0]
    assert rest[:4] == ["gh", "api", "--hostname", "ghe.example.com"]
    assert graphql[:5] == ["gh", "api", "--hostname", "ghe.example.com", "graphql"]
    variables = json.loads(mock.call_args_list[1][1]["input"])["variables"]
    assert variables["owner"] == "o"
    assert variables["name"] == "r"


def test_pr_add_review_rejects_repo_without_owner():
    with (
        patch("subprocess.run", side_effect=AssertionError("should not call gh")),
        pytest.raises(CommandError, match="owner/name"),
    ):
        pr_add_review("5", event="COMMENT", body="x", repo="r")


def test_pr_resolve_thread_rejects_numeric_comment_id():
    with (
        patch("subprocess.run", side_effect=AssertionError("should not call gh")),
        pytest.raises(CommandError, match="resolve_id"),
    ):
        pr_resolve_thread("2345678901")


def test_run_job_view_numeric_job_id_needs_no_run_id():
    with patch("subprocess.run", return_value=_mock_run(stdout="x\ty\tz")) as mock:
        run_job_view(job_name="42", log=True)
    cmd = mock.call_args[0][0]
    assert cmd[:5] == ["gh", "run", "view", "--job", "42"]


def test_run_job_view_job_name_without_run_id_raises():
    with (
        patch("subprocess.run", side_effect=AssertionError("should not call gh")),
        pytest.raises(CommandError, match="run_id is required"),
    ):
        run_job_view(job_name="build")


def test_registered_tool_reports_command_error_as_failed_call():
    with pytest.raises(ToolError, match="thread_id must be a non-empty string"):
        asyncio.run(mcp.call_tool("gh_pr_resolve_thread", {"thread_id": ""}))


_HEAD = "a" * 40
_NEW_HEAD = "b" * 40


def _comment(body="please fix", mine=False, bot=False, database_id=1):
    return {
        "databaseId": database_id,
        "body": body,
        "state": "SUBMITTED",
        "viewerDidAuthor": mine,
        "author": {"__typename": "Bot" if bot else "User"},
    }


class _FakeGitHub:
    """stands in for subprocess.run, keeping PR state across GraphQL calls."""

    def __init__(self, *ids, page_size=100):
        self.threads = {i: {"resolved": False, "comments": [_comment()]} for i in ids}
        self.page_size = page_size
        self.head = _HEAD
        self.state = "OPEN"
        self.pending_reviews = 0
        self.mutations: list[tuple[str, str]] = []
        self.api_calls: list[list[str]] = []
        self.fail: str | None = None
        self.after_mutation = lambda: None

    def __call__(self, args, **kwargs):
        if args[:2] == ["git", "remote"]:
            return _git_remote("github.corp.example")
        self.api_calls.append(args)
        payload = json.loads(kwargs["input"])
        query, variables = payload["query"], payload["variables"]
        if "addPullRequestReviewThreadReply" in query:
            data = self._reply(variables["id"], variables["body"])
        elif "resolveReviewThread" in query:
            data = self._resolve(variables["id"])
        elif "node(id:" in query:
            data = {"node": self._thread(variables["id"], variables["cursor"])}
        else:
            data = {"repository": {"pullRequest": self._pr(variables["cursor"])}}
        if data is None:
            return _mock_run(returncode=1, stderr="HTTP 502")
        return _mock_run(stdout=json.dumps({"data": data}))

    def _page(self, items, cursor):
        start = int(cursor or 0)
        end = start + self.page_size
        info = {"hasNextPage": end < len(items), "endCursor": str(end)}
        return {"pageInfo": info, "nodes": items[start:end]}

    def _pr(self, cursor):
        nodes = [
            {"id": i, "isResolved": t["resolved"]} for i, t in self.threads.items()
        ]
        return {
            "id": "PR_1",
            "state": self.state,
            "headRefOid": self.head,
            "reviewThreads": self._page(nodes, cursor),
        }

    def _thread(self, thread_id, cursor):
        thread = self.threads[thread_id]
        return {
            "id": thread_id,
            "isResolved": thread["resolved"],
            "pullRequest": {
                "id": "PR_1",
                "state": self.state,
                "headRefOid": self.head,
                "reviews": {"totalCount": self.pending_reviews},
            },
            "comments": self._page(thread["comments"], cursor),
        }

    def _reply(self, thread_id, body):
        self.mutations.append(("reply", thread_id))
        if self.fail == "reply":
            return None
        comment = _comment(body, mine=True, database_id=900 + len(self.mutations))
        self.threads[thread_id]["comments"].append(comment)
        self.after_mutation()
        return {"addPullRequestReviewThreadReply": {"comment": comment}}

    def _resolve(self, thread_id):
        self.mutations.append(("resolve", thread_id))
        if self.fail == "resolve":
            return None
        self.threads[thread_id]["resolved"] = True
        self.after_mutation()
        thread = {"id": thread_id, "isResolved": True}
        return {"resolveReviewThread": {"thread": thread}}


def _batch(fake, threads, **kwargs):
    kwargs.setdefault("repo", "owner/name")
    with patch("subprocess.run", side_effect=fake):
        return json.loads(pr_resolve_threads(7, _HEAD, threads, **kwargs))


def _failed_batch(fake, threads):
    with pytest.raises(CommandError) as e:
        _batch(fake, threads, dry_run=False)
    return json.loads(str(e.value))


_MIXED = [{"resolve_id": "PRRT_a", "reply": "fixed"}, {"resolve_id": "PRRT_b"}]


def test_pr_resolve_threads_mixed_actions_leave_unselected_alone():
    fake = _FakeGitHub("PRRT_a", "PRRT_b", "PRRT_c")
    out = _batch(fake, _MIXED, dry_run=False)
    assert fake.mutations == [
        ("reply", "PRRT_a"),
        ("resolve", "PRRT_a"),
        ("resolve", "PRRT_b"),
    ]
    assert out["success"] is True
    assert out["remaining_unresolved"] == 1
    assert out["observed_head_sha"] == _HEAD
    first, second = out["results"]
    assert (first["reply_status"], first["reply_id"]) == ("posted", 901)
    assert (second["reply_status"], second["resolution_status"]) == ("none", "resolved")


def test_pr_resolve_threads_dry_run_is_the_default():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    out = _batch(fake, _MIXED)
    assert fake.mutations == []
    assert out["dry_run"] is True
    assert out["remaining_unresolved"] == 2
    assert [r["reply_status"] for r in out["results"]] == ["would_post", "none"]
    assert {r["resolution_status"] for r in out["results"]} == {"would_resolve"}


def test_pr_resolve_threads_paginates_threads_and_comments():
    fake = _FakeGitHub("PRRT_x", "PRRT_y", "PRRT_a", page_size=1)
    fake.threads["PRRT_a"]["comments"] += [
        _comment("other"),
        _comment("fixed", mine=True, database_id=55),
    ]
    out = _batch(fake, [{"resolve_id": "PRRT_a", "reply": "fixed"}], dry_run=False)
    assert fake.mutations == [("resolve", "PRRT_a")]
    assert out["results"][0]["reply_id"] == 55
    assert out["remaining_unresolved"] == 2


def test_pr_resolve_threads_targets_enterprise_host():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    _batch(fake, _MIXED, dry_run=False)
    assert all(
        call[:4] == ["gh", "api", "--hostname", "github.corp.example"]
        for call in fake.api_calls
    )


def test_pr_resolve_threads_rejects_thread_from_another_pr():
    fake = _FakeGitHub("PRRT_a")
    with pytest.raises(CommandError, match="not review threads of PR #7: PRRT_z"):
        _batch(
            fake, [{"resolve_id": "PRRT_a"}, {"resolve_id": "PRRT_z"}], dry_run=False
        )
    assert fake.mutations == []


@pytest.mark.parametrize(
    "threads",
    [
        [],
        [{}],
        [{"resolve_id": "123"}],
        [{"resolve_id": "PRRT_a"}, {"resolve_id": "PRRT_a"}],
        [{"resolve_id": "PRRT_a", "reply": "  "}],
        [{"resolve_id": "PRRT_a", "body": "typo"}],
    ],
)
def test_pr_resolve_threads_rejects_bad_input_before_any_call(threads):
    fake = _FakeGitHub("PRRT_a")
    with pytest.raises(CommandError):
        _batch(fake, threads, dry_run=False)
    assert fake.api_calls == []


@pytest.mark.parametrize(
    ("attribute", "value", "message"),
    [
        ("head", _NEW_HEAD, "head mismatch"),
        ("state", "MERGED", "not OPEN"),
        ("pending_reviews", 1, "pending review"),
    ],
)
def test_pr_resolve_threads_preflight_rejects_pr_state(attribute, value, message):
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    setattr(fake, attribute, value)
    with pytest.raises(CommandError, match=message):
        _batch(fake, _MIXED, dry_run=False)
    assert fake.mutations == []


def test_pr_resolve_threads_rejects_reply_to_bot_before_writing():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    fake.threads["PRRT_b"]["comments"] = [_comment(bot=True)]
    threads = [{"resolve_id": "PRRT_a"}, {"resolve_id": "PRRT_b", "reply": "ok"}]
    with pytest.raises(CommandError, match="bot thread"):
        _batch(fake, threads, dry_run=False)
    assert fake.mutations == []


def test_pr_resolve_threads_stops_when_head_changes_after_reply():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    fake.after_mutation = lambda: setattr(fake, "head", _NEW_HEAD)
    out = _failed_batch(fake, _MIXED)
    assert fake.mutations == [("reply", "PRRT_a")]
    assert out["success"] is False
    assert out["observed_head_sha"] == _NEW_HEAD
    assert out["results"][0]["reply_status"] == "posted"
    assert out["results"][0]["resolution_status"] == "not_attempted"
    assert out["results"][1]["resolution_status"] == "not_attempted"
    assert out["unfinished"] == _MIXED


def test_pr_resolve_threads_failed_reply_does_not_resolve():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    fake.fail = "reply"
    out = _failed_batch(fake, _MIXED)
    assert fake.mutations == [("reply", "PRRT_a")]
    assert out["results"][0]["reply_status"] == "unknown"
    assert "HTTP 502" in out["results"][0]["error"]
    assert out["unfinished"] == _MIXED


def test_pr_resolve_threads_retry_reuses_posted_reply():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    fake.fail = "resolve"
    first = _failed_batch(fake, _MIXED)
    assert first["results"][0]["resolution_status"] == "unknown"
    fake.fail = None
    fake.mutations.clear()
    out = _batch(fake, first["unfinished"], dry_run=False)
    assert fake.mutations == [("resolve", "PRRT_a"), ("resolve", "PRRT_b")]
    assert out["results"][0]["reply_status"] == "reused"
    assert out["results"][0]["reply_id"] == first["results"][0]["reply_id"]


def test_pr_resolve_threads_skips_resolved_and_reports_unposted_reply():
    fake = _FakeGitHub("PRRT_a", "PRRT_b")
    fake.threads["PRRT_a"]["resolved"] = True
    out = _batch(fake, _MIXED, dry_run=False)
    assert fake.mutations == [("resolve", "PRRT_b")]
    assert out["results"][0]["reply_status"] == "not_posted"
    assert out["results"][0]["resolution_status"] == "already_resolved"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"repository": {"pullRequest": None}},
        {
            "repository": {
                "pullRequest": {
                    "id": "PR_1",
                    "state": "OPEN",
                    "headRefOid": _HEAD,
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": True, "endCursor": None},
                        "nodes": [],
                    },
                }
            }
        },
    ],
)
def test_pr_resolve_threads_rejects_incomplete_response(data):
    response = _mock_run(stdout=json.dumps({"data": data}))
    with pytest.raises(CommandError, match="incomplete response"):
        _batch(lambda *a, **k: response, [{"resolve_id": "PRRT_a"}])


async def test_pr_resolve_threads_partial_failure_is_a_tool_error():
    fake = _FakeGitHub("PRRT_a")
    fake.fail = "resolve"
    arguments = {
        "pr": 7,
        "expected_head_sha": _HEAD,
        "threads": [{"resolve_id": "PRRT_a"}],
        "dry_run": False,
        "repo": "owner/name",
    }
    with (
        patch("subprocess.run", side_effect=fake),
        pytest.raises(ToolError, match='"success":false'),
    ):
        await mcp.call_tool("gh_pr_resolve_threads", arguments)
