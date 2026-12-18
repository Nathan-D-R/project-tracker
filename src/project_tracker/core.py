"""Core Tracker operations: list, inbox, show, new, reply, edit, status, due, later, close, link, state/watch."""
from __future__ import annotations

import datetime as dt
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from .board import Board, BoardItem
from .config import TrackerConfig, status_key
from .gates import (
    check_approval_gate,
    check_parent_label_gate,
    enforce_review_gates,
    set_action_section,
)
from .gh import Gh, GhError, TrackerError
from .links import BarePathError, LinkConfig, linkify
from .state import StateStore, body_hash, diff_inbox


def default_warn(message: str) -> None:
    print(f"WARN: {message}", file=sys.stderr)


def plain_ascii(
    text: str,
    what: str,
    *,
    require_ascii: bool = True,
    warn: Callable[[str], None] | None = None,
) -> str:
    """Normalize line endings and verify plain ASCII (or warn when `require_ascii=False`)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for number, line in enumerate(text.split("\n"), 1):
        for char in line:
            if ord(char) > 126 or (ord(char) < 32 and char != "\t"):
                msg = (
                    f"{what}, line {number}: the character {char!r} is not plain ASCII. "
                    "Use a hyphen, straight quotes and spelled-out words, then try again."
                )
                if require_ascii:
                    raise TrackerError(msg)
                if warn:
                    warn(msg)
                return text.strip()
    return text.strip()


def read_text_file(
    path: str,
    what: str = "The text file",
    *,
    require_ascii: bool = True,
    warn: Callable[[str], None] | None = None,
) -> str:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise TrackerError(f"Cannot read {path}: {exc.strerror or exc}") from None
    except UnicodeDecodeError:
        raise TrackerError(f"{path} is not UTF-8 or ASCII text. Save it as UTF-8 and try again.") from None
    text = plain_ascii(raw, what, require_ascii=require_ascii, warn=warn)
    if not text:
        raise TrackerError(f"{path} is empty.")
    return text


def read_text_value(
    value: str,
    what: str,
    *,
    require_ascii: bool = True,
    warn: Callable[[str], None] | None = None,
    stdin=None,
) -> str:
    raw = (stdin if stdin is not None else sys.stdin).read() if value == "-" else value
    text = plain_ascii(raw, what, require_ascii=require_ascii, warn=warn)
    if not text:
        raise TrackerError(f"{what} is empty.")
    return text


def normalize_status(text: str, config: TrackerConfig | None = None) -> str:
    cfg = config or TrackerConfig()
    return cfg.statuses.normalize(text)


def short_date(stamp: str, tz_name: str = "America/New_York") -> str:
    """Format an ISO timestamp as e.g. 'Dec 6' in the configured time zone (UTC fallback if tzdata is missing)."""
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        when = when.astimezone(ZoneInfo(tz_name))
    except Exception:
        pass
    return f"{when.strftime('%b')} {when.day}"


def status_of(issue: dict, statuses: dict[int, str], config: TrackerConfig | None = None) -> str:
    """A closed issue is `done_status`. An open one has its board status, or `inbox_status` if not on the board."""
    cfg = config or TrackerConfig()
    if issue.get("state") == "closed":
        return cfg.statuses.done_status
    return statuses.get(issue["number"], cfg.statuses.inbox_status)


def _parent_number(issue: dict) -> int | None:
    purl = issue.get("parent_issue_url") or ""
    if not purl:
        return None
    tail = purl.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _issue_labels(issue: dict) -> list[str]:
    return [lb["name"] for lb in issue.get("labels") or () if lb.get("name")]


class Tracker:
    """High-level tracker operations over a GitHub repository and Projects v2 board."""

    def __init__(
        self,
        gh: Gh,
        repo: str,
        board: Board,
        link_config: LinkConfig | None = None,
        config: TrackerConfig | None = None,
        state: StateStore | None = None,
        warn: Callable[[str], None] | None = None,
    ):
        self.gh = gh
        self.repo = repo
        self.board = board
        self.config = config or TrackerConfig()
        self.link_config = link_config if link_config is not None else self.config.links
        self.state = state if state is not None else (
            StateStore(self.config.state_path) if self.config.state_path else None
        )
        self.warn = warn or default_warn
        self._checked = False
        self._on_board: dict[int, BoardItem] | None = None

    def _board_items(self) -> dict[int, BoardItem]:
        if self._on_board is None:
            self._on_board = self.board.items_detail(self.repo)
        return self._on_board

    def _statuses(self) -> dict[int, str]:
        return {n: self.board.status_for(item.status_option) for n, item in self._board_items().items()}

    def _status(self, issue: dict) -> str:
        return status_of(issue, self._statuses(), self.config)

    def _linked(self, text: str, *, strict: bool | None = None) -> str:
        try:
            return linkify(text, self.link_config, strict=strict, warn=self.warn)
        except BarePathError as exc:
            msg = str(exc)
            raise TrackerError(f"{msg[0].upper()}{msg[1:]}, then try again.") from None

    def _strip_prefix(self, text: str, lead: str = "") -> str:
        s = text.strip()
        prefix = re.escape(self.config.agent_prefix)
        lead_pat = re.escape(lead.strip()) if lead.strip() else ""
        while True:
            before = s
            s = re.sub(rf"^{prefix}\s*", "", s)
            if lead_pat:
                s = re.sub(rf"^{lead_pat}\s*", "", s, flags=re.IGNORECASE)
            if s == before:
                break
        return s

    def _canonicalize_fields(self, fields: dict[str, str | None] | None) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for raw_name, val in (fields or {}).items():
            fcfg = self.config.fields.get(raw_name)
            key = fcfg.name if fcfg is not None else raw_name
            out[key] = val
        return out

    # ------------------------------------------------------------------ reads

    def _items(self, state: str) -> list[dict]:
        rows = self.gh.api("GET", f"repos/{self.repo}/issues?state={state}&per_page=100", paginate=True) or []
        return [row for row in rows if "pull_request" not in row]

    def _issue(self, number: int) -> dict:
        try:
            issue = self.gh.api("GET", f"repos/{self.repo}/issues/{number}")
        except GhError as exc:
            if exc.not_found:
                raise TrackerError(f"There is no item #{number} in {self.repo}.") from None
            raise
        if "pull_request" in issue:
            raise TrackerError(f"#{number} is a pull request, not a tracker item.")
        return issue

    def _comments(self, number: int) -> list[dict]:
        return self.gh.api("GET", f"repos/{self.repo}/issues/{number}/comments?per_page=100", paginate=True) or []

    def _sub_issues(self, number: int) -> list[dict]:
        rows = self.gh.api("GET", f"repos/{self.repo}/issues/{number}/sub_issues?per_page=100", paginate=True) or []
        return [row for row in rows if "pull_request" not in row]

    def _repo_header(self) -> str:
        board_num = getattr(self.board, "number", None)
        if board_num is not None:
            return f"Repo: {self.repo} (Board #{board_num})"
        return f"Repo: {self.repo}"

    def _format_list_row(self, issue: dict, board_item: BoardItem | None, *, omit_field: str | None = None) -> str:
        updated = short_date(issue["updated_at"], self.config.timezone)
        extras: list[str] = []
        if board_item and self.config.fields.custom:
            for cfg in self.config.fields.custom:
                if omit_field and status_key(cfg.name) == status_key(omit_field):
                    continue
                val = board_item.fields.get(cfg.name)
                if val:
                    extras.append(f"{cfg.name}: {val}")
        parent_label = self.config.labels.parent_label
        if parent_label and parent_label in _issue_labels(issue):
            extras.append(parent_label)
        suffix = f"  [{', '.join(extras)}]" if extras else ""
        return f"  #{issue['number']}  {issue['title']}  (updated {updated}){suffix}"

    def list_text(
        self,
        status: str | None = None,
        *,
        review_only: bool = False,
        label: str | None = None,
        parents_only: bool = False,
        tasks_only: bool = False,
        include_all: bool = False,
    ) -> str:
        if parents_only and tasks_only:
            raise TrackerError("Cannot combine --parents and --tasks.")
        wanted = normalize_status(status, self.config) if status else None
        done = self.config.statuses.done_status
        need_closed = include_all or wanted == done
        items = self._items("open") + (self._items("closed") if need_closed else [])
        board_items = self._board_items()
        statuses = {n: self.board.status_for(it.status_option) for n, it in board_items.items()}

        parent_label = self.config.labels.parent_label or "Project"
        filtered: list[dict] = []
        for item in items:
            item_labels = _issue_labels(item)
            if label and not any(lb.lower() == label.lower() for lb in item_labels):
                continue
            is_parent = any(lb.lower() == parent_label.lower() for lb in item_labels)
            if parents_only and not is_parent:
                continue
            if tasks_only and is_parent:
                continue
            filtered.append(item)

        if review_only:
            target_statuses = [self.config.statuses.review_status, *self.config.statuses.approval_required_statuses]
        elif wanted:
            target_statuses = [wanted]
        elif include_all:
            target_statuses = [*self.config.statuses.list_order]
            if done not in target_statuses:
                target_statuses.append(done)
        else:
            target_statuses = list(self.config.statuses.list_order)

        group_field_name = self.config.fields.group_by_field
        group_cfg = self.config.fields.get(group_field_name) if group_field_name else None

        if (wanted or review_only) and group_cfg is not None:
            matched = [it for it in filtered if status_of(it, statuses, self.config) in target_statuses]
            if not matched:
                header = wanted or self.config.statuses.review_status
                return f"{self._repo_header()}\n{header} (0)"
            option_order = list(group_cfg.options)
            buckets: dict[str, list[dict]] = {}
            for item in matched:
                bit = board_items.get(item["number"])
                val = bit.fields.get(group_cfg.name) if bit else None
                key = val or "Unset"
                buckets.setdefault(key, []).append(item)

            ordered_keys = [opt for opt in option_order if opt in buckets]
            for extra_key in sorted(k for k in buckets if k not in ordered_keys and k != "Unset"):
                ordered_keys.append(extra_key)
            if "Unset" in buckets:
                ordered_keys.append("Unset")

            out: list[str] = [self._repo_header()]
            for key in ordered_keys:
                rows = sorted(buckets[key], key=lambda r: r["updated_at"], reverse=True)
                out.append(f"== {key} ({len(rows)}) ==")
                for row in rows:
                    out.append(self._format_list_row(row, board_items.get(row["number"]), omit_field=group_cfg.name))
            return "\n".join(out)

        groups: dict[str, list[dict]] = {s: [] for s in self.config.statuses.order}
        for item in filtered:
            st = status_of(item, statuses, self.config)
            groups.setdefault(st, []).append(item)

        out = [self._repo_header()]
        for name in target_statuses:
            rows = sorted(groups.get(name, []), key=lambda r: r["updated_at"], reverse=True)
            if rows or not wanted:
                out.append(f"{name} ({len(rows)})")
                out += [self._format_list_row(r, board_items.get(r["number"])) for r in rows]
        return "\n".join(out)

    def _answered(self, issue: dict) -> bool:
        """True when the owner wrote the last comment on the item (without agent_prefix)."""
        if not issue.get("comments"):
            return False
        comments = self._comments(issue["number"])
        if not comments:
            return False
        last = comments[-1]
        return (
            last["user"]["login"].lower() == self.repo.split("/")[0].lower()
            and not (last.get("body") or "").lstrip().startswith(self.config.agent_prefix)
        )

    def _all_issues_with_comments(self, state_data: dict | None = None) -> tuple[list[dict], dict[int, list[dict]]]:
        issues = self._items("all")
        since: str | None = None
        if state_data is not None:
            lasts = [
                (state_data.get(str(i["number"])) or {}).get("comment")
                for i in issues
                if i.get("comments")
            ]
            if lasts and all(lasts):
                since = min(lasts)
        path = f"repos/{self.repo}/issues/comments?per_page=100" + (f"&since={since}" if since else "")
        raw_comments = self.gh.api("GET", path, paginate=True) or []
        by_issue: dict[int, list[dict]] = {}
        for comment in raw_comments:
            issue_url = comment.get("issue_url") or ""
            tail = issue_url.rstrip("/").rsplit("/", 1)[-1]
            if tail.isdigit():
                by_issue.setdefault(int(tail), []).append(comment)
        return issues, by_issue

    def _inbox_body(self) -> str | None:
        if self.state is not None:
            state_data = self.state.load()
            issues, by_issue = self._all_issues_with_comments(state_data)
            found = list(diff_inbox(issues, by_issue, state_data, self.config.agent_prefix))
            if not found:
                return None
            statuses = self._statuses()
            out: list[str] = []
            for issue, new_comments, notes in found:
                st = status_of(issue, statuses, self.config)
                note_s = f"  ({', '.join(notes)})" if notes else ""
                out.append(f"#{issue['number']}  {issue['title']}  [{st}]{note_s}")
                for comment in new_comments:
                    stamp = (comment.get("created_at") or "")[:16]
                    snippet = " / ".join((comment.get("body") or "").strip()[:600].splitlines())
                    out.append(f"   {stamp}: {snippet}")
            return "\n".join(out)

        # Zero-config stateless inbox
        items = self._items("open")
        statuses = self._statuses()
        inbox_st = self.config.statuses.inbox_status
        review_st = self.config.statuses.review_status
        rows = [i for i in items if status_of(i, statuses, self.config) == inbox_st]
        answered = [i for i in items if status_of(i, statuses, self.config) == review_st and self._answered(i)]
        if not rows and not answered:
            return None
        rows.sort(key=lambda r: r["created_at"])
        out = []
        if answered:
            out.append(f"Answered ({len(answered)}): you replied last, so these are ready to continue")
            out += [f"  #{r['number']}  {r['title']}  (use `show {r['number']}` to read the answer)" for r in answered]
        if rows:
            out.append(f"{inbox_st} ({len(rows)}), oldest first")
        for row in rows:
            first = " ".join((row.get("body") or "").split())[:160]
            out.append(f"  #{row['number']}  {row['title']}  (added {short_date(row['created_at'], self.config.timezone)})")
            if first:
                out.append(f"      {first}")
        return "\n".join(out)

    def inbox_text(self) -> str:
        body = self._inbox_body()
        return f"{self._repo_header()}\n{body if body is not None else 'The inbox is empty.'}"

    def show_text(self, number: int) -> str:
        issue = self._issue(number)
        comments = self._comments(number)
        owner = self.repo.split("/")[0].lower()
        board_item = self._board_items().get(number)
        status_label = status_of(issue, self._statuses(), self.config)

        out = [
            f"#{number}  {issue['title']}",
            f"Status: {status_label}   Added {short_date(issue['created_at'], self.config.timezone)}   "
            f"Updated {short_date(issue['updated_at'], self.config.timezone)}",
        ]

        meta_parts: list[str] = []
        if board_item and self.config.fields.custom:
            for cfg in self.config.fields.custom:
                val = board_item.fields.get(cfg.name)
                if val:
                    meta_parts.append(f"{cfg.name}: {val}")
        labels = _issue_labels(issue)
        if labels:
            meta_parts.append(f"Labels: {', '.join(labels)}")
        parent = _parent_number(issue)
        if parent is not None:
            meta_parts.append(f"Parent: #{parent}")
        if meta_parts:
            out.append("   ".join(meta_parts))

        if (issue.get("sub_issues_summary") or {}).get("total", 0) > 0:
            subs = self._sub_issues(number)
            if subs:
                out.append("")
                out.append("Sub-issues:")
                for sub in subs:
                    out.append(f"  #{sub['number']}  [{sub['state']}]  {sub['title']}")

        out += ["", (issue.get("body") or "(no body)").strip()]
        for count, comment in enumerate(comments, 1):
            body = (comment.get("body") or "").strip()
            who = (
                "agent"
                if body.startswith(self.config.agent_prefix)
                else ("owner" if comment["user"]["login"].lower() == owner else comment["user"]["login"])
            )
            out += ["", f"--- Comment {count}, {who}, {short_date(comment['created_at'], self.config.timezone)} ---", body]
        return "\n".join(out)

    # ------------------------------------------------------------------ writes

    def _check_writable(self) -> None:
        """Refuse unless the repository is private and owned by the signed-in account."""
        if self._checked:
            return
        me = self.gh.api("GET", "user")["login"]
        repo = self.gh.api("GET", f"repos/{self.repo}")
        if repo["owner"]["login"].lower() != me.lower():
            raise TrackerError(
                f"{self.repo} belongs to {repo['owner']['login']}. "
                f"The tracker writes only to a repository owned by {me}, the signed-in account."
            )
        if not repo.get("private"):
            raise TrackerError(f"{self.repo} is public. The tracker writes only to a private repository.")
        self._checked = True

    def _validate_labels(self, labels: Iterable[str], *, project: bool) -> list[str]:
        out: list[str] = []
        allowed = self.config.labels.allowed
        parent_label = self.config.labels.parent_label or ("Project" if project else None)
        for raw in labels:
            clean = raw.strip()
            if not clean:
                continue
            if allowed:
                matched = next((a for a in allowed if a.lower() == clean.lower()), None)
                if matched is None:
                    raise TrackerError(f"Label {clean!r} is not allowed (choose from: {', '.join(allowed)}).")
                clean = matched
            if clean not in out:
                out.append(clean)
        if self.config.labels.required and not out:
            choices = f" ({', '.join(allowed)})" if allowed else ""
            raise TrackerError(f"At least one --label is required{choices}.")
        if project and parent_label and parent_label not in out:
            out.append(parent_label)
        return out

    def _kind_value(self, field_values: dict[str, str | None]) -> str | None:
        for k, v in field_values.items():
            if status_key(k) == "kind":
                return v
        return None

    def new(
        self,
        title: str,
        body: str,
        status: str | None = None,
        *,
        labels: Iterable[str] = (),
        project: bool = False,
        parent: int | None = None,
        fields: dict[str, str | None] | None = None,
        allow_multi: bool = False,
        deliverables: Iterable[str] | None = None,
        verified: bool = False,
        approved: bool = False,
    ) -> str:
        if project and parent is not None:
            raise TrackerError("An item cannot be both --project and --parent.")
        title = plain_ascii(title, "The title", require_ascii=self.config.require_ascii, warn=self.warn)
        if not title:
            raise TrackerError("The title is empty.")
        target = normalize_status(status or self.config.statuses.inbox_status, self.config)
        if target == self.config.statuses.done_status:
            raise TrackerError(f"A new item cannot start as {target}. Add it, then close it.")

        resolved_labels = self._validate_labels(labels, project=project)
        check_parent_label_gate(target, resolved_labels, "new item", self.config)
        check_approval_gate(target, approved, self.config)

        field_values = self._canonicalize_fields(fields)
        for cfg in self.config.fields.custom:
            if cfg.required_on_new and not field_values.get(cfg.name):
                raise TrackerError(f"Missing required field {cfg.name!r} (pass --field {cfg.name}=<value>).")

        body = self._linked(body)
        if target == self.config.statuses.review_status:
            enforce_review_gates(
                body,
                self.config,
                title=title,
                kind=self._kind_value(field_values),
                allow_multi=allow_multi,
                deliverables=deliverables,
                verified=verified,
                field_values=field_values,
                warn=self.warn,
            )

        self._check_writable()
        self.board.option_for(target)
        self.board.validate_fields(field_values)
        if parent is not None:
            self._issue(parent)

        payload: dict = {"title": title, "body": body}
        if resolved_labels:
            payload["labels"] = resolved_labels
        issue = self.gh.api("POST", f"repos/{self.repo}/issues", payload)
        try:
            self.board.place(issue["node_id"], target, field_values=field_values)
        except TrackerError as exc:
            raise TrackerError(f"Added #{issue['number']} but could not set its status: {exc}") from None

        if parent is not None:
            self.gh.api(
                "POST",
                f"repos/{self.repo}/issues/{parent}/sub_issues",
                {"sub_issue_id": int(issue["id"])},
            )

        self._on_board = None
        if self.state is not None:
            self.state.note(
                issue["number"],
                comment="",
                state="OPEN",
                hash=body_hash(body),
                title=title,
            )
        return f"Added #{issue['number']} ({target}): {issue.get('html_url', '')}".rstrip()

    def link_sub_issue(self, parent: int, child: int) -> str:
        self._check_writable()
        self._issue(parent)
        child_issue = self._issue(child)
        self.gh.api(
            "POST",
            f"repos/{self.repo}/issues/{parent}/sub_issues",
            {"sub_issue_id": int(child_issue["id"])},
        )
        return f"Linked #{child} under #{parent}."

    def reply(
        self,
        number: int,
        body: str,
        *,
        ask: str | None = None,
        fields: dict[str, str | None] | None = None,
        allow_multi: bool = False,
        deliverables: Iterable[str] | None = None,
        verified: bool = False,
    ) -> str:
        self._check_writable()
        issue = self._issue(number)
        body = self._linked(body)
        prefix = self.config.agent_prefix
        if not body.startswith(prefix):
            body = f"{prefix} {body}"

        field_values = self._canonicalize_fields(fields)
        self.board.validate_fields(field_values)
        updated_body: str | None = None
        review_st = self.config.statuses.review_status

        if ask is not None:
            ask_clean = plain_ascii(ask, "The ask", require_ascii=self.config.require_ascii, warn=self.warn)
            ask_linked = self._linked(ask_clean)
            check_parent_label_gate(review_st, _issue_labels(issue), f"#{number}", self.config)
            self.board.option_for(review_st)
            updated_body = set_action_section(issue.get("body") or "", ask_linked, self.config)
            bit = self._board_items().get(number)
            merged_fields = {**(bit.fields if bit else {}), **field_values}
            enforce_review_gates(
                updated_body,
                self.config,
                title=issue.get("title") or "",
                kind=self._kind_value(merged_fields),
                allow_multi=allow_multi,
                deliverables=deliverables,
                verified=verified,
                field_values=merged_fields,
                warn=self.warn,
            )

        self.gh.api("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": body})
        if updated_body is not None:
            patch: dict = {"body": updated_body}
            reopened = issue.get("state") == "closed"
            if reopened:
                patch["state"] = "open"
            self.gh.api("PATCH", f"repos/{self.repo}/issues/{number}", patch)
            bit = self._board_items().get(number)
            self.board.place(
                issue["node_id"],
                review_st,
                bit.item_id if bit else None,
                field_values=field_values,
            )
            self._on_board = None
            if self.state is not None:
                note_kw: dict = {"hash": body_hash(updated_body)}
                if reopened:
                    note_kw["state"] = "OPEN"
                self.state.note(number, **note_kw)
            return f"Commented on #{number} ({review_st})."

        if field_values:
            bit = self._board_items().get(number)
            self.board.place(issue["node_id"], None, bit.item_id if bit else None, field_values=field_values)
            self._on_board = None
        return f"Commented on #{number}."

    def edit(
        self,
        number: int,
        title: str | None = None,
        body: str | None = None,
        *,
        fields: dict[str, str | None] | None = None,
        allow_multi: bool = False,
    ) -> str:
        field_values = self._canonicalize_fields(fields)
        if title is None and body is None and not field_values:
            raise TrackerError("Give --title, --body-file / --body, or --field.")
        self._check_writable()
        issue = self._issue(number)
        self.board.validate_fields(field_values)
        patch: dict = {}
        if title is not None:
            clean_title = plain_ascii(title, "The title", require_ascii=self.config.require_ascii, warn=self.warn)
            if not clean_title:
                raise TrackerError("The title is empty.")
            patch["title"] = clean_title
        if body is not None:
            linked_body = self._linked(body)
            patch["body"] = linked_body
            if self._status(issue) == self.config.statuses.review_status:
                bit = self._board_items().get(number)
                merged_fields = {**(bit.fields if bit else {}), **field_values}
                enforce_review_gates(
                    linked_body,
                    self.config,
                    title=patch.get("title") or issue.get("title") or "",
                    kind=self._kind_value(merged_fields),
                    allow_multi=allow_multi,
                    field_values=merged_fields,
                    warn=self.warn,
                )
        if patch:
            self.gh.api("PATCH", f"repos/{self.repo}/issues/{number}", patch)
        if field_values:
            bit = self._board_items().get(number)
            self.board.place(issue["node_id"], None, bit.item_id if bit else None, field_values=field_values)
            self._on_board = None
        if self.state is not None and patch:
            note_kw: dict = {}
            if "body" in patch:
                note_kw["hash"] = body_hash(patch["body"])
            if "title" in patch:
                note_kw["title"] = patch["title"]
            if note_kw:
                self.state.note(number, **note_kw)
        return f"Updated #{number}."

    def set_status(
        self,
        number: int,
        status: str,
        *,
        fields: dict[str, str | None] | None = None,
        allow_multi: bool = False,
        deliverables: Iterable[str] | None = None,
        verified: bool = False,
        approved: bool = False,
    ) -> str:
        target = normalize_status(status, self.config)
        self._check_writable()
        issue = self._issue(number)
        field_values = self._canonicalize_fields(fields)
        check_parent_label_gate(target, _issue_labels(issue), f"#{number}", self.config)
        check_approval_gate(target, approved, self.config)
        self.board.validate_fields(field_values)

        bit = self._board_items().get(number)
        if target == self.config.statuses.review_status:
            merged_fields = {**(bit.fields if bit else {}), **field_values}
            enforce_review_gates(
                issue.get("body") or "",
                self.config,
                title=issue.get("title") or "",
                kind=self._kind_value(merged_fields),
                allow_multi=allow_multi,
                deliverables=deliverables,
                verified=verified,
                field_values=merged_fields,
                warn=self.warn,
            )

        self.board.place(issue["node_id"], target, bit.item_id if bit else None, field_values=field_values)
        self._on_board = None
        done = self.config.statuses.done_status
        patch: dict = {"state": "closed" if target == done else "open"}
        if target == done:
            patch["state_reason"] = "completed"
        self.gh.api("PATCH", f"repos/{self.repo}/issues/{number}", patch)
        if self.state is not None:
            self.state.note(number, state="CLOSED" if target == done else "OPEN")
        return f"#{number} is now {target}."

    def set_due(self, number: int, date_str: str) -> str:
        due_cfg = self.config.fields.get("Due") or next(
            (f for f in self.config.fields.custom if f.field_type == "date"),
            None,
        )
        if due_cfg is None:
            raise TrackerError(
                "No date field (such as 'Due') is configured. Declare one under [[fields.custom]] in tracker.toml."
            )
        clean = date_str.strip()
        if clean.lower() == "none":
            val: str | None = None
        else:
            try:
                val = dt.date.fromisoformat(clean).isoformat()
            except ValueError:
                raise TrackerError(f"Due date must be YYYY-MM-DD or 'none', not {date_str!r}.") from None
        self._check_writable()
        issue = self._issue(number)
        bit = self._board_items().get(number)
        self.board.place(issue["node_id"], None, bit.item_id if bit else None, field_values={due_cfg.name: val})
        self._on_board = None
        if val is None:
            return f"Cleared {due_cfg.name} on #{number}."
        return f"Set {due_cfg.name} on #{number} to {val}."

    def later(self, number: int, reason: str) -> str:
        clean = plain_ascii(reason, "The reason", require_ascii=self.config.require_ascii, warn=self.warn)
        clean = self._strip_prefix(clean, lead="Later: ")
        if not clean:
            raise TrackerError("Give a reason or trigger for deferring the item.")
        self._check_writable()
        self._issue(number)
        self.reply(number, f"Later: {clean}")
        return self.set_status(number, self.config.statuses.later_status)

    def close(self, number: int, message: str | None = None) -> str:
        if message is not None:
            clean = plain_ascii(message, "The closing note", require_ascii=self.config.require_ascii, warn=self.warn)
            clean = self._strip_prefix(clean, lead="Done: ")
            if clean:
                self.reply(number, f"Done: {clean}")
        return self.set_status(number, self.config.statuses.done_status)

    # ------------------------------------------------------------------ state & watch

    def _require_state(self) -> StateStore:
        if self.state is None:
            raise TrackerError(
                "This command requires a state file. Set TRACKER_STATE or `[tracker].state_file` in tracker.toml."
            )
        return self.state

    def baseline(self) -> str:
        store = self._require_state()
        issues, by_issue = self._all_issues_with_comments()
        store.mark_many_seen(issues, by_issue)
        return f"Marked {len(issues)} items as seen."

    def mark_seen(self, numbers: Iterable[int]) -> str:
        store = self._require_state()
        out = []
        for num in numbers:
            issue = self._issue(num)
            comments = self._comments(num)
            store.mark_seen(issue, comments)
            out.append(f"Seen #{num}.")
        return "\n".join(out)

    def watch(
        self,
        interval: int = 300,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_polls: int | None = None,
    ) -> str:
        self._require_state()
        polls = 0
        while True:
            polls += 1
            self._on_board = None
            try:
                body = self._inbox_body()
                if body is not None:
                    return f"{self._repo_header()}\n{body}"
            except GhError as exc:
                if max_polls is not None and polls >= max_polls:
                    raise
                self.warn(f"watch poll failed ({exc}); retrying in {interval}s")
            if max_polls is not None and polls >= max_polls:
                return ""
            sleep_fn(interval)
