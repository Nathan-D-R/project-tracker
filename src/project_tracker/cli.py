"""Command-line interface for project-tracker."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Mapping

from .board import Board
from .config import (
    BOARD_KEY,
    CONFIG_KEY,
    TrackerConfig,
    load_tracker_config,
)
from .core import Tracker, default_warn, normalize_status, read_text_file, read_text_value
from .gh import Gh, TrackerError
from .setup_cmd import setup


def _parse_fields(
    pairs: list[str] | None,
    *,
    due: str | None = None,
    size: str | None = None,
    kind: str | None = None,
    config: TrackerConfig,
) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for pair in pairs or ():
        name, eq, value = pair.partition("=")
        if not eq or not name.strip():
            raise TrackerError(f"--field takes NAME=VALUE, for example --field Size=Quick, not {pair!r}.")
        val = value.strip()
        raw_name = name.strip()
        fcfg = config.fields.get(raw_name)
        key = fcfg.name if fcfg is not None else raw_name
        out[key] = None if val.lower() == "none" else val

    for alias_name, alias_val in (("Due", due), ("Size", size), ("Kind", kind)):
        if alias_val is None:
            continue
        cfg = config.fields.get(alias_name)
        if cfg is None:
            raise TrackerError(
                f"--{alias_name.lower()} requires a {alias_name!r} field declared under [[fields.custom]] in tracker.toml."
            )
        out[cfg.name] = None if alias_val.strip().lower() == "none" else alias_val.strip()
    return out


def _add_field_flags(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--field",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="set a configured custom board field (repeatable; use NAME=none to clear)",
    )
    sp.add_argument("--due", help="set the configured Due date field (YYYY-MM-DD or none)")
    sp.add_argument("--size", help="set the configured Size field")
    sp.add_argument("--kind", help="set the configured Kind field")


def _add_gate_flags(sp: argparse.ArgumentParser, *, include_approved: bool = False) -> None:
    sp.add_argument("--allow-multi", action="store_true", help="allow multiple questions when single_question gate is on")
    sp.add_argument(
        "--deliverable",
        action="append",
        default=None,
        metavar="PATH",
        help="deliverable file or folder to verify via configured deliverable_lint_cmd (repeatable)",
    )
    sp.add_argument("--verified", action="store_true", help="confirm deliverables have been verified before review")
    if include_approved:
        sp.add_argument("--approved", action="store_true", help="confirm approval for approval-gated statuses")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="project-tracker",
        description="Personal work tracker CLI backed by GitHub Issues and Projects v2.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="log each GitHub call to stderr")
    p.add_argument("--config", help="path to optional tracker.toml config file")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="open items grouped by status")
    s.add_argument("--status", help="filter to a specific status")
    s.add_argument("--review", "--needs-me", "--needs-you", action="store_true", dest="review",
                   help="filter to review status (and any approval-gated statuses)")
    s.add_argument("--label", help="filter to items carrying this label")
    s.add_argument("--parents", action="store_true", help="only show parent-labeled items")
    s.add_argument("--tasks", action="store_true", help="only show non-parent items")
    s.add_argument("--all", action="store_true", dest="include_all", help="include closed/done items")

    sub.add_parser("inbox", help="items not picked up yet or with new user activity")

    s = sub.add_parser("show", help="one item with metadata, sub-issues, and comments")
    s.add_argument("number", type=int)

    s = sub.add_parser("new", help="add an item")
    s.add_argument("--title", required=True)
    body_group = s.add_mutually_exclusive_group(required=True)
    body_group.add_argument("--body-file", help="path to UTF-8 text file for the issue body")
    body_group.add_argument("--body", help="issue body text, or '-' to read stdin")
    s.add_argument("--status", default=None, help="initial status (defaults to configured inbox status)")
    s.add_argument("--label", action="append", default=[], dest="labels", help="issue label (repeatable)")
    s.add_argument("--project", action="store_true", help="mark as a parent issue with the configured parent_label")
    s.add_argument("--parent", type=int, help="link the new item as a native sub-issue under this parent number")
    _add_field_flags(s)
    _add_gate_flags(s, include_approved=True)

    s = sub.add_parser("link", help="link an existing issue as a native sub-issue under a parent")
    s.add_argument("parent", type=int)
    s.add_argument("child", type=int)

    s = sub.add_parser("reply", help="add an Agent: comment")
    s.add_argument("number", type=int)
    s.add_argument("text", nargs="?", help="comment text, or '-' to read stdin (alternative to --body-file / --body)")
    s.add_argument("--body-file", help="path to UTF-8 text file for the comment")
    s.add_argument("--body", help="comment text, or '-' to read stdin")
    s.add_argument("--ask", help="update the action section in the issue body and move the item to review status")
    _add_field_flags(s)
    _add_gate_flags(s)

    s = sub.add_parser("edit", help="rewrite the title, body, or custom fields")
    s.add_argument("number", type=int)
    s.add_argument("--title")
    edit_body = s.add_mutually_exclusive_group()
    edit_body.add_argument("--body-file", help="path to UTF-8 text file for the updated body")
    edit_body.add_argument("--body", help="updated body text, or '-' to read stdin")
    s.add_argument("--allow-multi", action="store_true")
    _add_field_flags(s)

    s = sub.add_parser("status", help="set the status (and optional custom fields)")
    s.add_argument("number", type=int)
    s.add_argument("status")
    _add_field_flags(s)
    _add_gate_flags(s, include_approved=True)

    s = sub.add_parser("due", help="set or clear the configured Due date field")
    s.add_argument("number", type=int)
    s.add_argument("date", help="YYYY-MM-DD or 'none'")

    s = sub.add_parser("later", help="comment with a trigger and move the item to the deferred/later status")
    s.add_argument("number", type=int)
    s.add_argument("reason", help="when or what trigger reopens this item")

    s = sub.add_parser("close", help="mark an item Done and close it")
    s.add_argument("number", type=int)
    s.add_argument("message", nargs="?", help="optional closing summary comment (or '-' for stdin)")
    s.add_argument("--body-file", help="optional file containing a closing summary comment")

    sub.add_parser("baseline", help="mark all current issues as seen in the state file")

    s = sub.add_parser("seen", help="mark specific issue numbers as seen in the state file")
    s.add_argument("numbers", nargs="+", type=int)

    s = sub.add_parser("watch", help="poll inbox until new user activity arrives")
    s.add_argument("--interval", type=int, default=300, help="seconds between polls (default 300)")
    s.add_argument("--once", action="store_true", help="poll once and exit")

    s = sub.add_parser("setup", help="find or create the repository and board, clone it, and write config")
    s.add_argument("--repo", help="existing private repository as <account>/<name>")
    s.add_argument("--board", help="existing board by number or GitHub URL")
    s.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="STATUS=OPTION",
        help="map a tracker status to an existing board Status option",
    )
    s.add_argument("--clone-dir", help="folder for the repository clone instead of <workspace>/notes")
    s.add_argument("--dry-run", action="store_true")

    return p


def _resolve_reply_body(args: argparse.Namespace, config: TrackerConfig) -> str:
    sources = [x for x in (args.body_file, args.body, args.text) if x is not None]
    if len(sources) == 0:
        raise TrackerError("Give --body-file, --body, or comment text.")
    if len(sources) > 1:
        raise TrackerError("Give only one of --body-file, --body, or positional comment text.")
    if args.body_file is not None:
        return read_text_file(args.body_file, "The comment", require_ascii=config.require_ascii, warn=default_warn)
    val = args.body if args.body is not None else args.text
    return read_text_value(val, "The comment", require_ascii=config.require_ascii, warn=default_warn)


def run(
    args: argparse.Namespace,
    gh: Gh,
    env: Mapping[str, str] | None = None,
    start: Path | None = None,
) -> str:
    toml_path = Path(args.config).expanduser() if getattr(args, "config", None) else None
    if toml_path is not None and not toml_path.is_file():
        raise TrackerError(f"Config file not found: {toml_path}")
    config = load_tracker_config(env, start, toml_path=toml_path)

    if args.cmd == "setup":
        explicit: dict[str, str] = {}
        for pair in args.map:
            status, eq, option = pair.partition("=")
            if not eq or not option.strip():
                raise TrackerError(f"--map takes STATUS=OPTION, for example --map Inbox=Backlog, not {pair!r}.")
            explicit[normalize_status(status, config)] = option.strip()
        return setup(gh, args.repo, args.dry_run, env, start, args.clone_dir, args.board, explicit, config=config)

    if not config.repo:
        raise TrackerError(
            f"The tracker is off: no {CONFIG_KEY} line was found. "
            "Run `project-tracker setup` to turn it on."
        )
    if config.board is None:
        raise TrackerError(
            f"The tracker has no board yet: no {BOARD_KEY} line was found. "
            "Run `project-tracker setup` to add one."
        )

    board = Board(gh, config.repo.split("/")[0], config.board, config.status_map, config=config)
    tracker = Tracker(gh, config.repo, board, config.links, config=config)

    if args.cmd == "list":
        return tracker.list_text(
            args.status,
            review_only=args.review,
            label=args.label,
            parents_only=args.parents,
            tasks_only=args.tasks,
            include_all=args.include_all,
        )
    if args.cmd == "inbox":
        return tracker.inbox_text()
    if args.cmd == "show":
        return tracker.show_text(args.number)
    if args.cmd == "new":
        body = (
            read_text_file(args.body_file, "The body", require_ascii=config.require_ascii, warn=default_warn)
            if args.body_file
            else read_text_value(args.body, "The body", require_ascii=config.require_ascii, warn=default_warn)
        )
        fields = _parse_fields(args.field, due=args.due, size=args.size, kind=args.kind, config=config)
        return tracker.new(
            args.title,
            body,
            args.status,
            labels=args.labels,
            project=args.project,
            parent=args.parent,
            fields=fields,
            allow_multi=args.allow_multi,
            deliverables=args.deliverable,
            verified=args.verified,
            approved=args.approved,
        )
    if args.cmd == "link":
        return tracker.link_sub_issue(args.parent, args.child)
    if args.cmd == "reply":
        body = _resolve_reply_body(args, config)
        fields = _parse_fields(args.field, due=args.due, size=args.size, kind=args.kind, config=config)
        return tracker.reply(
            args.number,
            body,
            ask=args.ask,
            fields=fields,
            allow_multi=args.allow_multi,
            deliverables=args.deliverable,
            verified=args.verified,
        )
    if args.cmd == "edit":
        body: str | None = None
        if args.body_file is not None:
            body = read_text_file(args.body_file, "The body", require_ascii=config.require_ascii, warn=default_warn)
        elif args.body is not None:
            body = read_text_value(args.body, "The body", require_ascii=config.require_ascii, warn=default_warn)
        fields = _parse_fields(args.field, due=args.due, size=args.size, kind=args.kind, config=config)
        return tracker.edit(args.number, args.title, body, fields=fields, allow_multi=args.allow_multi)
    if args.cmd == "status":
        fields = _parse_fields(args.field, due=args.due, size=args.size, kind=args.kind, config=config)
        return tracker.set_status(
            args.number,
            args.status,
            fields=fields,
            allow_multi=args.allow_multi,
            deliverables=args.deliverable,
            verified=args.verified,
            approved=args.approved,
        )
    if args.cmd == "due":
        return tracker.set_due(args.number, args.date)
    if args.cmd == "later":
        return tracker.later(args.number, args.reason)
    if args.cmd == "close":
        msg: str | None = None
        if args.body_file and args.message:
            raise TrackerError("Give either a closing message or --body-file, not both.")
        if args.body_file:
            msg = read_text_file(args.body_file, "The closing note", require_ascii=config.require_ascii, warn=default_warn)
        elif args.message:
            msg = read_text_value(args.message, "The closing note", require_ascii=config.require_ascii, warn=default_warn)
        return tracker.close(args.number, msg)
    if args.cmd == "baseline":
        return tracker.baseline()
    if args.cmd == "seen":
        return tracker.mark_seen(args.numbers)
    if args.cmd == "watch":
        return tracker.watch(interval=args.interval, max_polls=1 if args.once else None)
    raise TrackerError(f"Unknown command {args.cmd}.")


def main(argv: list[str] | None = None, gh: Gh | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        output = run(args, gh or Gh())
        if output:
            print(output)
    except TrackerError as exc:
        print(f"project-tracker: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
