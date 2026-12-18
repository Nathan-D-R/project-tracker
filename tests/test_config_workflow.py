"""Tests for optional tracker.toml workflows: custom statuses, approval gate, custom fields, labels, sub-issues."""
from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from fake_gh import FakeGh
from project_tracker import cli as tr_cli
from project_tracker import config as cfg
from project_tracker import gh as tr_gh
from project_tracker import setup_cmd

MINE = "alice/notes"

SIX_COL_TOML = """
[tracker]
repo = "alice/notes"
board = 1

[statuses]
order = ["Needs You", "Scheduled", "Active", "Queued", "Later", "Done"]
list_order = ["Needs You", "Scheduled", "Active", "Queued", "Later"]
inbox_status = "Queued"
review_status = "Needs You"
done_status = "Done"
later_status = "Later"
approval_required_statuses = ["Scheduled"]

[statuses.aliases]
"Needs you" = "Needs You"
"Ready to send" = "Scheduled"

[labels]
allowed = ["Admin", "Research", "Operations"]
required = false
parent_label = "Project"
block_parent_in_review = true

[fields]
group_by_field = "Size"
warn_if_missing_in_review = ["Size"]

[[fields.custom]]
name = "Size"
type = "single_select"
options = ["Quick", "Sit-down", "Deep dive"]

[[fields.custom]]
name = "Kind"
type = "single_select"
options = ["send", "do", "decide", "ask"]

[[fields.custom]]
name = "Due"
board_names = ["Due", "Due date"]
type = "date"

[gates]
action_mode = "heading"
action_headings = ["## Your action", "## Needs you"]
single_question = true
"""


@pytest.fixture
def env_and_gh(tmp_path: Path):
    toml_path = tmp_path / "tracker.toml"
    toml_path.write_text(SIX_COL_TOML, encoding="utf-8")

    gh = FakeGh(me="alice")
    gh.add_repo(MINE)
    gh.add_board(
        1,
        linked=[MINE],
        options=("Needs You", "Scheduled", "Active", "Queued", "Later", "Done"),
        extra_fields=[
            {"name": "Size", "type": "single_select", "options": ["Quick", "Sit-down", "Deep dive"]},
            {"name": "Kind", "type": "single_select", "options": ["send", "do", "decide", "ask"]},
            {"name": "Due date", "type": "date"},
        ],
    )
    return {"TRACKER_CONFIG": str(toml_path)}, gh, toml_path


def run_cli(gh, env, *argv):
    with mock.patch.dict("os.environ", env, clear=True):
        return tr_cli.main(list(argv), gh=gh)


def test_toml_discovery_via_env_workspace_and_notes_dir(tmp_path: Path):
    # 1. Workspace config/env/tracker.toml
    ws = tmp_path / "ws"
    (ws / "config" / "env").mkdir(parents=True)
    (ws / "config" / "env" / "tracker.toml").write_text('[tracker]\nrepo = "alice/ws"\nboard = 2\n', encoding="utf-8")
    loaded = cfg.load_tracker_config({"TRACKER_WORKSPACE_ROOT": str(ws)})
    assert loaded.repo == "alice/ws" and loaded.board == 2

    # 2. NOTES_DIR/.tracker.toml
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / ".tracker.toml").write_text('[tracker]\nrepo = "alice/from-notes"\nboard = 3\n', encoding="utf-8")
    loaded2 = cfg.load_tracker_config({"NOTES_DIR": str(notes)}, start=tmp_path)
    assert loaded2.repo == "alice/from-notes" and loaded2.board == 3

    # 3. TRACKER_CONFIG missing file fails clearly
    with pytest.raises(tr_gh.TrackerError, match="does not exist"):
        cfg.load_tracker_config({"TRACKER_CONFIG": str(tmp_path / "missing.toml")})


def test_custom_statuses_aliases_and_approval_gate(env_and_gh, capsys):
    env, gh, _ = env_and_gh
    # Alias "Needs you" -> "Needs You"
    assert run_cli(
        gh, env, "new", "--title", "Review draft", "--status", "Needs you",
        "--size", "Quick", "--kind", "decide", "--body", "## Your action\n\nApprove draft A?",
    ) == 0
    assert gh.status_of(MINE, 1) == "Needs You"

    # Approval gate refuses without --approved
    assert run_cli(gh, env, "status", "1", "Scheduled") == 1
    assert "requires --approved" in capsys.readouterr().err
    assert gh.status_of(MINE, 1) == "Needs You"

    # Succeeds with --approved (also testing alias "Ready to send")
    assert run_cli(gh, env, "status", "1", "Ready to send", "--approved") == 0
    assert gh.status_of(MINE, 1) == "Scheduled"


