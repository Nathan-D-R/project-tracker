"""GitHub CLI transport (REST, GraphQL, clone, origin) and shared errors."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

log = logging.getLogger("project_tracker")

SCOPE_MESSAGE = (
    "The tracker board needs the project permission on your GitHub sign-in. "
    "Run this once, finish in the browser, then try again: gh auth refresh -s project"
)


class TrackerError(Exception):
    """A problem the user can fix; shown without a traceback."""


class GhError(TrackerError):
    """A failed GitHub CLI call."""

    def __init__(self, message: str, not_found: bool = False):
        super().__init__(message)
        self.not_found = not_found


def _json_values(text: str, paginate: bool):
    """Parse JSON printed by `gh api`. A paginated call prints one array per page."""
    text = text.strip()
    if not text:
        return None
    decoder, pos, parts = json.JSONDecoder(), 0, []
    while pos < len(text):
        value, end = decoder.raw_decode(text, pos)
        parts.append(value)
        pos = end
        while pos < len(text) and text[pos].isspace():
            pos += 1
    if paginate and all(isinstance(p, list) for p in parts):
        return [item for part in parts for item in part]
    return parts[0]


class Gh:
    """Calls the GitHub REST and GraphQL APIs through the signed-in `gh` command."""

    def __init__(self, exe: str = "gh"):
        self.exe = exe

    def api(self, method: str, path: str, payload: dict | None = None, paginate: bool = False):
        cmd = [self.exe, "api", "-X", method, path]
        if paginate:
            cmd.append("--paginate")
        if payload is not None:
            cmd += ["--input", "-"]
        log.debug("gh %s %s", method, path)
        try:
            done = subprocess.run(
                cmd,
                input=None if payload is None else json.dumps(payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        except FileNotFoundError:
            raise TrackerError("The GitHub command line (gh) is not installed or not on PATH.") from None
        if done.returncode != 0:
            err = (done.stderr or done.stdout).strip()
            raise GhError(
                f"GitHub refused {method} {path.split('?')[0]}: {err}",
                not_found="404" in err or "Not Found" in err,
            )
        return _json_values(done.stdout, paginate)

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        """Run one GraphQL query or mutation and return its data. Missing project scope raises SCOPE_MESSAGE."""
        body = json.dumps({"query": query, "variables": variables or {}})
        log.debug("gh graphql %s", query.split("(")[0].split("{")[0].strip())
        try:
            done = subprocess.run(
                [self.exe, "api", "graphql", "--input", "-"],
                input=body,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        except FileNotFoundError:
            raise TrackerError("The GitHub command line (gh) is not installed or not on PATH.") from None
        try:
            reply = json.loads(done.stdout) if done.stdout.strip() else {}
        except ValueError:
            reply = {}
        errors = reply.get("errors") or []
        blob = " ".join([done.stderr, *[json.dumps(e) for e in errors]])
        if "INSUFFICIENT_SCOPES" in blob or "required scopes" in blob:
            raise TrackerError(SCOPE_MESSAGE)
        real = [e for e in errors if e.get("type") != "NOT_FOUND"]
        if real or (done.returncode != 0 and not errors):
            detail = (real[0].get("message") if real else done.stderr.strip()) or "no detail"
            raise GhError(f"GitHub refused the board request: {detail[:300]}")
        return reply.get("data") or {}

    def clone(self, repo: str, dest: Path, root: Path | None) -> None:
        """Clone `repo` into `dest`, copying local git user.name/user.email from `root` when present."""
        try:
            done = subprocess.run(
                [self.exe, "repo", "clone", repo, str(dest)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        except FileNotFoundError:
            raise TrackerError("The GitHub command line (gh) is not installed or not on PATH.") from None
        if done.returncode != 0:
            raise TrackerError(f"Could not clone {repo}: {(done.stderr or done.stdout).strip()}")
        for key in ("user.name", "user.email"):
            if root is None:
                break
            got = subprocess.run(
                ["git", "-C", str(root), "config", "--local", "--get", key],
                capture_output=True,
                text=True,
            )
            if got.returncode == 0 and got.stdout.strip():
                subprocess.run(
                    ["git", "-C", str(dest), "config", "--local", key, got.stdout.strip()],
                    capture_output=True,
                )

    def origin(self, folder: Path) -> str | None:
        """The `origin` remote URL of the clone in `folder`, or None when absent."""
        done = subprocess.run(
            ["git", "-C", str(folder), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None
