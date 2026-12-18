"""Tests for zero-config 5-column workflow, setup, write safety, CLI, and Gh wrapper."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from fake_gh import FakeGh
from project_tracker import board as brd
from project_tracker import cli as tr_cli
from project_tracker import config as cfg
from project_tracker import core as tr_core
from project_tracker import gh as tr_gh
from project_tracker import links as tr_links
from project_tracker import setup_cmd

MINE = "alice/notes"


@pytest.fixture
def gh():
    g = FakeGh(me="alice")
    g.add_repo(MINE)
    g.add_board(1, linked=[MINE])
    return g


@pytest.fixture
def t(gh):
    return tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1))


def body_file(tmp_path: Path, text: str, name: str = "body.md") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def run_cli(gh, *argv, repo=MINE):
    env = {cfg.CONFIG_KEY: repo, cfg.BOARD_KEY: "1"} if repo else {}
    with mock.patch.dict("os.environ", env, clear=True):
        return tr_cli.main(list(argv), gh=gh)


def workspace(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "config" / "env").mkdir(parents=True, exist_ok=True)
    return {"TRACKER_WORKSPACE_ROOT": str(tmp_path)}


# ----------------------------------------------------------------------------- text rules


def test_plain_ascii_rejects_smart_punctuation_and_names_the_line():
    with pytest.raises(tr_gh.TrackerError, match=r"line 2.*not plain ASCII"):
        tr_core.plain_ascii("fine\nit\u2019s not fine", "The body")
    assert tr_core.plain_ascii("a\r\nb\r\n", "x") == "a\nb"


def test_read_text_file_rejects_empty_missing_and_non_utf8(tmp_path):
    with pytest.raises(tr_gh.TrackerError, match="empty"):
        tr_core.read_text_file(body_file(tmp_path, "  \n"))
    with pytest.raises(tr_gh.TrackerError, match="Cannot read"):
        tr_core.read_text_file(str(tmp_path / "nope.md"))
    bad = tmp_path / "utf16.md"
    bad.write_bytes("hello".encode("utf-16"))
    with pytest.raises(tr_gh.TrackerError, match="Save it as UTF-8"):
        tr_core.read_text_file(str(bad))


@pytest.mark.parametrize(
    "text,expected",
    [
        ("needs-me", "Needs Me"),
        ("NEEDS ME", "Needs Me"),
        ("done", "Done"),
        ("inbox", "Inbox"),
        ("Waiting", "Waiting"),
        ("working", "Working"),
    ],
)
def test_normalize_status(text, expected):
    assert tr_core.normalize_status(text) == expected


def test_normalize_status_rejects_unknown():
    with pytest.raises(tr_gh.TrackerError, match="one of"):
        tr_core.normalize_status("blocked")


# ----------------------------------------------------------------------------- config & off switch


def test_tracker_is_off_without_config(tmp_path, gh, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run_cli(gh, "list", repo=None) == 1
    assert "tracker is off" in capsys.readouterr().err
    assert gh.calls == []


def test_config_file_names_repo_and_removing_line_turns_it_off(tmp_path):
    env_file = tmp_path / "config" / "env" / "tracker.env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(f"# note\nOTHER=1\n{cfg.CONFIG_KEY}={MINE}\n", encoding="utf-8")
    env = {"TRACKER_WORKSPACE_ROOT": str(tmp_path)}
    assert cfg.configured_repo(env) == MINE
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    with pytest.raises(tr_gh.TrackerError, match="off"):
        cfg.configured_repo(env)


def test_config_found_from_subfolder(tmp_path):
    (tmp_path / "config" / "env").mkdir(parents=True)
    (tmp_path / "config" / "env" / "tracker.env").write_text(f"{cfg.CONFIG_KEY}={MINE}\n", encoding="utf-8")
    inner = tmp_path / "sub" / "nested"
    inner.mkdir(parents=True)
    assert cfg.configured_repo({}, inner) == MINE


@pytest.mark.parametrize("repo", ["not a repo", "../..", "owner/..", "./x", "a/b/c"])
def test_bad_repo_value_is_refused(repo):
    with pytest.raises(tr_gh.TrackerError, match="owner/"):
        cfg.configured_repo({cfg.CONFIG_KEY: repo})


def test_write_config_keeps_other_lines_and_drops_empty_values(tmp_path):
    path = tmp_path / "config" / "env" / "tracker.env"
    path.parent.mkdir(parents=True)
    path.write_text(f"OTHER=1\n{cfg.CONFIG_KEY}=old/one\n{cfg.MAP_KEY}=Inbox=Backlog\n", encoding="utf-8")
    cfg.write_config(path, {cfg.CONFIG_KEY: MINE, cfg.BOARD_KEY: "1", cfg.MAP_KEY: ""})
    assert path.read_text(encoding="utf-8").splitlines() == [
        "OTHER=1",
        f"{cfg.CONFIG_KEY}={MINE}",
        f"{cfg.BOARD_KEY}=1",
    ]


def test_missing_board_line_tells_user_to_run_setup(gh, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with mock.patch.dict("os.environ", {cfg.CONFIG_KEY: MINE}, clear=True):
        assert tr_cli.main(["list"], gh=gh) == 1
    assert "no board yet" in capsys.readouterr().err and gh.calls == []


# ----------------------------------------------------------------------------- reading


def test_list_groups_by_status_with_needs_me_first(gh, t):
    gh.add_issue(MINE, "Quiet one", status="Waiting")
    gh.add_issue(MINE, "Quick note, not on board")
    gh.add_issue(MINE, "Being built", labels=["extra"], status="Working")
    gh.add_issue(MINE, "Please decide", body="Ask: pick one", status="Needs Me")
    gh.add_issue(MINE, "A pull request", pull=True)
    gh.add_issue(MINE, "Old", status="Done", state="closed")
    out = t.list_text()
    lines = out.splitlines()
    assert lines[0] == f"Repo: {MINE} (Board #1)"
    assert lines[1] == "Needs Me (1)" and "Please decide" in lines[2]
    assert [ln for ln in lines[1:] if ln[0] != " "] == ["Needs Me (1)", "Inbox (1)", "Working (1)", "Waiting (1)"]
    assert "Quick note, not on board" in out and "A pull request" not in out and "Old" not in out


def test_list_done_shows_closed_and_open_done_items(gh, t):
    gh.add_issue(MINE, "Open one")
    gh.add_issue(MINE, "Finished", status="Working", state="closed")
    gh.add_issue(MINE, "Marked done on board", status="Done")
    out = t.list_text("done")
    lines = out.splitlines()
    assert lines[0] == f"Repo: {MINE} (Board #1)" and lines[1] == "Done (2)"
    assert "Finished" in out and "Marked done on board" in out and "Open one" not in out


def test_status_of_closed_and_unplaced():
    assert tr_core.status_of({"number": 1, "state": "closed"}, {1: "Working"}) == "Done"
    assert tr_core.status_of({"number": 2, "state": "open"}, {1: "Working"}) == "Inbox"
    assert tr_core.status_of({"number": 1, "state": "open"}, {1: "Working"}) == "Working"


def test_inbox_stateless_lists_oldest_first_and_answered(gh, t):
    gh.add_issue(MINE, "Second", body="line one\nline two", status="Inbox", created="2026-12-05T10:00:00Z")
    gh.add_issue(MINE, "First", body="x" * 400, created="2026-12-04T10:00:00Z")
    gh.add_issue(MINE, "Busy", status="Working")
    gh.add_issue(MINE, "Waiting, no answer", body="Ask: x", status="Needs Me")
    gh.add_issue(MINE, "Answered", body="Ask: y", status="Needs Me")
    gh.add_issue(MINE, "Agent spoke last", body="Ask: z", status="Needs Me")
    gh.add_comment(MINE, 5, "Agent: please pick", user="alice", created_at="2026-12-05T10:00:00Z")
    gh.add_comment(MINE, 5, "Use the second file", user="alice", created_at="2026-12-05T11:00:00Z")
    gh.add_comment(MINE, 6, "Use B", user="alice", created_at="2026-12-05T10:00:00Z")
    gh.add_comment(MINE, 6, "Agent: done", user="alice", created_at="2026-12-05T11:00:00Z")
    out = t.inbox_text()
    assert out.splitlines()[0] == f"Repo: {MINE} (Board #1)"
    assert "Answered (1)" in out and "#5  Answered" in out
    assert "Waiting, no answer" not in out and "Agent spoke last" not in out
    assert out.index("First") < out.index("Second") and "Busy" not in out
    assert "line one line two" in out
    assert max(len(ln) for ln in out.splitlines()) < 200


def test_inbox_empty(t):
    assert t.inbox_text() == f"Repo: {MINE} (Board #1)\nThe inbox is empty."


def test_show_marks_comment_authors_and_rejects_missing_or_pr(gh, t):
    gh.add_issue(MINE, "Item", body="Do the thing", status="Working")
    gh.add_comment(MINE, 1, "Agent: found it", user="alice", created_at="2026-12-05T10:00:00Z")
    gh.add_comment(MINE, 1, "Please also check X", user="alice", created_at="2026-12-05T11:00:00Z")
    gh.add_comment(MINE, 1, "Someone else", user="bob", created_at="2026-12-05T12:00:00Z")
    gh.add_issue(MINE, "A pull request", pull=True)
    out = t.show_text(1)
    assert "Status: Working" in out and "Do the thing" in out
    assert "Comment 1, agent" in out and "Comment 2, owner" in out and "Comment 3, bob" in out
    with pytest.raises(tr_gh.TrackerError, match="no item #9"):
        t.show_text(9)
    with pytest.raises(tr_gh.TrackerError, match="pull request"):
        t.show_text(2)


# ----------------------------------------------------------------------------- writing


def test_new_defaults_to_inbox_and_enforces_needs_me_ask(gh, t):
    msg = t.new("Collect the Q4 files", "Pull them from the archive.")
    assert "Added #1 (Inbox)" in msg
    assert gh.status_of(MINE, 1) == "Inbox" and gh.repos[MINE]["issues"][1]["labels"] == []
    with pytest.raises(tr_gh.TrackerError, match="exactly one ask"):
        t.new("Decide", "No ask here", "needs-me")
    with pytest.raises(tr_gh.TrackerError, match="exactly one ask"):
        t.new("Decide", "Ask: one\nAsk: two", "needs-me")
    assert "Needs Me" in t.new("Decide", "Context.\nAsk: which file is right?", "needs-me")
    with pytest.raises(tr_gh.TrackerError, match="cannot start as Done"):
        t.new("x", "y", "done")


def test_status_and_edit_enforce_ask_for_needs_me(gh, t):
    gh.add_issue(MINE, "No ask yet", body="Work in progress", status="Working")
    with pytest.raises(tr_gh.TrackerError, match='"Ask: "'):
        t.set_status(1, "Needs Me")
    assert gh.status_of(MINE, 1) == "Working"
    t.edit(1, None, "Found it.\nAsk: send the draft to Bob?")
    assert t.set_status(1, "needs me") == "#1 is now Needs Me."
    with pytest.raises(tr_gh.TrackerError, match="exactly one ask"):
        t.edit(1, None, "Rewritten with no ask")
    assert t.edit(1, "New title", "Ask: choose A or B") == "Updated #1."
    assert gh.repos[MINE]["issues"][1]["title"] == "New title"


def test_ask_line_must_start_a_line_and_have_text(gh, t):
    for body in ("Please Ask: this inline", "Ask:", "Ask: "):
        gh.add_issue(MINE, "x", body=body, status="Working")
    for number in (1, 2, 3):
        with pytest.raises(tr_gh.TrackerError):
            t.set_status(number, "Needs Me")


def test_status_board_placement_pagination_mapping_and_state_changes(gh, t):
    gh.add_issue(MINE, "Unplaced", labels=["research"])
    assert "Inbox (1)" in t.list_text() and gh.status_of(MINE, 1) is None
    t.set_status(1, "working")
    assert gh.status_of(MINE, 1) == "Working"
    assert [lb["name"] for lb in gh.repos[MINE]["issues"][1]["labels"]] == ["research"]

    t.set_status(1, "Done")
    assert gh.repos[MINE]["issues"][1]["state"] == "closed"
    assert gh.repos[MINE]["issues"][1]["state_reason"] == "completed"
    t.set_status(1, "Working")
    assert gh.repos[MINE]["issues"][1]["state"] == "open"

    # Pagination
    gh.page_size = 2
    for n in range(4):
        gh.add_issue(MINE, f"Item {n}", status="Working")
    assert "Working (5)" in t.list_text()

    # Other repo on same board ignored
    gh.add_repo("alice/other")
    gh.boards[1]["linked"].add("alice/other")
    gh.add_issue("alice/other", "Elsewhere", status="Needs Me")
    assert "Elsewhere" not in t.list_text() and "Needs Me (0)" in t.list_text()


def test_option_mapping_and_missing_option_stops_before_issue_creation(gh):
    gh.boards[1]["options"] = {"a": "Backlog", "b": "In progress", "c": "needs-me", "d": "Waiting", "e": "Done"}
    board = brd.Board(gh, "alice", 1, {"Inbox": "Backlog", "Working": "In progress"})
    assert [board.option_for(s)[0] for s in cfg.DEFAULT_STATUSES] == [
        "Backlog",
        "In progress",
        "needs-me",
        "Waiting",
        "Done",
    ]
    assert board.status_for("In progress") == "Working" and board.status_for("Unknown") == "Inbox"
    with pytest.raises(tr_gh.TrackerError, match="no option for Inbox"):
        tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1)).new("x", "y")
    assert not gh.repos[MINE]["issues"]


def test_reply_adds_agent_prefix_once(gh, t):
    gh.add_issue(MINE, "x")
    t.reply(1, "Changed the body.")
    t.reply(1, "Agent: already prefixed")
    assert [c["body"] for c in gh.repos[MINE]["comments"][1]] == [
        "Agent: Changed the body.",
        "Agent: already prefixed",
    ]


# ----------------------------------------------------------------------------- write safety


def test_writes_refused_on_other_owner_or_public_repo(gh):
    gh.add_repo("bob/notes")
    gh.add_issue("bob/notes", "Theirs")
    other = tr_core.Tracker(gh, "bob/notes", brd.Board(gh, "bob", 1))
    with pytest.raises(tr_gh.TrackerError, match="owned by alice"):
        other.new("Mine now", "body")
    with pytest.raises(tr_gh.TrackerError, match="owned by"):
        other.set_status(1, "Done")
    assert not [c for c in gh.calls if c[0] in ("POST", "PATCH")]
    assert other.list_text()  # reads allowed

    gh.add_repo("alice/open", private=False)
    with pytest.raises(tr_gh.TrackerError, match="public"):
        tr_core.Tracker(gh, "alice/open", brd.Board(gh, "alice", 1)).new("x", "y")


def test_write_safety_checked_once_and_reads_make_no_writes(gh, t):
    gh.add_issue(MINE, "x")
    t.list_text()
    t.inbox_text()
    t.show_text(1)
    assert not gh.writes()
    t.new("a", "b")
    t.new("c", "d")
    assert [c[1] for c in gh.calls].count("user") == 1


# ----------------------------------------------------------------------------- setup


def test_setup_dry_run_changes_nothing(gh, tmp_path):
    gh.repos.clear()
    gh.boards.clear()
    out = setup_cmd.setup(gh, None, True, workspace(tmp_path))
    assert "Would create the private repository alice/notes" in out and "Dry run" in out
    assert "Would add the starter notes: Projects/Project template.md, README.md, Reference/README.md" in out
    assert f"Would clone alice/notes to {tmp_path / 'notes'}" in out
    assert not gh.repos and not (tmp_path / "config" / "env" / "tracker.env").exists()
    assert not gh.writes()


def test_setup_creates_repo_board_notes_clone_config_and_is_repeatable(gh, tmp_path):
    gh.repos.clear()
    gh.boards.clear()
    env = workspace(tmp_path)
    setup_cmd.setup(gh, None, False, env)
    repo = gh.repos[MINE]
    assert repo["private"] is True
    assert list(gh.boards[1]["options"].values()) == list(cfg.DEFAULT_STATUSES)
    assert gh.boards[1]["linked"] == {MINE}
    assert [v["layout"] for v in gh.boards[1]["views"]] == ["BOARD_LAYOUT"]
    assert set(repo["files"]) == {"README.md", "Reference/README.md", "Projects/Project template.md"}
    assert all(text.isascii() for text in repo["files"].values())
    assert repo["default_branch"] == cfg.NOTES_BRANCH and list(repo["branches"]) == [cfg.NOTES_BRANCH]
    assert (tmp_path / "notes" / ".git").is_dir()

    # Preserves GitHub's default Done option ID
    set_opts = next(c for c in gh.calls if c[1] == "SetOptions")
    done_opt = next(o for o in set_opts[2]["options"] if o["name"] == "Done")
    assert done_opt["id"] == "O_1_2" and "id" not in set_opts[2]["options"][0]

    # Idempotent second run
    writes = len(gh.writes())
    out = setup_cmd.setup(gh, None, False, env)
    assert "already exists and is private" in out and "already cloned" in out and "already has the config lines" in out
    assert len(gh.writes()) == writes and len(gh.boards) == 1


def test_setup_preserves_existing_repo_files_and_branches(gh, tmp_path):
    repo = gh.repos[MINE]
    repo["files"].update({"README.md": "mine", "Daily/today.md": "keep"})
    repo["branches"] = {"main": "sha-1", "dev": "sha-2"}
    repo["labels"] = [{"name": "Inbox"}, {"name": "bug"}]
    setup_cmd.setup(gh, None, False, workspace(tmp_path))
    assert repo["files"] == {"README.md": "mine", "Daily/today.md": "keep"}
    assert repo["default_branch"] == "main" and repo["branches"] == {"main": "sha-1", "dev": "sha-2"}


def test_setup_board_mapping_url_and_label_migration(gh, tmp_path):
    gh.boards[1]["options"] = {"a": "Backlog", "b": "Doing", "c": "Blocked", "d": "Waiting", "e": "Done"}
    gh.add_issue(MINE, "Was blocked", labels=["Needs Me"])
    env = workspace(tmp_path)
    with pytest.raises(tr_gh.TrackerError, match="no option that matches Inbox, Working, Needs Me.*--map"):
        setup_cmd.setup(gh, None, False, env)
    assert not gh.writes()
    mapping = {"Inbox": "Backlog", "Working": "Doing", "Needs Me": "Blocked"}
    out = setup_cmd.setup(gh, None, False, env, mapping=mapping)
    assert "Did copy the status label of 1 open items" in out
    assert gh.status_of(MINE, 1) == "Blocked"
    assert f"{cfg.MAP_KEY}=Inbox=Backlog|Working=Doing|Needs Me=Blocked" in (
        tmp_path / "config" / "env" / "tracker.env"
    ).read_text(encoding="utf-8")


def test_setup_existing_board_url_scope_and_clone_guards(gh, tmp_path):
    env = workspace(tmp_path)
    gh.scope_ok = False
    with pytest.raises(tr_gh.TrackerError, match="gh auth refresh -s project"):
        setup_cmd.setup(gh, None, False, env)
    gh.scope_ok = True

    gh.boards.clear()
    gh.add_board(7, title="My board")
    out = setup_cmd.setup(gh, None, False, env, board_arg="https://github.com/users/alice/projects/7")
    assert 'Board 7, "My board"' in out and gh.boards[7]["linked"] == {MINE}

    # Wrong origin clone folder
    other_dir = tmp_path / "wrong"
    (other_dir / ".git").mkdir(parents=True)
    gh.origins[str(other_dir)] = "https://github.com/alice/other-repo.git"
    out = setup_cmd.setup(gh, None, False, env, clone_dir=str(other_dir))
    assert "not a clone of alice/notes" in out

    # Wrong account or public repo refused
    with pytest.raises(tr_gh.TrackerError, match="your own account"):
        setup_cmd.setup(gh, "bob/notes", False, env)
    gh.add_repo("alice/open", private=False)
    with pytest.raises(tr_gh.TrackerError, match="public"):
        setup_cmd.setup(gh, "alice/open", False, env)


# ----------------------------------------------------------------------------- CLI & Gh wrapper


def test_cli_round_trip(gh, tmp_path, capsys):
    assert run_cli(gh, "new", "--title", "Check archive", "--body-file", body_file(tmp_path, "Look at folder")) == 0
    assert "Added #1 (Inbox)" in capsys.readouterr().out
    assert run_cli(gh, "status", "1", "working") == 0
    assert run_cli(gh, "reply", "1", "--body-file", body_file(tmp_path, "Found three files.", "c.md")) == 0
    assert run_cli(gh, "edit", "1", "--body-file", body_file(tmp_path, "Found.\nAsk: send them?", "e.md")) == 0
    assert run_cli(gh, "status", "1", "needs-me") == 0
    capsys.readouterr()
    assert run_cli(gh, "list") == 0
    assert "Needs Me (1)" in capsys.readouterr().out
    assert run_cli(gh, "show", "1") == 0
    assert "Agent: Found three files." in capsys.readouterr().out
    assert run_cli(gh, "close", "1") == 0
    assert gh.repos[MINE]["issues"][1]["state"] == "closed"


def test_cli_non_ascii_error_has_no_traceback_and_printing_is_safe(gh, tmp_path, capsys):
    assert run_cli(gh, "new", "--title", "T", "--body-file", body_file(tmp_path, "caf\u00e9")) == 1
    err = capsys.readouterr().err
    assert err.startswith("project-tracker: ") and "not plain ASCII" in err
    gh.add_issue(MINE, "From mobile \u2014 caf\u00e9 \U0001f600")
    assert run_cli(gh, "list") == 0
    assert "From mobile" in capsys.readouterr().out


def _completed(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_gh_wrapper_rest_graphql_and_errors():
    with mock.patch("subprocess.run", return_value=_completed('{"number": 3}')) as run:
        out = tr_gh.Gh().api("PATCH", "repos/a/b/issues/3", {"state": "closed"})
    assert run.call_args.args[0] == ["gh", "api", "-X", "PATCH", "repos/a/b/issues/3", "--input", "-"]
    assert json.loads(run.call_args.kwargs["input"]) == {"state": "closed"} and out == {"number": 3}

    with mock.patch("subprocess.run", return_value=_completed('[{"n":1}]\n[{"n":2}]')):
        assert [r["n"] for r in tr_gh.Gh().api("GET", "repos/a/b/issues", paginate=True)] == [1, 2]

    with mock.patch("subprocess.run", return_value=_completed("", "gh: Not Found (HTTP 404)", 1)):
        with pytest.raises(tr_gh.GhError) as exc:
            tr_gh.Gh().api("GET", "repos/a/b")
    assert exc.value.not_found

    reply = json.dumps({"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs read:project"}]})
    with mock.patch("subprocess.run", return_value=_completed(reply, "", 1)):
        with pytest.raises(tr_gh.TrackerError, match="gh auth refresh -s project"):
            tr_gh.Gh().graphql("query Viewer { viewer { id } }")

    gone = json.dumps({"data": {"user": {"projectV2": None}}, "errors": [{"type": "NOT_FOUND", "message": "x"}]})
    with mock.patch("subprocess.run", return_value=_completed(gone, "", 1)):
        assert tr_gh.Gh().graphql("query BoardFields { x }") == {"user": {"projectV2": None}}

    with mock.patch("subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(tr_gh.TrackerError, match="not installed"):
            tr_gh.Gh().api("GET", "user")


# ----------------------------------------------------------------------------- regression & edge cases


def test_reply_ask_replaces_entire_existing_ask_line_without_leftover_tail(gh, t):
    gh.add_issue(MINE, "Pick option", body="Context.\nAsk: old long question that must vanish completely\nMore notes.", status="Working")
    t.reply(1, "Updated draft.", ask="approve option B?")
    body = gh.repos[MINE]["issues"][1]["body"]
    assert "Ask: approve option B?" in body
    assert "old long question" not in body
    assert "More notes." in body


def test_later_and_close_strip_duplicate_prefixes(gh, t):
    gh.add_issue(MINE, "Item A", status="Working")
    t.later(1, "Later: next Monday")
    t.later(1, "Agent: Later: next Tuesday")
    t.later(1, "Later: Agent: next Wednesday")
    t.close(1, "Done: shipped v1")
    t.close(1, "Agent: Done: shipped v2")
    t.close(1, "Agent: shipped v3")
    bodies = [c["body"] for c in gh.repos[MINE]["comments"][1]]
    assert bodies == [
        "Agent: Later: next Monday",
        "Agent: Later: next Tuesday",
        "Agent: Later: next Wednesday",
        "Agent: Done: shipped v1",
        "Agent: Done: shipped v2",
        "Agent: Done: shipped v3",
    ]


def test_reply_ask_checks_board_option_before_commenting_and_reopens_closed_issue(gh, tmp_path):
    # Missing review option stops before posting comment
    gh.add_issue(MINE, "Item", body="Details", status="Working")
    gh.boards[1]["options"] = {"a": "Inbox", "b": "Working", "c": "Done"}
    tracker = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1))
    with pytest.raises(tr_gh.TrackerError, match="no option for Needs Me"):
        tracker.reply(1, "Progress.", ask="approve?")
    assert 1 not in gh.repos[MINE]["comments"]

    # Closed issue is reopened on reply --ask and state records OPEN
    from project_tracker.state import StateStore

    gh.boards[1]["options"] = {f"O_1_{i}": n for i, n in enumerate(cfg.DEFAULT_STATUSES)}
    gh.add_issue(MINE, "Closed item", body="Old details", status="Done", state="closed")
    state_file = tmp_path / "state.json"
    store = StateStore(state_file)
    store.note(2, state="CLOSED", comment="")
    tracker2 = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1), state=store)
    tracker2.reply(2, "Reopening with question.", ask="confirm rerun?")
    assert gh.repos[MINE]["issues"][2]["state"] == "open"
    assert gh.status_of(MINE, 2) == "Needs Me"
    assert store.load()["2"]["state"] == "OPEN"


def test_status_key_preserves_digits_so_numbered_options_never_collide():
    assert cfg.status_key("P0") != cfg.status_key("P1")
    assert cfg.status_key("Phase 1") == "phase1"
    assert cfg.status_key("Phase 2") == "phase2"


def test_setup_rejects_malformed_repo_and_preserves_notes_dir_on_clone_failure(gh, tmp_path):
    env = workspace(tmp_path)
    with pytest.raises(tr_gh.TrackerError, match="owner/"):
        setup_cmd.setup(gh, "alice", False, env)

    # Existing NOTES_DIR is preserved when clone fails on a re-run
    env_file = tmp_path / "config" / "env" / "tracker.env"
    env_file.write_text(f"{cfg.CONFIG_KEY}={MINE}\n{cfg.BOARD_KEY}=1\n{cfg.DIR_KEY}=/existing/notes\n", encoding="utf-8")

    def broken_clone(repo, dest, root):
        raise tr_gh.TrackerError("network down")

    gh.clone = broken_clone
    setup_cmd.setup(gh, None, False, env)
    text = env_file.read_text(encoding="utf-8")
    assert f"{cfg.DIR_KEY}=/existing/notes" in text


def test_edit_rejects_empty_title(gh, t):
    gh.add_issue(MINE, "Original")
    with pytest.raises(tr_gh.TrackerError, match="title is empty"):
        t.edit(1, "   ", None)


def test_board_items_detail_skips_null_graphql_nodes(gh):
    gh.add_issue(MINE, "Real item", status="Working")
    real_gql = gh.graphql

    def gql_with_null(query, variables=None):
        res = real_gql(query, variables)
        if "BoardItems" in query:
            res["node"]["items"]["nodes"].insert(0, None)
        return res

    gh.graphql = gql_with_null
    items = brd.Board(gh, "alice", 1).items_detail(MINE)
    assert list(items.keys()) == [1]


def test_workspace_root_supports_prefixed_env_and_skips_example_only_dirs(tmp_path: Path):
    ws = tmp_path / "main-ws"
    (ws / "config" / "env").mkdir(parents=True)
    (ws / "config" / "env" / "tracker.env").write_text(f"{cfg.CONFIG_KEY}={MINE}\n", encoding="utf-8")

    # External worktree with no config/env falls back to *_WORKSPACE_ROOT
    ext = tmp_path / "external-wt"
    ext.mkdir()
    assert cfg.workspace_root({"TEAM_WORKSPACE_ROOT": str(ws)}, ext) == ws
    assert cfg.configured_repo({"TEAM_WORKSPACE_ROOT": str(ws)}, ext) == MINE

    # Sibling clone that has only config/env/tracker.example.env still uses *_WORKSPACE_ROOT
    sibling = tmp_path / "agent-ws"
    (sibling / "config" / "env").mkdir(parents=True)
    (sibling / "config" / "env" / "tracker.example.env").write_text("NOTES_REPO=example/notes\n", encoding="utf-8")
    assert cfg.workspace_root({"TEAM_WORKSPACE_ROOT": str(ws)}, sibling) == ws

    # Nested worktree with example-only config/env walks up to parent workspace with real tracker.env
    nested = ws / "worktrees" / "repo" / "topic"
    (nested / "config" / "env").mkdir(parents=True)
    (nested / "config" / "env" / "tracker.example.env").write_text("NOTES_REPO=example/notes\n", encoding="utf-8")
    assert cfg.workspace_root({}, nested) == ws

    # Explicit TRACKER_WORKSPACE_ROOT and WORKSPACE_ROOT win over *_WORKSPACE_ROOT
    override = tmp_path / "override"
    override.mkdir()
    assert cfg.workspace_root({"TEAM_WORKSPACE_ROOT": str(ws), "WORKSPACE_ROOT": str(override)}, ext) == override
    assert (
        cfg.workspace_root(
            {"TEAM_WORKSPACE_ROOT": str(ws), "WORKSPACE_ROOT": str(override), "TRACKER_WORKSPACE_ROOT": str(ext)},
            ext,
        )
        == ext
    )

    # Local real tracker.env wins over *_WORKSPACE_ROOT
    local_ws = tmp_path / "local-ws"
    (local_ws / "config" / "env").mkdir(parents=True)
    (local_ws / "config" / "env" / "tracker.env").write_text("NOTES_REPO=alice/local\n", encoding="utf-8")
    assert cfg.workspace_root({"TEAM_WORKSPACE_ROOT": str(ws)}, local_ws) == local_ws

    # Unrelated *_WORKSPACE_ROOT without config/env is ignored
    unrelated = tmp_path / "no-config"
    unrelated.mkdir()
    assert cfg.workspace_root({"OTHER_WORKSPACE_ROOT": str(unrelated)}, ext) is None

    # Prefixed workspace root also resolves links.env
    (ws / "config" / "env" / "links.env").write_text(
        "ONEDRIVE_URL=https://tenant-my.sharepoint.com/personal/alice_example_com\n",
        encoding="utf-8",
    )
    loaded_links = tr_links.load_link_config({"TEAM_WORKSPACE_ROOT": str(ws)}, ext)
    assert tr_links.url(r"Projects\Alpha\Doc.docx", loaded_links).endswith("/Documents/Projects/Alpha/Doc.docx?web=1")

    # When multiple *_WORKSPACE_ROOT vars exist, prefer the one containing real config files
    assert cfg.workspace_root({"ALPHA_WORKSPACE_ROOT": str(sibling), "ZETA_WORKSPACE_ROOT": str(ws)}, ext) == ws