def test_custom_fields_due_command_and_group_by_field(env_and_gh, capsys):
    env, gh, _ = env_and_gh
    assert run_cli(
        gh, env, "new", "--title", "Deep work", "--status", "Needs You",
        "--field", "Size=Deep dive", "--kind", "do", "--due", "2026-12-20",
        "--body", "## Your action\n\nReview the full spec.",
    ) == 0
    assert run_cli(
        gh, env, "new", "--title", "Quick check", "--status", "Needs You",
        "--size", "Quick", "--kind", "ask",
        "--body", "## Your action\n\nConfirm date?",
    ) == 0
    assert run_cli(
        gh, env, "new", "--title", "Unsized check", "--status", "Needs You",
        "--kind", "decide",
        "--body", "## Your action\n\nPick option 1 or 2?",
    ) == 0
    err = capsys.readouterr().err
    assert "WARN: no Size set on this item." in err

    assert gh.field_value_of(MINE, 1, "Size") == "Deep dive"
    assert gh.field_value_of(MINE, 1, "Due date") == "2026-12-20"

    # due command updates and clears
    assert run_cli(gh, env, "due", "2", "2026-12-22") == 0
    assert gh.field_value_of(MINE, 2, "Due date") == "2026-12-22"
    assert run_cli(gh, env, "due", "2", "none") == 0
    assert gh.field_value_of(MINE, 2, "Due date") is None
    assert run_cli(gh, env, "due", "2", "not-a-date") == 1
    capsys.readouterr()

    # list --status groups by Size in configured option order, Unset last, with active repo header
    assert run_cli(gh, env, "list", "--status", "Needs You") == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == f"Repo: {MINE} (Board #1)"
    assert out.index("== Quick (1) ==") < out.index("== Deep dive (1) ==") < out.index("== Unset (1) ==")
    assert "Quick check" in out and "Deep work" in out and "Unsized check" in out

    # Empty grouped status view still includes the active repo header
    assert run_cli(gh, env, "list", "--status", "Scheduled") == 0
    empty_out = capsys.readouterr().out.strip()
    assert empty_out == f"Repo: {MINE} (Board #1)\nScheduled (0)"


def test_labels_parent_project_native_sub_issues_and_filters(env_and_gh, capsys):
    env, gh, _ = env_and_gh
    # Invalid label refused
    assert run_cli(gh, env, "new", "--title", "Bad label", "--label", "Unknown", "--body", "text") == 1
    assert "not allowed" in capsys.readouterr().err

    # Parent project cannot start in Needs You
    assert run_cli(
        gh, env, "new", "--title", "Big initiative", "--project", "--label", "Research",
        "--status", "Needs You", "--body", "## Your action\n\nReview?",
    ) == 1
    assert "parent label 'Project'" in capsys.readouterr().err

    # Create parent in Active
    assert run_cli(
        gh, env, "new", "--title", "Big initiative", "--project", "--label", "Research",
        "--status", "Active", "--body", "Tracking overall milestone.",
    ) == 0
    # Create child with --parent 1
    assert run_cli(
        gh, env, "new", "--title", "First deliverable", "--parent", "1", "--label", "Research",
        "--status", "Active", "--body", "Drafting part 1.",
    ) == 0
    # Create standalone issue then link it via `link`
    assert run_cli(
        gh, env, "new", "--title", "Second deliverable", "--label", "Admin",
        "--status", "Queued", "--body", "Drafting part 2.",
    ) == 0
    assert run_cli(gh, env, "link", "1", "3") == 0
    capsys.readouterr()

    # show parent displays Sub-issues; show child displays Parent: #1
    assert run_cli(gh, env, "show", "1") == 0
    parent_out = capsys.readouterr().out
    assert "Sub-issues:" in parent_out and "#2  [open]  First deliverable" in parent_out and "#3" in parent_out

    assert run_cli(gh, env, "show", "2") == 0
    child_out = capsys.readouterr().out
    assert "Parent: #1" in child_out and "Labels: Research" in child_out

    # --parents and --tasks and --label filters
    assert run_cli(gh, env, "list", "--parents") == 0
    out_p = capsys.readouterr().out
    assert "Big initiative" in out_p and "First deliverable" not in out_p

    assert run_cli(gh, env, "list", "--tasks", "--label", "Research") == 0
    out_t = capsys.readouterr().out
    assert "First deliverable" in out_t and "Big initiative" not in out_t and "Second deliverable" not in out_t

    # Cannot combine --project and --parent
    assert run_cli(gh, env, "new", "--title", "Both", "--project", "--parent", "1", "--body", "x") == 1
    assert "both --project and --parent" in capsys.readouterr().err


