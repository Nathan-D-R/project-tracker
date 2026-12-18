"""In-memory GitHub REST + GraphQL mock for unit tests (zero network calls)."""
from __future__ import annotations

import base64
import re
from pathlib import Path
from urllib.parse import unquote

from project_tracker.config import DEFAULT_STATUSES
from project_tracker.gh import GhError, SCOPE_MESSAGE, TrackerError


class FakeGh:
    """In-memory GitHub supporting repos, issues, comments, sub-issues, Projects v2 boards, and custom fields."""

    def __init__(self, me: str = "alice", repos: dict | None = None):
        self.me = me
        self.repos = repos if repos is not None else {}
        self.calls: list[tuple] = []
        self.clock = 0
        self.next_issue_id = 1000
        self.new_default = "main"
        self.origins: dict[str, str] = {}
        self.boards: dict[int, dict] = {}
        self.scope_ok = True
        self.fail: set[str] = set()
        self.page_size = 100

    def add_repo(self, full: str, private: bool = True) -> dict:
        self.repos[full] = {
            "private": private,
            "labels": [],
            "issues": {},
            "comments": {},
            "sub_issues": {},  # parent_num -> [child_num, ...]
            "files": {},
            "branches": {},
            "default_branch": "main",
            "description": None,
            "node_id": f"R_{full}",
        }
        return self.repos[full]

    def add_board(
        self,
        number: int = 1,
        linked=(),
        options=DEFAULT_STATUSES,
        title: str = "Tracker",
        field: str = "Status",
        views=None,
        extra_fields: list[dict] | None = None,
    ) -> dict:
        """Register an in-memory Projects v2 board.

        `extra_fields` is a list of dicts:
          - `{"name": "Size", "type": "single_select", "options": ["Quick", "Sit-down"]}`
          - `{"name": "Due date", "type": "date"}`
        """
        custom_fields: dict[str, dict] = {}
        for idx, ef in enumerate(extra_fields or ()):
            fid = f"CF_{number}_{idx}"
            ftype = ef.get("type", "single_select")
            opts = {f"CO_{number}_{idx}_{oi}": oname for oi, oname in enumerate(ef.get("options") or ())}
            custom_fields[fid] = {
                "id": fid,
                "name": ef["name"],
                "type": ftype,
                "options": opts,
            }
        self.boards[number] = {
            "id": f"PVT_{number}",
            "number": number,
            "title": title,
            "url": f"https://github.com/users/{self.me}/projects/{number}",
            "field_id": f"F_{number}",
            "field": field,
            "options": {f"O_{number}_{i}": n for i, n in enumerate(options)},
            "extra_fields": custom_fields,
            "items": {},
            "linked": set(linked),
            "views": views
            if views is not None
            else [{"id": f"V_{number}", "name": "View 1", "layout": "TABLE_LAYOUT"}],
        }
        return self.boards[number]

    def status_of(self, repo: str, number: int) -> str | None:
        for board in self.boards.values():
            for item in board["items"].values():
                if item["issue"] == (repo, number):
                    return board["options"].get(item["option"])
        return None

    def field_value_of(self, repo: str, number: int, field_name: str) -> str | None:
        for board in self.boards.values():
            ef = next((f for f in board["extra_fields"].values() if f["name"].lower() == field_name.lower()), None)
            if not ef:
                continue
            for item in board["items"].values():
                if item["issue"] == (repo, number):
                    raw = item.get("fields", {}).get(ef["id"])
                    if ef["type"] == "single_select":
                        return ef["options"].get(raw)
                    return raw
        return None

    def writes(self) -> list[tuple]:
        return [c for c in self.calls if c[0] not in ("GET", "QUERY")]

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        kind, name = re.match(r"\s*(query|mutation)\s+(\w+)", query).groups()
        v = variables or {}
        self.calls.append(("QUERY" if kind == "query" else "MUTATION", name, v))
        if not self.scope_ok:
            raise TrackerError(SCOPE_MESSAGE)
        if name in self.fail:
            raise GhError(f"GitHub refused the board request: {name} failed")
        by_id = {b["id"]: b for b in self.boards.values()}

        if name == "Viewer":
            return {"viewer": {"id": "U_1", "login": self.me, "projectsV2": {"totalCount": len(self.boards)}}}
        if name == "RepoBoards":
            full = f"{v['owner']}/{v['name']}"
            linked = [b for b in self.boards.values() if full in b["linked"]]
            return {
                "repository": {
                    "id": self.repos[full]["node_id"],
                    "projectsV2": {
                        "nodes": [{"number": b["number"], "title": b["title"], "closed": False} for b in linked]
                    },
                }
            }
        if name == "BoardFields":
            b = self.boards.get(v["number"])
            if not b:
                return {"user": {"projectV2": None}}
            field_nodes: list[dict] = [
                {},
                {
                    "id": b["field_id"],
                    "name": b["field"],
                    "options": [{"id": oid, "name": oname} for oid, oname in b["options"].items()],
                },
            ]
            for ef in b["extra_fields"].values():
                if ef["type"] == "single_select":
                    field_nodes.append(
                        {
                            "id": ef["id"],
                            "name": ef["name"],
                            "options": [{"id": oid, "name": oname} for oid, oname in ef["options"].items()],
                        }
                    )
                else:
                    field_nodes.append({"id": ef["id"], "name": ef["name"]})
            return {
                "user": {
                    "projectV2": {
                        "id": b["id"],
                        "title": b["title"],
                        "url": b["url"],
                        "views": {"nodes": b["views"]},
                        "fields": {"nodes": field_nodes},
                    }
                }
            }
        if name == "CreateBoard":
            number = max(self.boards, default=0) + 1
            linked = [full for full, r in self.repos.items() if r["node_id"] == v["repo"]]
            b = self.add_board(number, linked, ("Todo", "In Progress", "Done"), v["title"])
            return {"createProjectV2": {"projectV2": {"id": b["id"], "number": number, "url": b["url"]}}}
        if name == "SetOptions":
            b = next(b for b in self.boards.values() if b["field_id"] == v["field"])
            b["options"] = {f"O_{b['number']}_n{i}": o["name"] for i, o in enumerate(v["options"])}
            return {}
        if name == "SetView":
            view = next(w for b in self.boards.values() for w in b["views"] if w["id"] == v["view"])
            view.update(layout="BOARD_LAYOUT", name=v["name"])
            return {}
        if name == "LinkBoard":
            by_id[v["board"]]["linked"].update(f for f, r in self.repos.items() if r["node_id"] == v["repo"])
            return {}

        b = by_id[v["board"]]
        if name == "BoardItems":
            # Parse any requested dynamic fieldValueByName aliases (e.g. cf_0: fieldValueByName(name: "Size"))
            alias_map = re.findall(r'(\w+):\s*fieldValueByName\(name:\s*"([^"]+)"\)', query)
            ids = list(b["items"])
            start = int(v["cursor"] or 0)
            chunk = ids[start : start + self.page_size]
            nodes = []
            for item_id in chunk:
                item = b["items"][item_id]
                repo, number = item["issue"]
                option = b["options"].get(item["option"])
                node = {
                    "id": item_id,
                    "content": {"number": number, "repository": {"nameWithOwner": repo}},
                    "status": {"name": option} if option else {},
                }
                for alias, fname in alias_map:
                    ef = next((f for f in b["extra_fields"].values() if f["name"] == fname), None)
                    if ef is None:
                        node[alias] = {}
                        continue
                    raw = item.get("fields", {}).get(ef["id"])
                    if ef["type"] == "date":
                        node[alias] = {"date": raw} if raw else {}
                    else:
                        opt_name = ef["options"].get(raw)
                        node[alias] = {"name": opt_name} if opt_name else {}
                nodes.append(node)
            more = start + self.page_size < len(ids)
            return {
                "node": {
                    "items": {
                        "pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page_size)},
                        "nodes": nodes,
                    }
                }
            }
        if name == "AddItem":
            issue = next(
                r["issues"][n]
                for r in self.repos.values()
                for n in r["issues"]
                if r["issues"][n]["node_id"] == v["issue"]
            )
            repo = next(
                f for f, r in self.repos.items() if issue["number"] in r["issues"] and r["issues"][issue["number"]] is issue
            )
            existing = next((i for i, it in b["items"].items() if it["issue"] == (repo, issue["number"])), None)
            if existing is None:
                existing = f"PVTI_{len(b['items']) + 1}"
                b["items"][existing] = {"issue": (repo, issue["number"]), "option": None, "fields": {}}
            return {"addProjectV2ItemById": {"item": {"id": existing}}}
        if name == "SetStatus":
            item = b["items"][v["item"]]
            if v["field"] == b["field_id"]:
                item["option"] = v["option"]
            else:
                item.setdefault("fields", {})[v["field"]] = v["option"]
            return {}
        if name == "SetDateField":
            b["items"][v["item"]].setdefault("fields", {})[v["field"]] = v["date"]
            return {}
        if name == "ClearField":
            item = b["items"][v["item"]]
            if v["field"] == b["field_id"]:
                item["option"] = None
            else:
                item.setdefault("fields", {}).pop(v["field"], None)
            return {}
        raise AssertionError(f"unexpected board call {name}")

    def clone(self, repo: str, dest: Path, root: Path | None) -> None:
        self.calls.append(("CLONE", repo, str(dest)))
        (Path(dest) / ".git").mkdir(parents=True)
        self.origins[str(dest)] = f"https://github.com/{repo}.git"

    def origin(self, folder: Path) -> str | None:
        return self.origins.get(str(folder))

    def stamp(self) -> str:
        self.clock += 1
        day = min(self.clock, 28)
        return f"2026-12-{day:02d}T15:00:00Z"

    def add_issue(
        self,
        repo: str,
        title: str,
        body: str = "",
        labels=(),
        state: str = "open",
        number: int | None = None,
        pull: bool = False,
        created: str | None = None,
        status: str | None = None,
        extra_fields: dict[str, str] | None = None,
    ) -> dict:
        r = self.repos[repo]
        number = number or len(r["issues"]) + 1
        self.next_issue_id += 1
        issue = {
            "id": self.next_issue_id,
            "number": number,
            "node_id": f"I_{repo}_{number}",
            "title": title,
            "body": body,
            "state": state,
            "labels": [{"name": n} for n in labels],
            "html_url": f"https://github.com/{repo}/issues/{number}",
            "created_at": created or self.stamp(),
            "updated_at": self.stamp(),
            "parent_issue_url": None,
            "sub_issues_summary": {"total": 0, "completed": 0},
        }
        if pull:
            issue["pull_request"] = {}
        r["issues"][number] = issue
        if status or extra_fields:
            board = next(b for b in self.boards.values() if repo in b["linked"])
            option = next((i for i, n in board["options"].items() if n == status), None) if status else None
            fmap: dict[str, str] = {}
            for fname, fval in (extra_fields or {}).items():
                ef = next(f for f in board["extra_fields"].values() if f["name"].lower() == fname.lower())
                if ef["type"] == "date":
                    fmap[ef["id"]] = fval
                else:
                    oid = next(oid for oid, oname in ef["options"].items() if oname.lower() == fval.lower())
                    fmap[ef["id"]] = oid
            board["items"][f"PVTI_{len(board['items']) + 1}"] = {
                "issue": (repo, number),
                "option": option,
                "fields": fmap,
            }
        return issue

    def add_comment(self, repo: str, number: int, body: str, user: str | None = None, created_at: str | None = None) -> dict:
        r = self.repos[repo]
        comment = {
            "id": len(r["comments"].get(number, [])) + number * 100,
            "body": body,
            "user": {"login": user or self.me},
            "created_at": created_at or self.stamp(),
            "issue_url": f"https://api.github.com/repos/{repo}/issues/{number}",
        }
        r["comments"].setdefault(number, []).append(comment)
        return comment

    def _repo_api(self, method: str, path: str, payload: dict | None, full: str):
        r = self.repos[full]
        rest = path.split(full, 1)[1]
        if rest == "/contents":
            if not r["files"]:
                raise GhError("HTTP 404: This repository is empty.", not_found=True)
            return [{"name": n} for n in sorted({f.split("/")[0] for f in r["files"]})]
        if rest.startswith("/contents/"):
            name = unquote(rest[len("/contents/") :])
            if method == "GET":
                if name not in r["files"]:
                    raise GhError("HTTP 404: Not Found", not_found=True)
                return {"name": name}
            r["files"][name] = base64.b64decode(payload["content"]).decode("ascii")
            r["branches"].setdefault(r["default_branch"], "sha-1")
            return {}
        if rest.startswith("/git/ref/heads/"):
            name = rest.rsplit("/", 1)[1]
            if name not in r["branches"]:
                raise GhError("HTTP 404: Not Found", not_found=True)
            return {"object": {"sha": r["branches"][name]}}
        if (method, rest) == ("POST", "/git/refs"):
            name = payload["ref"].rsplit("/", 1)[1]
            if name in r["branches"]:
                raise GhError("HTTP 422: Reference already exists")
            r["branches"][name] = payload["sha"]
            return {}
        if method == "DELETE":
            name = rest.rsplit("/", 1)[1]
            if name == r["default_branch"]:
                raise GhError("HTTP 422: cannot delete the default branch")
            del r["branches"][name]
            return None
        if (method, rest) == ("PATCH", ""):
            r["default_branch"] = payload["default_branch"]
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def api(self, method: str, path: str, payload: dict | None = None, paginate: bool = False):
        self.calls.append((method, path.split("?")[0], payload))
        if (method, path) == ("GET", "user"):
            return {"login": self.me}
        if (method, path) == ("POST", "user/repos"):
            made = self.add_repo(f"{self.me}/{payload['name']}", payload["private"])
            made["default_branch"], made["description"] = self.new_default, payload["description"]
            return {"default_branch": self.new_default}
        n = re.match(r"repos/([^/]+/[^/]+)/(?:contents/|contents$|git/)", path) or (
            re.fullmatch(r"repos/([^/]+/[^/]+)", path) if method == "PATCH" else None
        )
        if n:
            if n.group(1) not in self.repos:
                raise GhError("HTTP 404: Not Found", not_found=True)
            return self._repo_api(method, path, payload, n.group(1))

        # Repo-wide comments endpoint: repos/{owner}/{repo}/issues/comments
        m_all_c = re.fullmatch(r"repos/([^/]+/[^/]+)/issues/comments(?:\?(.*))?", path)
        if m_all_c:
            full, query = m_all_c.groups()
            if full not in self.repos:
                raise GhError("HTTP 404: Not Found", not_found=True)
            since = None
            if query:
                ms = re.search(r"since=([^&]+)", query)
                if ms:
                    since = unquote(ms.group(1))
            r = self.repos[full]
            all_cs = [c for cs in r["comments"].values() for c in cs]
            if since:
                all_cs = [c for c in all_cs if c["created_at"] >= since]
            return sorted(all_cs, key=lambda c: c["created_at"])

        m = re.fullmatch(
            r"repos/([^/]+/[^/]+)(?:/(issues|labels)(?:/(\d+))?(?:/(comments|sub_issues))?)?(?:\?.*)?",
            path,
        )
        if not m:
            raise AssertionError(f"unexpected call {method} {path}")
        full, kind, number, sub = m.groups()
        if full not in self.repos:
            raise GhError("HTTP 404: Not Found", not_found=True)
        r = self.repos[full]
        if kind is None:
            return {
                "owner": {"login": full.split("/")[0]},
                "private": r["private"],
                "default_branch": r["default_branch"],
                "description": r["description"],
            }
        if kind == "labels":
            if method == "GET":
                return list(r["labels"])
            r["labels"].append({"name": payload["name"]})
            return {}
        if sub == "comments":
            num = int(number)
            if method == "GET":
                return list(r["comments"].get(num, []))
            return self.add_comment(full, num, payload["body"])
        if sub == "sub_issues":
            parent_num = int(number)
            if parent_num not in r["issues"]:
                raise GhError("HTTP 404: Not Found", not_found=True)
            if method == "GET":
                child_nums = r["sub_issues"].get(parent_num, [])
                return [r["issues"][cn] for cn in child_nums if cn in r["issues"]]
            child_id = int(payload["sub_issue_id"])
            child = next((i for i in r["issues"].values() if i["id"] == child_id), None)
            if child is None:
                raise GhError("HTTP 404: Child issue not found", not_found=True)
            r["sub_issues"].setdefault(parent_num, [])
            if child["number"] not in r["sub_issues"][parent_num]:
                r["sub_issues"][parent_num].append(child["number"])
            child["parent_issue_url"] = f"https://api.github.com/repos/{full}/issues/{parent_num}"
            r["issues"][parent_num]["sub_issues_summary"] = {
                "total": len(r["sub_issues"][parent_num]),
                "completed": sum(1 for cn in r["sub_issues"][parent_num] if r["issues"][cn]["state"] == "closed"),
            }
            return child
        if number is None:
            if method == "GET":
                want = re.search(r"state=(\w+)", path).group(1)
                return [
                    dict(i, comments=len(r["comments"].get(i["number"], [])))
                    for i in r["issues"].values()
                    if want == "all" or i["state"] == want
                ]
            return self.add_issue(full, payload["title"], payload["body"], payload.get("labels", ()))
        num = int(number)
        if num not in r["issues"]:
            raise GhError("HTTP 404: Not Found", not_found=True)
        issue = r["issues"][num]
        if method == "PATCH":
            for key, value in payload.items():
                issue[key] = [{"name": n} for n in value] if key == "labels" else value
            issue["updated_at"] = self.stamp()
        return issue
