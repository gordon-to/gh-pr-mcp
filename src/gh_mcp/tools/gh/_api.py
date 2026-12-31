import json
import os
import re
import subprocess

from ...run import CommandError, resolve_cwd

# gh's own preference order when picking which remote identifies a checkout.
_REMOTE_PREFERENCE = ("upstream", "github", "origin")

_HOST_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.\-]*$")

_PAGE_SIZE = 100
_CACHE_LIMIT = 256
# every read revalidates by ETag, so an entry is never served stale
_page_cache: dict[tuple[str, ...], tuple[str, list]] = {}


def _split_repo(repo: str) -> tuple[str, str]:
    """split a repo spec into (host, 'owner/name').

    host is '' unless the spec uses the three-part 'host/owner/name' form that
    gh's -R flag also accepts.
    """
    parts = repo.split("/")
    if len(parts) == 3:
        return parts[0], f"{parts[1]}/{parts[2]}"
    return "", repo


def _url_host(url: str) -> str:
    """hostname of a git remote url (https, ssh, or scp-style)."""
    if "://" in url:
        netloc = url.split("://", 1)[1].split("/", 1)[0]
    elif ":" in url:
        netloc = url.split(":", 1)[0]
    else:
        return ""
    host = netloc.rsplit("@", 1)[-1].split(":", 1)[0].lower()
    return host if _HOST_PATTERN.match(host) else ""


def _remote_host(cwd: str = ".") -> str:
    """github hostname backing a checkout's remotes, '' if undeterminable."""
    if host := os.environ.get("GH_HOST"):
        return host
    result = subprocess.run(
        ["git", "remote", "-v"], capture_output=True, text=True, cwd=resolve_cwd(cwd)
    )
    if result.returncode != 0:
        return ""
    hosts: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        name, url = fields[0], fields[1]
        if (host := _url_host(url)) and name not in hosts:
            hosts[name] = host
    for name in _REMOTE_PREFERENCE:
        if name in hosts:
            return hosts[name]
    return next(iter(hosts.values()), "")


def _host_args(repo: str = "", cwd: str = ".") -> list[str]:
    """['--hostname', host] for gh api calls.

    unlike `gh pr`/`gh run`, `gh api` never infers the host from the current
    checkout — it targets github.com unless told otherwise, so every enterprise
    repo 404s without this.
    """
    host, _ = _split_repo(repo)
    host = host or _remote_host(cwd)
    return ["--hostname", host] if host else []


def _repo_args(repo: str, cwd: str = ".") -> list[str]:
    """return ['-R', repo] if repo is given, qualified with the checkout's host."""
    if not repo:
        return []
    host, owner_name = _split_repo(repo)
    host = host or _remote_host(cwd)
    return ["-R", f"{host}/{owner_name}" if host else owner_name]


def _api_repo(repo: str) -> str:
    """repo path component for gh api URLs.

    if repo names a repository use it literally (dropping any host prefix, which
    travels via --hostname instead); otherwise use gh's {owner}/{repo}
    placeholder which resolves from the current git remote.
    """
    owner_name = _split_repo(repo)[1]
    if owner_name and "/" not in owner_name:
        raise CommandError(
            f"repo must be 'owner/name' or 'host/owner/name', got {repo!r}"
        )
    return owner_name or "{owner}/{repo}"


def _gh_api_get(
    endpoint: str, paginate: bool = False, cwd: str = ".", repo: str = ""
) -> str:
    """GET from the GitHub REST API via gh api."""
    args = ["gh", "api", *_host_args(repo, cwd), "--method", "GET"]
    if paginate:
        args.append("--paginate")
    args.append(endpoint)
    result = subprocess.run(args, capture_output=True, text=True, cwd=resolve_cwd(cwd))
    if result.returncode != 0:
        raise CommandError(
            f"gh api GET failed: {(result.stderr or result.stdout).strip()}"
        )
    return result.stdout