def test_reply_ask_later_and_close_with_message(env_and_gh, capsys):
    env, gh, _ = env_and_gh
    assert run_cli(gh, env, "new", "--title", "Draft report", "--status", "Active", "--body", "Working notes.") == 0
    assert run_cli(
        gh, env, "reply", "1", "Finished the draft.", "--ask", "Ready to publish?", "--size", "Quick",
    ) == 0
    assert gh.status_of(MINE, 1) == "Needs You"
    assert gh.field_value_of(MINE, 1, "Size") == "Quick"
    assert "## Your action\n\nReady to publish?" in gh.repos[MINE]["issues"][1]["body"]
    assert gh.repos[MINE]["comments"][1][-1]["body"] == "Agent: Finished the draft."

    assert run_cli(gh, env, "later", "1", "Revisit after quarter close") == 0
    assert gh.status_of(MINE, 1) == "Later"
    assert gh.repos[MINE]["comments"][1][-1]["body"] == "Agent: Later: Revisit after quarter close"

    assert run_cli(gh, env, "close", "1", "Published final report") == 0
    assert gh.status_of(MINE, 1) == "Done"
    assert gh.repos[MINE]["issues"][1]["state"] == "closed"
    assert gh.repos[MINE]["comments"][1][-1]["body"] == "Agent: Done: Published final report"


def test_setup_uses_custom_statuses_from_toml(tmp_path: Path):
    toml_path = tmp_path / "tracker.toml"
    toml_path.write_text(SIX_COL_TOML, encoding="utf-8")
    loaded = cfg.load_tracker_config({}, toml_path=toml_path)
    gh = FakeGh(me="alice")
    (tmp_path / "config" / "env").mkdir(parents=True)
    setup_cmd.setup(gh, None, False, {"TRACKER_WORKSPACE_ROOT": str(tmp_path)}, config=loaded)
    assert list(gh.boards[1]["options"].values()) == ["Needs You", "Scheduled", "Active", "Queued", "Later", "Done"]


def test_custom_field_canonicalization_for_case_and_board_name_aliases(env_and_gh, capsys):
    env, gh, toml_path = env_and_gh
    # Add evidence gate for kind=send to verify canonicalized --field kind=send triggers it
    toml_path.write_text(
        SIX_COL_TOML + '\nrequire_evidence_label = "Rests on:"\nrequire_evidence_for_kinds = ["send"]\n',
        encoding="utf-8",
    )
    # Lowercase --field size=Quick should NOT emit "no Size set" warning, and board alias "Due date" maps to Due
    assert run_cli(
        gh, env, "new", "--title", "Alias test", "--status", "Needs You",
        "--field", "size=Quick", "--field", "Due date=2026-12-30", "--field", "kind=do",
        "--body", "## Your action\n\nConfirm schedule?",
    ) == 0
    err = capsys.readouterr().err
    assert "no Size set" not in err
    assert gh.field_value_of(MINE, 1, "Size") == "Quick"
    assert gh.field_value_of(MINE, 1, "Due date") == "2026-12-30"

    # Lowercase --field kind=send triggers require_evidence_for_kinds
    assert run_cli(
        gh, env, "new", "--title", "Send without evidence", "--status", "Needs You",
        "--field", "size=Quick", "--field", "kind=send",
        "--body", "## Your action\n\nSend note?",
    ) == 1
    assert "Rests on:" in capsys.readouterr().err


def test_new_with_invalid_or_pr_parent_leaves_no_orphaned_issue(env_and_gh, capsys):
    env, gh, _ = env_and_gh
    gh.add_issue(MINE, "Some PR", pull=True)  # #1 is a PR

    # Non-existent parent #999
    assert run_cli(gh, env, "new", "--title", "Child A", "--parent", "999", "--body", "Details") == 1
    assert "no item #999" in capsys.readouterr().err
    assert set(gh.repos[MINE]["issues"].keys()) == {1}

    # PR parent #1
    assert run_cli(gh, env, "new", "--title", "Child B", "--parent", "1", "--body", "Details") == 1
    assert "pull request" in capsys.readouterr().err
    assert set(gh.repos[MINE]["issues"].keys()) == {1}

