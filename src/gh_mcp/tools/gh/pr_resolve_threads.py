import json
import re
from dataclasses import dataclass

from ...app import tool
from ...run import CommandError
from ._api import _gh_api_graphql
from .pr_resolve_thread import _RESOLVE, _validate_thread_id
from .pr_view import _resolve_owner_name

_PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      id
      state
      headRefOid
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved }
      }
    }
  }
}
"""

_THREAD_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      id
      isResolved
      pullRequest {
        id
        state
        headRefOid
        reviews(states: PENDING, first: 1) { totalCount }
      }
      comments(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { databaseId body state viewerDidAuthor author { __typename } }
      }
    }
  }
}
"""

_REPLY = """
mutation($id: ID!, $body: String!) {
  addPullRequestReviewThreadReply(
    input: {pullRequestReviewThreadId: $id, body: $body}
  ) {
    comment { databaseId body state }
  }
}
"""

_SHA_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


@dataclass(frozen=True)
class _Action:
    resolve_id: str
    reply: str | None

    def as_input(self) -> dict[str, str]:
        if self.reply is None:
            return {"resolve_id": self.resolve_id}
        return {"resolve_id": self.resolve_id, "reply": self.reply}


@dataclass(frozen=True)
class _PullRequest:
    id: str
    state: str
    head: str
    threads: dict[str, bool]

    @property
    def unresolved(self) -> int:
        return sum(not resolved for resolved in self.threads.values())


@dataclass(frozen=True)
class _Snapshot:
    pr_id: str
    state: str
    head: str
    pending_review: bool
    resolved: bool
    author_type: str
    matching_reply_id: int | None


@dataclass
class _Result:
    resolve_id: str
    author_type: str
    reply_status: str
    resolution_status: str
    reply_id: int | None = None
    error: str | None = None


def _parse_actions(threads: list[dict]) -> list[_Action]:
    if not isinstance(threads, list) or not threads:
        raise CommandError("threads must be a nonempty list of {resolve_id, reply?}")
    actions: list[_Action] = []
    seen: set[str] = set()
    for item in threads:
        if not isinstance(item, dict) or not set(item) <= {"resolve_id", "reply"}:
            raise CommandError(
                f"each thread takes only 'resolve_id' and 'reply', got {item!r}"
            )
        resolve_id = _validate_thread_id(item.get("resolve_id", ""))
        if resolve_id in seen:
            raise CommandError(f"duplicate resolve_id {resolve_id!r}")
        seen.add(resolve_id)
        reply = item.get("reply")
        if reply is not None and (not isinstance(reply, str) or not reply.strip()):
            raise CommandError(
                f"reply for {resolve_id} is blank. Omit 'reply' to resolve only"
            )
        actions.append(_Action(resolve_id, reply))
    return actions


def _comparable(body: str) -> str:
    """ignores the line-ending and trailing-whitespace changes GitHub may make."""
    return body.replace("\r\n", "\n").rstrip()


def _next_cursor(page_info: dict, previous: str | None) -> str | None:
    if page_info["hasNextPage"] is False:
        return None
    cursor = page_info["endCursor"]
    if page_info["hasNextPage"] is not True or not cursor or cursor == previous:
        raise CommandError("incomplete response: pagination cannot advance")
    return cursor


def _fetch_pr(
    owner: str, name: str, number: int, repo: str, repo_path: str
) -> _PullRequest:
    threads: dict[str, bool] = {}
    cursor = None
    while True:
        data = _gh_api_graphql(
            _PR_QUERY,
            {"owner": owner, "name": name, "number": number, "cursor": cursor},
            cwd=repo_path,
            repo=repo,
        )
        try:
            pr = data["repository"]["pullRequest"]
            pr_id, state, head = pr["id"], pr["state"], pr["headRefOid"]
            page = pr["reviewThreads"]
            for node in page["nodes"]:
                if not isinstance(node["isResolved"], bool):
                    raise CommandError("incomplete response: thread has no state")
                threads[node["id"]] = node["isResolved"]
            cursor = _next_cursor(page["pageInfo"], cursor)
        except (KeyError, TypeError) as e:
            raise CommandError(
                f"incomplete response while reading PR #{number}: {e!r}"
            ) from e
        if not (pr_id and state and head):
            raise CommandError(f"incomplete response while reading PR #{number}")
        if cursor is None:
            return _PullRequest(pr_id, state, head, threads)


