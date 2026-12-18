"""Tests for configurable readiness gates."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from project_tracker.config import GateConfig, LabelConfig, StatusConfig, TrackerConfig
from project_tracker.gates import (
    check_approval_gate,
    check_parent_label_gate,
    enforce_review_gates,
    evaluate_review_gates,
)
from project_tracker.gh import TrackerError


def _cfg(**gate_kw) -> TrackerConfig:
    return TrackerConfig(
        statuses=StatusConfig(
            order=("Needs You", "Scheduled", "Active", "Done"),
            review_status="Needs You",
            done_status="Done",
            inbox_status="Active",
            approval_required_statuses=("Scheduled",),
        ),
        labels=LabelConfig(parent_label="Project", block_parent_in_review=True),
        gates=GateConfig(**gate_kw),
    )


def test_action_modes_ask_line_heading_either_and_none():
    # ask_line
    c_ask = _cfg(action_mode="ask_line")
    assert evaluate_review_gates("Context.\nAsk: ship it?", c_ask).refusals == []
    assert evaluate_review_gates("```\nAsk: inside fence\n```", c_ask).refusals

    # heading
    c_head = _cfg(action_mode="heading", action_headings=("## Your action", "## Needs you"))
    assert evaluate_review_gates("## Your action\n\nReview the memo.", c_head).refusals == []
    assert evaluate_review_gates("## Needs you\n\nPick A or B.", c_head).refusals == []
    assert evaluate_review_gates("## Background\n\nNo action here.", c_head).refusals

    # either
    c_either = _cfg(action_mode="either")
    assert evaluate_review_gates("Ask: approve?", c_either).refusals == []
    assert evaluate_review_gates("## Your action\n\nApprove?", c_either).refusals == []
    assert evaluate_review_gates("Just notes.", c_either).refusals

    # none
    c_none = _cfg(action_mode="none")
    assert evaluate_review_gates("Just notes.", c_none).refusals == []


def test_single_question_guard_and_allow_multi_override():
    c = _cfg(action_mode="heading", single_question=True)
    # Single question + URL with query string is allowed
    ok_body = "## Your action\n\nApprove https://cloud.example.com/doc?id=1&web=1 now?"
    assert evaluate_review_gates(ok_body, c).refusals == []

    # Two question marks refused unless allow_multi
    multi_q = "## Your action\n\nApprove A? Also approve B?"
    assert evaluate_review_gates(multi_q, c).refusals
    assert evaluate_review_gates(multi_q, c, allow_multi=True).refusals == []

    # Two Q-markers refused unless allow_multi
    multi_markers = "## Your action\n\nQ1: pick color.\nQ2: pick size."
    assert evaluate_review_gates(multi_markers, c).refusals
    assert evaluate_review_gates(multi_markers, c, allow_multi=True).refusals == []

    # Uppercase-prefixed tokens like FQ1/FQ2 or Q1A do not trigger Q-marker refusal
    fiscal = "## Your action\n\nCompare FQ1 and FQ2 numbers."
    assert evaluate_review_gates(fiscal, c).refusals == []


def test_blocked_and_warn_opening_headings():
    c = _cfg(
        action_mode="heading",
        blocked_opening_headings=("Current state", "History", "Timeline"),
        warn_opening_headings=("Background", "Summary"),
    )
    res_block = evaluate_review_gates("## History\n\nOld.\n\n## Your action\n\nApprove?", c)
    assert any("History" in r for r in res_block.refusals)

    res_warn = evaluate_review_gates("## Background\n\nContext.\n\n## Your action\n\nApprove?", c)
    assert res_warn.refusals == []
    assert any("Background" in w for w in res_warn.warnings)


def test_no_local_paths_refuses_in_action_and_warns_in_body():
    c = _cfg(action_mode="heading", no_local_paths=True)
    bad_top = "## Your action\n\nOpen C:\\Users\\alice\\draft.docx and review."
    res_top = evaluate_review_gates(bad_top, c)
    assert any("local path" in r for r in res_top.refusals)

    warn_lower = "## Your action\n\nReview [draft](https://cloud.example.com/draft).\n\n## Notes\n\nCopied from /home/alice/work."
    res_lower = evaluate_review_gates(warn_lower, c)
    assert res_lower.refusals == []
    assert any("local path" in w for w in res_lower.warnings)

    # Fenced code block ignored
    fenced = "## Your action\n\nReview.\n\n```\n/home/alice/code\n```"
    assert evaluate_review_gates(fenced, c).refusals == []
    assert evaluate_review_gates(fenced, c).warnings == []


def test_require_evidence_label_for_kinds_and_title_warnings():
    c = _cfg(
        action_mode="heading",
        require_evidence_label="Rests on:",
        require_evidence_for_kinds=("send",),
        warn_evidence_title_patterns=(r"\breferral\b",),
    )
    body = "## Your action\n\nSend the summary."
    assert evaluate_review_gates(body, c, kind="send").refusals
    assert evaluate_review_gates(body + "\n\n**Rests on:** Q4 ledger check.", c, kind="send").refusals == []

    # Non-send kind skips refusal, warns if title matches pattern
    res_other = evaluate_review_gates(body, c, kind="do", title="Draft referral memo")
    assert res_other.refusals == []
    assert any("Rests on:" in w for w in res_other.warnings)


def test_external_deliverable_lint_cmd_and_verified_flag(tmp_path: Path):
    script = tmp_path / "lint.py"
    script.write_text(
        "import sys\n"
        "p = sys.argv[1]\n"
        "text = open(p, encoding='utf-8').read()\n"
        "if 'WARN_ME' in text:\n"
        "    print('WARN: check heading style')\n"
        "if 'BAD_SECRET' in text:\n"
        "    print('BLOCK: leaked token')\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    good_file = tmp_path / "good.txt"
    good_file.write_text("Clean output\nWARN_ME\n", encoding="utf-8")
    bad_file = tmp_path / "bad.txt"
    bad_file.write_text("BAD_SECRET\n", encoding="utf-8")

    c = _cfg(
        action_mode="none",
        deliverable_lint_cmd=(sys.executable, str(script), "{path}"),
        require_verified_flag=True,
    )

    # Missing --verified refuses
    res_unverified = evaluate_review_gates("ok", c, deliverables=[str(good_file)], verified=False)
    assert any("--verified" in r for r in res_unverified.refusals)

    # Passing file succeeds and collects WARN
    warns: list[str] = []
    enforce_review_gates("ok", c, deliverables=[str(good_file)], verified=True, warn=warns.append)
    assert any("check heading style" in w for w in warns)

    # Failing file refuses with BLOCK
    with pytest.raises(TrackerError, match="leaked token"):
        enforce_review_gates("ok", c, deliverables=[str(bad_file)], verified=True)

    # Missing file refuses
    with pytest.raises(TrackerError, match="deliverable not found"):
        enforce_review_gates("ok", c, deliverables=[str(tmp_path / "nope.txt")], verified=True)


def test_parent_label_and_approval_gates():
    c = _cfg()
    with pytest.raises(TrackerError, match="parent label"):
        check_parent_label_gate("Needs You", ["Research", "Project"], "#1", c)
    with pytest.raises(TrackerError, match="parent label"):
        check_parent_label_gate("Scheduled", ["Project"], "#1", c)
    check_parent_label_gate("Active", ["Project"], "#1", c)

    with pytest.raises(TrackerError, match="--approved"):
        check_approval_gate("Scheduled", False, c)
    check_approval_gate("Scheduled", True, c)
