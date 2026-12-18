"""Tests for optional state-backed inbox, seen, baseline, and watch polling."""
from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from fake_gh import FakeGh
from project_tracker import board as brd
from project_tracker import cli as tr_cli
from project_tracker import config as cfg
from project_tracker import core as tr_core
from project_tracker import gh as tr_gh
from project_tracker.state import StateStore

MINE = "alice/notes"


@pytest.fixture
def gh():
    g = FakeGh(me="alice")
    g.add_repo(MINE)
    g.add_board(1, linked=[MINE])
    return g


def test_state_commands_require_state_file(gh):
    tracker = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1))
    with pytest.raises(tr_gh.TrackerError, match="TRACKER_STATE"):
        tracker.baseline()
    with pytest.raises(tr_gh.TrackerError, match="TRACKER_STATE"):
        tracker.mark_seen([1])
    with pytest.raises(tr_gh.TrackerError, match="TRACKER_STATE"):
        tracker.watch(max_polls=1)


def test_baseline_inbox_seen_and_state_transitions(gh, tmp_path: Path):
    state_file = tmp_path / "state.json"
    gh.add_issue(MINE, "First item", body="Details", status="Working")
    gh.add_comment(MINE, 1, "Agent: started work", created_at="2026-12-05T10:00:00Z")

    tracker = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1), state=StateStore(state_file))

    # Before baseline, unseen issue appears in inbox with active repo header
    first_inbox = tracker.inbox_text()
    assert first_inbox.splitlines()[0] == f"Repo: {MINE} (Board #1)"
    assert "#1  First item" in first_inbox and "new issue not yet seen" in first_inbox

    # Baseline marks everything seen -> inbox empty
    assert "Marked 1 items as seen." in tracker.baseline()
    assert tracker.inbox_text() == f"Repo: {MINE} (Board #1)\nThe inbox is empty."

    # Agent comment does NOT trigger inbox
    gh.add_comment(MINE, 1, "Agent: progress update", created_at="2026-12-05T11:00:00Z")
    assert tracker.inbox_text() == f"Repo: {MINE} (Board #1)\nThe inbox is empty."

    # User comment DOES trigger inbox
    gh.add_comment(MINE, 1, "Looks good, proceed with option B", created_at="2026-12-05T12:00:00Z")
    out = tracker.inbox_text()
    assert out.splitlines()[0] == f"Repo: {MINE} (Board #1)"
    assert "#1  First item  [Working]" in out and "Looks good, proceed with option B" in out

    # Marking seen clears it
    assert tracker.mark_seen([1]) == "Seen #1."
    assert tracker.inbox_text() == f"Repo: {MINE} (Board #1)\nThe inbox is empty."

    # Closing an issue in GitHub triggers state-change note
    gh.repos[MINE]["issues"][1]["state"] = "closed"
    out_closed = tracker.inbox_text()
    assert "(closed)" in out_closed


def test_watch_retries_transient_gh_errors_and_wakes_on_activity(gh, tmp_path: Path):
    state_file = tmp_path / "state.json"
    gh.add_issue(MINE, "Watched item", status="Needs Me")
    warnings: list[str] = []
    tracker = tr_core.Tracker(
        gh, MINE, brd.Board(gh, "alice", 1), state=StateStore(state_file), warn=warnings.append
    )
    tracker.baseline()

    real_api = gh.api
    poll_count = 0

    def flaky_api(method, path, payload=None, paginate=False):
        nonlocal poll_count
        if path.startswith(f"repos/{MINE}/issues?state=all"):
            poll_count += 1
            if poll_count == 1:
                raise tr_gh.GhError("temporary 502")
            if poll_count == 3:
                gh.add_comment(MINE, 1, "Approved, go ahead", created_at="2026-12-06T09:00:00Z")
        return real_api(method, path, payload, paginate)

    gh.api = flaky_api
    sleeps: list[float] = []
    out = tracker.watch(interval=15, sleep_fn=sleeps.append, max_polls=5)
    assert "Approved, go ahead" in out
    assert sleeps == [15, 15]
    assert any("temporary 502" in w for w in warnings)


def test_cli_state_and_watch_once(gh, tmp_path: Path, capsys):
    state_file = tmp_path / "state.json"
    gh.add_issue(MINE, "CLI watched", status="Inbox")
    env = {cfg.CONFIG_KEY: MINE, cfg.BOARD_KEY: "1", cfg.STATE_KEY: str(state_file)}
    with mock.patch.dict("os.environ", env, clear=True):
        assert tr_cli.main(["baseline"], gh=gh) == 0
        capsys.readouterr()
        assert tr_cli.main(["watch", "--once"], gh=gh) == 0
        assert capsys.readouterr().out == ""
        gh.add_comment(MINE, 1, "New instruction", created_at="2026-12-06T10:00:00Z")
        assert tr_cli.main(["watch", "--once"], gh=gh) == 0
        watch_out = capsys.readouterr().out
        assert watch_out.splitlines()[0] == f"Repo: {MINE} (Board #1)"
        assert "New instruction" in watch_out
        assert tr_cli.main(["seen", "1"], gh=gh) == 0
        assert "Seen #1." in capsys.readouterr().out


def test_watch_once_raises_gh_error_and_refreshes_board_cache_across_polls(gh, tmp_path: Path):
    state_file = tmp_path / "state.json"
    gh.add_issue(MINE, "Watched", status="Inbox")
    tracker = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1), state=StateStore(state_file))
    tracker.baseline()

    # On max_polls=1 (--once), GhError is raised directly instead of warning + returning empty
    real_api = gh.api
    gh.api = lambda *a, **kw: (_ for _ in ()).throw(tr_gh.GhError("503 down"))
    with pytest.raises(tr_gh.GhError, match="503 down"):
        tracker.watch(interval=10, max_polls=1)

    # Across polls, board status changes are picked up because _on_board is cleared each poll
    gh.api = real_api
    poll = 0

    def moving_sleep(_sec):
        nonlocal poll
        poll += 1
        if poll == 1:
            tracker._on_board = tracker._board_items()  # populate cache
            # Change board status to Working and add a user comment
            item = next(iter(gh.boards[1]["items"].values()))
            working_opt = next(oid for oid, name in gh.boards[1]["options"].items() if name == "Working")
            item["option"] = working_opt
            gh.add_comment(MINE, 1, "Moved on web", created_at="2026-12-06T12:00:00Z")

    out = tracker.watch(interval=5, sleep_fn=moving_sleep, max_polls=3)
    assert "[Working]" in out and "Moved on web" in out


def test_baseline_batches_state_write_into_single_save(gh, tmp_path: Path):
    for n in range(1, 5):
        gh.add_issue(MINE, f"Issue {n}", status="Inbox")
    store = StateStore(tmp_path / "state.json")
    saves = 0
    real_save = store.save

    def counting_save(data):
        nonlocal saves
        saves += 1
        return real_save(data)

    store.save = counting_save
    tracker = tr_core.Tracker(gh, MINE, brd.Board(gh, "alice", 1), state=store)
    assert tracker.baseline() == "Marked 4 items as seen."
    assert saves == 1
    assert set(store.load().keys()) == {"1", "2", "3", "4"}

