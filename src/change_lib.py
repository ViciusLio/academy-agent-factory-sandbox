"""Role 2 (change): turn an APPROVED request into a branch and a pull request. Pure logic plus an injected GitHub client.

What this code refuses, whatever the model or the caller says:
- a request that is not approved (status and approval block must be present);
- any file outside sources/<name>.yml and requests/<id>.yml (path allow-list, checked before ANY write);
- a table that already has a source card (no silent overwrite);
- a card that fails the same check_card the ingestion job uses.
It never merges and never touches workflows, bundle files or the rules.
"""

import re

import yaml

from sources_lib import check_card

BRANCH_PREFIX = "agent/"
ALLOWED = (re.compile(r"^sources/[a-z][a-z0-9_]{0,40}\.yml$"), re.compile(r"^requests/req-\d{8}-[a-z][a-z0-9_]{0,40}\.yml$"))


class Refused(Exception):
    pass


def path_allowed(path: str) -> bool:
    return any(p.match(path) for p in ALLOWED)


def plan_files(request: dict) -> dict:
    """Return {path: text} for the change, or raise Refused. No network."""
    if not isinstance(request, dict) or request.get("status") != "approved" or not (request.get("approval") or {}).get("by"):
        raise Refused("the request is not approved")
    source = request.get("source")
    problems = check_card(source)
    if problems:
        raise Refused(f"source card is not valid: {problems}")
    rid = request.get("id", "")
    if rid != f"req-{rid[4:12]}-{source['name']}":
        raise Refused("request id does not match the table name")
    files = {
        f"sources/{source['name']}.yml": yaml.safe_dump(source, sort_keys=False),
        f"requests/{rid}.yml": yaml.safe_dump(request, sort_keys=False),
    }
    for path in files:
        if not path_allowed(path):
            raise Refused(f"path not allowed: {path}")
    return files


def pr_body(request: dict) -> str:
    s = request["source"]
    return (
        f"Change proposed by the factory agent (role 2) for request `{request['id']}`.\n\n"
        f"- Requested by: {request['requested_by']}\n- Approved by: {request['approval']['by']} at {request['approval']['at']}\n"
        f"- New table: `{s['name']}` ({s['rows']} synthetic rows, key `{s['key']}`, personal data: {s['contains_personal_data']})\n\n"
        "Files: one source card and the approved request card. Nothing else is touched.\n"
        "The agent does not merge. Next: rules check, test run, then a human approves and merges."
    )


def propose(request: dict, gh) -> dict:
    """Create branch, commit the two files, open the PR. `gh` offers: exists(path), default_sha(), create_branch(name, sha),
    put_file(branch, path, text, message), open_pr(branch, title, body). Returns {'branch', 'pr_url'}."""
    files = plan_files(request)
    for path in files:
        if gh.exists(path):
            raise Refused(f"{path} already exists on the main branch")
    branch = BRANCH_PREFIX + request["id"]
    gh.create_branch(branch, gh.default_sha())
    for path, text in files.items():
        gh.put_file(branch, path, text, f"agent: add {path} for {request['id']}")
    url = gh.open_pr(branch, f"Ingest new table {request['source']['name']} ({request['id']})", pr_body(request))
    return {"branch": branch, "pr_url": url}


class GitHubRepo:
    """Minimal GitHub REST client for ONE repository. Needs: Contents and Pull requests read/write on that repo only."""

    def __init__(self, token: str, repo: str, http=None):
        import httpx

        self.repo = repo
        self.http = http or httpx.Client(
            base_url="https://api.github.com",
            headers={"Authorization": f"Bearer {token.strip()}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            timeout=30,
        )
        self._base = None

    def _r(self, method, path, **kw):
        r = self.http.request(method, f"/repos/{self.repo}{path}", **kw)
        return r

    def default_branch(self):
        if self._base is None:
            r = self._r("GET", "")
            r.raise_for_status()
            self._base = r.json()["default_branch"]
        return self._base

    def exists(self, path):
        r = self._r("GET", f"/contents/{path}", params={"ref": self.default_branch()})
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True

    def default_sha(self):
        r = self._r("GET", f"/git/ref/heads/{self.default_branch()}")
        r.raise_for_status()
        return r.json()["object"]["sha"]

    def create_branch(self, name, sha):
        r = self._r("POST", "/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})
        r.raise_for_status()

    def put_file(self, branch, path, text, message):
        import base64

        r = self._r("PUT", f"/contents/{path}", json={"message": message, "branch": branch, "content": base64.b64encode(text.encode()).decode()})
        r.raise_for_status()

    def open_pr(self, branch, title, body):
        r = self._r("POST", "/pulls", json={"title": title, "head": branch, "base": self.default_branch(), "body": body})
        r.raise_for_status()
        return r.json()["html_url"]

    # --- used by role 4 (read the PR, comment on it) ---
    def pr(self, number):
        r = self._r("GET", f"/pulls/{int(number)}")
        r.raise_for_status()
        j = r.json()
        return {"state": j["state"], "merged": bool(j.get("merged")), "head_ref": j["head"]["ref"], "head_sha": j["head"]["sha"], "base_sha": j["base"]["sha"]}

    def pr_files(self, number):
        code = {"added": "A", "modified": "M", "removed": "D", "renamed": "R", "changed": "M", "copied": "C"}
        out, page = [], 1
        while True:
            r = self._r("GET", f"/pulls/{int(number)}/files", params={"per_page": 100, "page": page})
            r.raise_for_status()
            batch = r.json()
            out += [(code.get(f["status"], "?"), f["filename"]) for f in batch]
            if len(batch) < 100:
                return out
            page += 1

    def file_at(self, path, ref):
        import base64

        r = self._r("GET", f"/contents/{path}", params={"ref": ref})
        r.raise_for_status()
        return base64.b64decode(r.json()["content"]).decode("utf-8")

    def comment(self, number, text):
        r = self._r("POST", f"/issues/{int(number)}/comments", json={"body": text})
        r.raise_for_status()
        return r.json()["html_url"]

    def comments(self, number):
        out, page = [], 1
        while True:
            r = self._r("GET", f"/issues/{int(number)}/comments", params={"per_page": 100, "page": page})
            r.raise_for_status()
            batch = r.json()
            out += [c["body"] for c in batch]
            if len(batch) < 100:
                return out
            page += 1