def _fetch_thread(action: _Action, repo: str, repo_path: str) -> _Snapshot:
    comments: list[dict] = []
    cursor = None
    while True:
        data = _gh_api_graphql(
            _THREAD_QUERY,
            {"id": action.resolve_id, "cursor": cursor},
            cwd=repo_path,
            repo=repo,
        )
        try:
            node = data["node"]
            if node["id"] != action.resolve_id:
                raise CommandError(
                    f"incomplete response: asked for {action.resolve_id}, got {node['id']}"
                )
            page = node["comments"]
            comments += page["nodes"]
            cursor = _next_cursor(page["pageInfo"], cursor)
            if cursor is not None:
                continue
            pr = node["pullRequest"]
            root_author = comments[0]["author"]
            matching = None
            if action.reply is not None:
                matching = next(
                    (
                        c["databaseId"]
                        for c in comments[1:]
                        if c["viewerDidAuthor"]
                        and c["state"] == "SUBMITTED"
                        and _comparable(c["body"]) == _comparable(action.reply)
                    ),
                    None,
                )
            snapshot = _Snapshot(
                pr_id=pr["id"],
                state=pr["state"],
                head=pr["headRefOid"],
                pending_review=pr["reviews"]["totalCount"] > 0,
                resolved=node["isResolved"],
                # author is null when the account was deleted
                author_type=(
                    "unknown"
                    if root_author is None
                    else "bot"
                    if root_author["__typename"] == "Bot"
                    else "human"
                ),
                matching_reply_id=matching,
            )
        except (KeyError, TypeError, IndexError) as e:
            raise CommandError(
                f"incomplete response while reading {action.resolve_id}: {e!r}"
            ) from e
        if not isinstance(snapshot.resolved, bool) or not snapshot.head:
            raise CommandError(f"incomplete response while reading {action.resolve_id}")
        return snapshot


def _check_target(snapshot: _Snapshot, pr: _PullRequest) -> None:
    if snapshot.pr_id != pr.id:
        raise CommandError("thread does not belong to this PR")
    if snapshot.state != "OPEN":
        raise CommandError(f"PR is {snapshot.state}, not OPEN")
    if snapshot.head != pr.head:
        raise CommandError(f"head changed from {pr.head} to {snapshot.head}")


def _check_can_post(snapshot: _Snapshot) -> None:
    if snapshot.pending_review:
        raise CommandError(
            "you have a pending review on this PR, so a reply would stay unpublished. "
            "Submit or discard the review first"
        )


def _post_reply(action: _Action, repo: str, repo_path: str) -> int:
    data = _gh_api_graphql(
        _REPLY,
        {"id": action.resolve_id, "body": action.reply},
        cwd=repo_path,
        repo=repo,
    )
    try:
        comment = data["addPullRequestReviewThreadReply"]["comment"]
        confirmed = (
            isinstance(comment["databaseId"], int)
            and comment["state"] == "SUBMITTED"
            and _comparable(comment["body"]) == _comparable(action.reply or "")
        )
    except (KeyError, TypeError, AttributeError) as e:
        raise CommandError(f"reply not confirmed: incomplete response {e!r}") from e
    if not confirmed:
        raise CommandError(f"reply not confirmed: got {comment!r}")
    return comment["databaseId"]


def _resolve(action: _Action, repo: str, repo_path: str) -> None:
    data = _gh_api_graphql(
        _RESOLVE, {"id": action.resolve_id}, cwd=repo_path, repo=repo
    )
    try:
        thread = data["resolveReviewThread"]["thread"]
        confirmed = thread["id"] == action.resolve_id and thread["isResolved"] is True
    except (KeyError, TypeError) as e:
        raise CommandError(f"resolve not confirmed: incomplete response {e!r}") from e
    if not confirmed:
        raise CommandError(f"resolve not confirmed: got {thread!r}")


def _plan(action: _Action, snapshot: _Snapshot) -> _Result:
    if action.reply is None:
        reply_status = "none"
    elif snapshot.matching_reply_id is not None:
        reply_status = "would_reuse"
    elif snapshot.resolved:
        reply_status = "not_posted"
    else:
        reply_status = "would_post"
    return _Result(
        action.resolve_id,
        snapshot.author_type,
        reply_status,
        "already_resolved" if snapshot.resolved else "would_resolve",
        reply_id=snapshot.matching_reply_id,
    )