def _gh_api_get_cached(endpoint: str, cwd: str = ".", repo: str = "") -> list:
    """GETs one list page, reusing the cached copy when GitHub answers 304."""
    host_args = _host_args(repo, cwd)
    key = (resolve_cwd(cwd), *host_args, endpoint)
    cached = _page_cache.get(key)
    args = ["gh", "api", *host_args, "--method", "GET", "--include"]
    if cached:
        args += ["-H", f"If-None-Match: {cached[0]}"]
    args.append(endpoint)
    result = subprocess.run(args, capture_output=True, text=True, cwd=resolve_cwd(cwd))
    head, _, body = result.stdout.partition("\n\n")
    status_line, *header_lines = head.split("\n")
    # gh exits nonzero on 304
    if cached and status_line.split()[1:2] == ["304"]:
        return cached[1]
    if result.returncode != 0:
        raise CommandError(f"gh api GET failed: {(result.stderr or body).strip()}")
    try:
        items = json.loads(body)
    except json.JSONDecodeError as e:
        raise CommandError(f"gh api GET returned non-JSON: {e}") from e
    if not isinstance(items, list):
        raise CommandError(f"gh api GET returned no list for {endpoint}")
    headers = (line.partition(":") for line in header_lines)
    etag = next((v.strip() for k, _, v in headers if k.lower() == "etag"), "")
    if etag:
        if key not in _page_cache and len(_page_cache) >= _CACHE_LIMIT:
            del _page_cache[next(iter(_page_cache))]
        _page_cache[key] = (etag, items)
    return items


def _gh_api_get_pages(endpoint: str, cwd: str = ".", repo: str = "") -> list:
    items: list = []
    page = 1
    while True:
        batch = _gh_api_get_cached(
            f"{endpoint}?per_page={_PAGE_SIZE}&page={page}", cwd=cwd, repo=repo
        )
        items += batch
        # a cached page can't say whether a later one now exists, so size decides
        if len(batch) < _PAGE_SIZE:
            return items
        page += 1


def _next_cursor(page_info: dict, previous: str | None) -> str | None:
    """Returns the cursor of the next GraphQL page, None after the last one."""
    if page_info["hasNextPage"] is False:
        return None
    cursor = page_info["endCursor"]
    if page_info["hasNextPage"] is not True or not cursor or cursor == previous:
        raise CommandError("incomplete response: pagination cannot advance")
    return cursor


def _gh_api_post(endpoint: str, payload: dict, cwd: str = ".", repo: str = "") -> str:
    """POST JSON to the GitHub REST API via gh api --input."""
    args = [
        "gh",
        "api",
        *_host_args(repo, cwd),
        "--method",
        "POST",
        endpoint,
        "--input",
        "-",
    ]
    result = subprocess.run(
        args,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=resolve_cwd(cwd),
    )
    if result.returncode != 0:
        raise CommandError(
            f"gh api POST failed: {(result.stderr or result.stdout).strip()}"
        )
    return result.stdout


def _gh_api_patch(endpoint: str, payload: dict, cwd: str = ".", repo: str = "") -> str:
    """PATCH JSON to the GitHub REST API via gh api --input."""
    args = [
        "gh",
        "api",
        *_host_args(repo, cwd),
        "--method",
        "PATCH",
        endpoint,
        "--input",
        "-",
    ]
    result = subprocess.run(
        args,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=resolve_cwd(cwd),
    )
    if result.returncode != 0:
        raise CommandError(
            f"gh api PATCH failed: {(result.stderr or result.stdout).strip()}"
        )
    return result.stdout


def _gh_api_delete(endpoint: str, cwd: str = ".", repo: str = "") -> None:
    """DELETE via the GitHub REST API via gh api."""
    args = ["gh", "api", *_host_args(repo, cwd), "--method", "DELETE", endpoint]
    result = subprocess.run(args, capture_output=True, text=True, cwd=resolve_cwd(cwd))
    if result.returncode != 0:
        raise CommandError(
            f"gh api DELETE failed: {(result.stderr or result.stdout).strip()}"
        )


def _gh_api_graphql(
    query: str, variables: dict | None = None, cwd: str = ".", repo: str = ""
) -> dict:
    """run a GraphQL query/mutation via gh api graphql. returns the 'data' object."""
    payload = {"query": query, "variables": variables or {}}
    args = ["gh", "api", *_host_args(repo, cwd), "graphql", "--input", "-"]
    result = subprocess.run(
        args,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=resolve_cwd(cwd),
    )
    if result.returncode != 0:
        raise CommandError(
            f"gh api graphql failed: {(result.stderr or result.stdout).strip()}"
        )
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise CommandError(f"gh api graphql returned non-JSON: {e}") from e
    if errors := body.get("errors"):
        msgs = "; ".join(e.get("message", str(e)) for e in errors)
        raise CommandError(f"graphql errors: {msgs}")
    data = body.get("data")
    if data is None:
        raise CommandError("graphql response missing 'data'")
    return data
