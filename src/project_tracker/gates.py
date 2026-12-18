"""Configurable readiness gates enforced before items enter review or approval-gated statuses."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .config import TrackerConfig
from .gh import TrackerError

ASK_RE = re.compile(r"^Ask: \S", re.MULTILINE)
ASK_LINE_RE = re.compile(r"^Ask: \S[^\n]*$", re.MULTILINE)
HEAD_RE = re.compile(r"^\s*#{1,6}\s*(.+?)\s*$")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[(?:\\.|[^\]\\\n])*\]\([^)\n]*\)")
Q_MARKER_RE = re.compile(r"(?<![A-Za-z0-9])Q\d+[a-z]?(?![A-Za-z0-9])")
LOCAL_PATH_RE = re.compile(
    r"(?<![\w/])[A-Za-z]:\\|(?<!\w)/(?:mnt|home|Users|tmp|var|opt)/|~[/\\]\w|(?<![\w./-])\.local[/\\]"
)
_FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})")


@dataclass
class GateResult:
    refusals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def strip_fences(text: str) -> str:
    """Return text with fenced code blocks removed."""
    out: list[str] = []
    fence: str | None = None
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        match = _FENCE.match(line)
        if fence is None and match:
            fence = match.group(1)
        elif fence is not None:
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
                and not line[match.end() :].strip()
            ):
                fence = None
        else:
            out.append(line)
    return "\n".join(out)


def _heading_pattern(headings: tuple[str, ...]) -> re.Pattern[str] | None:
    if not headings:
        return None
    parts = [re.escape(h.strip()) for h in headings if h.strip()]
    if not parts:
        return None
    return re.compile(r"^(?:" + "|".join(parts) + r")[ \t]*\n(.*?)(?=^#{1,6}\s|\Z)", re.S | re.M | re.I)


def extract_action_section(body: str, config: TrackerConfig) -> tuple[str | None, int]:
    """Return `(action_text, end_offset)` for a configured heading section, or `(None, 0)` if absent."""
    text = strip_fences(body)
    pat = _heading_pattern(config.gates.action_headings)
    if pat is not None:
        match = pat.search(text)
        if match:
            return match.group(1).strip(), match.end()
    return None, 0


def set_action_section(body: str, ask: str, config: TrackerConfig) -> str:
    """Update or prepend the action section (heading or `Ask:` line depending on config)."""
    body = (body or "").replace("\r\n", "\n")
    ask = ask.strip()
    if config.gates.action_mode == "ask_line":
        line = ask if ask.startswith("Ask: ") else f"Ask: {ask}"
        if ASK_LINE_RE.search(body):
            return ASK_LINE_RE.sub(lambda _: line, body, count=1).rstrip() + "\n"
        return (body.rstrip() + "\n\n" + line + "\n") if body.strip() else (line + "\n")

    heading = config.gates.action_headings[0] if config.gates.action_headings else "## Your action"
    section = f"{heading}\n\n{ask}\n\n"
    pat = _heading_pattern(config.gates.action_headings)
    if pat is not None and pat.search(body):
        return pat.sub(lambda _: section, body, count=1).rstrip() + "\n"
    return section + body.lstrip()


def _check_external_lint(path_str: str, cmd_template: tuple[str, ...]) -> tuple[list[str], list[str]]:
    path = Path(path_str)
    if not path.exists():
        return [f"deliverable not found: {path}"], []
    if not cmd_template:
        return [], []
    if any("{path}" in token for token in cmd_template):
        argv = [token.replace("{path}", str(path)) for token in cmd_template]
    else:
        argv = [*cmd_template, str(path)]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8")
    except FileNotFoundError:
        return [f"deliverable lint command not found: {argv[0]}"], []
    combined = (done.stdout or "").splitlines() + (done.stderr or "").splitlines()
    warns = [ln for ln in combined if ln.startswith("WARN")]
    if done.returncode != 0:
        blocks = [ln for ln in combined if ln.startswith("BLOCK")]
        if not blocks:
            detail = (done.stderr or done.stdout).strip() or f"exited {done.returncode}"
            blocks = [f"deliverable lint failed for {path}: {detail[:300]}"]
        return blocks, warns
    return [], warns


def check_parent_label_gate(
    target_status: str,
    labels: Iterable[str],
    issue_ref: str,
    config: TrackerConfig,
) -> None:
    """Refuse parent-labeled issues from entering review or approval-required statuses."""
    parent_label = config.labels.parent_label
    if not parent_label or not config.labels.block_parent_in_review:
        return
    guarded = {config.statuses.review_status, *config.statuses.approval_required_statuses}
    if target_status in guarded and any(lb.lower() == parent_label.lower() for lb in labels):
        raise TrackerError(
            f"{issue_ref} carries parent label {parent_label!r}; open a sub-issue with --parent for {target_status}."
        )


def check_approval_gate(target_status: str, approved: bool, config: TrackerConfig) -> None:
    """Refuse approval-required statuses unless `--approved` was passed."""
    if target_status in config.statuses.approval_required_statuses and not approved:
        raise TrackerError(
            f"Moving to {target_status} requires --approved (review and approve the item first)."
        )


def evaluate_review_gates(
    body: str,
    config: TrackerConfig,
    *,
    title: str = "",
    kind: str | None = None,
    allow_multi: bool = False,
    deliverables: Iterable[str] | None = None,
    verified: bool = False,
    field_values: dict[str, str | None] | None = None,
) -> GateResult:
    """Evaluate all configured readiness gates for entering `review_status`."""
    result = GateResult()
    gates = config.gates
    review = config.statuses.review_status
    text = strip_fences(body)

    # 1. Action requirement
    ask_matches = ASK_RE.findall(text)
    heading_text, heading_end = extract_action_section(body, config)
    has_heading = bool(heading_text)

    if gates.action_mode == "ask_line":
        if len(ask_matches) != 1:
            result.refusals.append(
                f'{review} takes exactly one ask. Put one line starting "Ask: " in the body '
                "(use `edit`), then set the status again."
            )
    elif gates.action_mode == "heading":
        if not has_heading:
            names = " or ".join(gates.action_headings)
            result.refusals.append(f"{review} requires a non-empty {names} section in the body.")
    elif gates.action_mode == "either":
        if len(ask_matches) != 1 and not has_heading:
            names = " or ".join(gates.action_headings)
            result.refusals.append(
                f'{review} requires either one line starting "Ask: " or a non-empty {names} section.'
            )

    # 2. Single question guard
    if gates.single_question and not allow_multi:
        if has_heading:
            action_blob = heading_text or ""
        elif ask_matches:
            action_blob = "\n".join(ln for ln in text.splitlines() if ASK_RE.match(ln))
        else:
            action_blob = text
        clean = URL_RE.sub("", action_blob)
        q_marks = clean.count("?")
        q_markers = set(Q_MARKER_RE.findall(clean))
        if q_marks > 1 or len(q_markers) >= 2:
            result.refusals.append(
                f"{review} ask has multiple questions ({q_marks} '?', {len(q_markers)} Q-markers); "
                "narrow to one decision or pass --allow-multi."
            )

    # 3. Opening heading checks
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    head_match = HEAD_RE.match(first_line)
    if head_match:
        heading_value = head_match.group(1)
        if any(
            re.match(rf"^{re.escape(blocked)}\b", heading_value, re.IGNORECASE)
            for blocked in gates.blocked_opening_headings
        ):
            result.refusals.append(
                f"the body opens on a {heading_value!r} heading; open with the action and move history below it."
            )
        elif any(
            re.match(rf"^{re.escape(warn_h)}\b", heading_value, re.IGNORECASE)
            for warn_h in gates.warn_opening_headings
        ):
            result.warnings.append(
                f"the body opens on a {heading_value!r} heading; put the action near the top."
            )

    # 4. Local paths check
    if gates.no_local_paths:
        top = text[:heading_end] if heading_end else "\n".join(text.splitlines()[:15])
        flat_top = URL_RE.sub(" ", MD_LINK_RE.sub(" ", top))
        flat_all = URL_RE.sub(" ", MD_LINK_RE.sub(" ", text))
        top_match = LOCAL_PATH_RE.search(flat_top)
        if top_match:
            result.refusals.append(
                f"the action points at a local path ({top_match.group(0)!r}); publish or link the file instead."
            )
        elif LOCAL_PATH_RE.search(flat_all):
            result.warnings.append("a local path appears in the body, which a reader on another device cannot open.")

    # 5. Evidence label check (e.g. "Rests on:")
    if gates.require_evidence_label:
        label_stem = gates.require_evidence_label.rstrip(":").strip()
        ev_re = re.compile(rf"^[ \t>*_-]*{re.escape(label_stem)}[*_ ]*:[*_\s]*[^\s#*_]", re.I | re.M)
        has_evidence = bool(ev_re.search(text))
        kinds_lower = {k.lower() for k in gates.require_evidence_for_kinds}
        applies = (not kinds_lower) or ((kind or "").lower() in kinds_lower)
        if applies and not has_evidence:
            result.refusals.append(
                f"items entering {review} require a line starting {gates.require_evidence_label!r} naming the supporting evidence."
            )
        elif not applies and not has_evidence and gates.warn_evidence_title_patterns:
            if any(re.search(pat, title or "", re.IGNORECASE) for pat in gates.warn_evidence_title_patterns):
                result.warnings.append(f"consider adding a {gates.require_evidence_label!r} line for this item.")

    # 6. External deliverable lint hook
    deliv_list = list(deliverables or ())
    if deliv_list:
        if gates.require_verified_flag and not verified:
            result.refusals.append(f"--deliverable requires --verified before moving to {review}.")
        else:
            for item in deliv_list:
                blocks, warns = _check_external_lint(item, gates.deliverable_lint_cmd)
                result.refusals.extend(blocks)
                result.warnings.extend(warns)

    # 7. Warn if configured fields are missing
    if field_values is not None:
        for fname in config.fields.warn_if_missing_in_review:
            fcfg = config.fields.get(fname)
            canonical = fcfg.name if fcfg else fname
            if not field_values.get(canonical):
                result.warnings.append(f"no {canonical} set on this item.")

    return result


def enforce_review_gates(
    body: str,
    config: TrackerConfig,
    *,
    title: str = "",
    kind: str | None = None,
    allow_multi: bool = False,
    deliverables: Iterable[str] | None = None,
    verified: bool = False,
    field_values: dict[str, str | None] | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Evaluate readiness gates, emit warnings via `warn`, and raise TrackerError on any refusal."""
    res = evaluate_review_gates(
        body,
        config,
        title=title,
        kind=kind,
        allow_multi=allow_multi,
        deliverables=deliverables,
        verified=verified,
        field_values=field_values,
    )
    if warn:
        for msg in res.warnings:
            warn(msg)
    if res.refusals:
        raise TrackerError("; ".join(res.refusals))