def _apply(
    action: _Action,
    result: _Result,
    pr: _PullRequest,
    repo: str,
    repo_path: str,
) -> str:
    """runs one thread's actions, updating result. returns the last head seen."""
    head = pr.head
    try:
        snapshot = _fetch_thread(action, repo, repo_path)
        head = snapshot.head
        _check_target(snapshot, pr)
        if action.reply is not None:
            if snapshot.matching_reply_id is not None:
                result.reply_status = "reused"
                result.reply_id = snapshot.matching_reply_id
            elif snapshot.resolved:
                result.reply_status = "not_posted"
            else:
                _check_can_post(snapshot)
                result.reply_status = "unknown"
                result.reply_id = _post_reply(action, repo, repo_path)
                result.reply_status = "posted"
                snapshot = _fetch_thread(action, repo, repo_path)
                head = snapshot.head
                _check_target(snapshot, pr)
        if snapshot.resolved:
            result.resolution_status = "already_resolved"
        else:
            result.resolution_status = "unknown"
            _resolve(action, repo, repo_path)
            result.resolution_status = "resolved"
    # OSError too: a subprocess that fails to start must not discard partial progress
    except (CommandError, OSError) as e:
        result.error = str(e)
    return head


@tool("gh")
def pr_resolve_threads(
    pr: str | int,
    expected_head_sha: str,
    threads: list[dict],
    dry_run: bool = True,
    repo: str = "",
    repo_path: str = "",
) -> str:
    """reply to and resolve several selected PR review threads in one call. NOT atomic.

    dry_run defaults to true: it checks the whole batch and returns the planned
    actions without writing. Set dry_run=false only after the user approves those
    actions, including explicit approval for any thread whose author_type is
    'human' or 'unknown'.

    pr: PR number.
    expected_head_sha: full SHA of the head you reviewed.
    threads: list of {resolve_id, reply?}. resolve_id is the full value from
        gh_pr_review_threads. reply is posted verbatim before resolving; omit it
        to resolve only. Replies to bot threads are rejected.
    repo_path: optional local checkout to resolve the repo and GitHub host from.
        Defaults to the current project directory.

    The batch stops at the first error and the call fails with the same JSON,
    where 'unfinished' lists the input items to retry. A retry reuses your
    identical reply already on a thread instead of posting it again. An already
    resolved thread is skipped, and reply_status 'not_posted' marks a reply that
    was not posted on it.
    """
    number = str(pr)
    if not number.isdecimal():
        raise CommandError(f"pr must be a PR number, got {pr!r}")
    expected = expected_head_sha.lower()
    if not _SHA_PATTERN.match(expected):
        raise CommandError(
            f"expected_head_sha must be a full commit SHA, got {expected_head_sha!r}"
        )
    actions = _parse_actions(threads)
    owner, name = _resolve_owner_name(repo, cwd=repo_path)

    target = _fetch_pr(owner, name, int(number), repo, repo_path)
    if target.state != "OPEN":
        raise CommandError(f"PR #{number} is {target.state}, not OPEN")
    if target.head != expected:
        raise CommandError(
            f"head mismatch: expected {expected}, PR #{number} is at {target.head}"
        )
    if missing := [a.resolve_id for a in actions if a.resolve_id not in target.threads]:
        raise CommandError(f"not review threads of PR #{number}: {', '.join(missing)}")
    plans: list[_Result] = []
    for action in actions:
        snapshot = _fetch_thread(action, repo, repo_path)
        _check_target(snapshot, target)
        plan = _plan(action, snapshot)
        if action.reply is not None and snapshot.author_type == "bot":
            raise CommandError(
                f"{action.resolve_id} is a bot thread: omit 'reply' to resolve only"
            )
        if plan.reply_status == "would_post":
            _check_can_post(snapshot)
        plans.append(plan)

    results = plans
    head = target.head
    remaining: int | None = target.unresolved
    unfinished: list[dict[str, str]] = []
    error = None
    if not dry_run:
        results = [
            _Result(
                p.resolve_id,
                p.author_type,
                "none" if a.reply is None else "not_attempted",
                "not_attempted",
            )
            for a, p in zip(actions, plans)
        ]
        for index, (action, result) in enumerate(zip(actions, results)):
            head = _apply(action, result, target, repo, repo_path)
            if result.error:
                error = f"stopped at {action.resolve_id}: {result.error}"
                unfinished = [a.as_input() for a in actions[index:]]
                break
        try:
            after = _fetch_pr(owner, name, int(number), repo, repo_path)
            head, remaining = after.head, after.unresolved
        except (CommandError, OSError) as e:
            remaining = None
            error = error or f"could not count unresolved threads: {e}"

    report = json.dumps(
        {
            "success": error is None,
            "dry_run": dry_run,
            "observed_head_sha": head,
            "remaining_unresolved": remaining,
            "error": error,
            "results": [vars(r) for r in results],
            "unfinished": unfinished,
        },
        separators=(",", ":"),
    )
    if error:
        raise CommandError(report)
    return report
