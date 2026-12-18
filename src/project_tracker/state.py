"""Optional JSON state file for tracking seen issue comments and state transitions."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterator


def body_hash(body: str | None) -> str:
    return hashlib.sha256((body or "").replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()[:16]


class StateStore:
    """Read/write per-issue seen timestamps, state, body hash, and title in a local JSON file."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def note(self, number: int, **fields) -> None:
        data = self.load()
        data.setdefault(str(number), {}).update(fields)
        self.save(data)

    def mark_seen(self, issue: dict, comments: list[dict]) -> None:
        stamps = [c.get("created_at") or "" for c in comments if c.get("created_at")]
        self.note(
            issue["number"],
            comment=max(stamps) if stamps else "",
            state=str(issue.get("state") or "open").upper(),
            hash=body_hash(issue.get("body")),
            title=issue.get("title") or "",
        )

    def mark_many_seen(self, issues: list[dict], comments_by_issue: dict[int, list[dict]]) -> None:
        data = self.load()
        for issue in issues:
            num = issue["number"]
            comments = comments_by_issue.get(num, [])
            stamps = [c.get("created_at") or "" for c in comments if c.get("created_at")]
            data.setdefault(str(num), {}).update(
                comment=max(stamps) if stamps else "",
                state=str(issue.get("state") or "open").upper(),
                hash=body_hash(issue.get("body")),
                title=issue.get("title") or "",
            )
        self.save(data)


def diff_inbox(
    issues: list[dict],
    comments_by_issue: dict[int, list[dict]],
    state: dict,
    agent_prefix: str = "Agent:",
) -> Iterator[tuple[dict, list[dict], list[str]]]:
    """Yield `(issue, new_user_comments, notes)` for issues with unseen user activity."""
    for issue in issues:
        num = issue["number"]
        entry = state.get(str(num))
        notes: list[str] = []
        cur_state = str(issue.get("state") or "open").upper()
        if entry is None:
            notes.append("new issue not yet seen")
        else:
            prev_state = str(entry.get("state") or "").upper()
            if prev_state and cur_state != prev_state:
                notes.append("reopened" if cur_state == "OPEN" else "closed")
        last_seen = (entry or {}).get("comment", "")
        comments = comments_by_issue.get(num) or []
        new_comments = [
            c
            for c in comments
            if not (c.get("body") or "").lstrip().startswith(agent_prefix)
            and (c.get("created_at") or "") > last_seen
        ]
        if new_comments or notes:
            yield issue, new_comments, notes
