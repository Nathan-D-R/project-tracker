"""Configuration loading for project-tracker (zero-config defaults + tracker.env + optional tracker.toml)."""
from __future__ import annotations

import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .gh import TrackerError
from .links import LinkConfig, load_link_config

DEFAULT_STATUSES = ("Inbox", "Working", "Needs Me", "Waiting", "Done")
DEFAULT_STATUS_COLORS = {
    "Inbox": "GRAY",
    "Working": "BLUE",
    "Needs Me": "RED",
    "Waiting": "YELLOW",
    "Done": "GREEN",
}
DEFAULT_STATUS_NOTES = {
    "Inbox": "New and not picked up yet",
    "Working": "Someone is working on it",
    "Needs Me": "Waiting for the owner to act",
    "Waiting": "Waiting on someone else",
    "Done": "Finished",
}

STATUS_FIELD = "Status"
BOARD_TITLE = "Tracker"
VIEW_NAME = "Board"
CONFIG_KEY = "NOTES_REPO"
BOARD_KEY = "NOTES_BOARD"
DIR_KEY = "NOTES_DIR"
MAP_KEY = "NOTES_STATUS_MAP"
STATE_KEY = "TRACKER_STATE"
TOML_ENV_KEY = "TRACKER_CONFIG"

CONFIG_FILE = Path("config") / "env" / "tracker.env"
TOML_WORKSPACE_FILE = Path("config") / "env" / "tracker.toml"
REPO_NAME = "notes"
REPO_DESCRIPTION = "Personal working notes and work tracker"
NOTES_BRANCH = "notes"
MIGRATE_LIMIT = 50


def status_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def parse_status_map(text: str | None) -> dict[str, str]:
    """Parse `Inbox=Backlog|Done=Shipped` as `{status: option}`."""
    pairs = (part.partition("=") for part in (text or "").split("|"))
    return {status.strip(): option.strip() for status, eq, option in pairs if eq and option.strip()}


def workspace_root(env: Mapping[str, str] | None = None, start: Path | None = None) -> Path | None:
    """Workspace root: TRACKER_WORKSPACE_ROOT / WORKSPACE_ROOT, else nearest parent containing `config/env`."""
    env = os.environ if env is None else env
    for key in ("TRACKER_WORKSPACE_ROOT", "WORKSPACE_ROOT"):
        if env.get(key):
            return Path(env[key])
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / "config" / "env").is_dir():
            return folder
    return None


def config_path(env: Mapping[str, str] | None = None, start: Path | None = None) -> Path | None:
    root = workspace_root(env, start)
    return root / CONFIG_FILE if root else None


def read_config_value(path: Path | None, key: str) -> str | None:
    if not path or not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, eq, value = line.partition("=")
        if eq and name.strip() == key and value.strip():
            return value.strip().strip("\"'")
    return None


def config_value(key: str, env: Mapping[str, str] | None = None, start: Path | None = None) -> str | None:
    """Read a config value: environment wins over `config/env/tracker.env`."""
    env = os.environ if env is None else env
    return env.get(key) or read_config_value(config_path(env, start), key)


def write_config(path: Path, values: dict[str, str]) -> None:
    """Write key=value lines and drop keys whose value is empty, keeping unrelated lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
    lines = [ln for ln in lines if ln.partition("=")[0].strip() not in values]
    lines += [f"{key}={value}" for key, value in values.items() if value]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def validate_repo(repo: str) -> str:
    if not re.fullmatch(r"(?!\.\.?/)[\w.-]+/(?!\.\.?$)[\w.-]+", repo):
        raise TrackerError(f"{CONFIG_KEY} must look like owner/{REPO_NAME}, not {repo!r}.")
    return repo


def configured_repo(env: Mapping[str, str] | None = None, start: Path | None = None) -> str:
    """Return the configured repository or raise TrackerError when the tracker is off."""
    repo = config_value(CONFIG_KEY, env, start)
    if not repo:
        raise TrackerError(
            f"The tracker is off: no {CONFIG_KEY} line was found. "
            "Run `project-tracker setup` to turn it on."
        )
    return validate_repo(repo)


@dataclass(frozen=True)
class StatusConfig:
    order: tuple[str, ...] = DEFAULT_STATUSES
    list_order: tuple[str, ...] = ("Needs Me", "Inbox", "Working", "Waiting")
    inbox_status: str = "Inbox"
    review_status: str = "Needs Me"
    done_status: str = "Done"
    later_status: str = "Waiting"
    approval_required_statuses: tuple[str, ...] = ()
    aliases: dict[str, str] = field(default_factory=dict)
    colors: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_STATUS_COLORS))
    descriptions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_STATUS_NOTES))

    def normalize(self, text: str) -> str:
        key = status_key(text)
        for alias, target in self.aliases.items():
            if status_key(alias) == key:
                text = target
                key = status_key(target)
                break
        for status in self.order:
            if status_key(status) == key:
                return status
        raise TrackerError(f"Status must be one of: {', '.join(self.order)}.")


@dataclass(frozen=True)
class BoardFieldConfig:
    name: str
    field_type: str = "single_select"  # "single_select" | "date"
    board_names: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    required_on_new: bool = False

    def match_names(self) -> tuple[str, ...]:
        return self.board_names if self.board_names else (self.name,)

    def key(self) -> str:
        return status_key(self.name)


@dataclass(frozen=True)
class FieldsConfig:
    custom: tuple[BoardFieldConfig, ...] = ()
    group_by_field: str | None = None
    warn_if_missing_in_review: tuple[str, ...] = ()

    def get(self, name: str) -> BoardFieldConfig | None:
        want = status_key(name)
        for item in self.custom:
            if item.key() == want or any(status_key(bn) == want for bn in item.match_names()):
                return item
        return None


@dataclass(frozen=True)
class LabelConfig:
    allowed: tuple[str, ...] = ()
    required: bool = False
    parent_label: str | None = None
    block_parent_in_review: bool = True


@dataclass(frozen=True)
class GateConfig:
    action_mode: str = "ask_line"  # "ask_line" | "heading" | "either" | "none"
    action_headings: tuple[str, ...] = ("## Your action", "## Needs you")
    single_question: bool = False
    blocked_opening_headings: tuple[str, ...] = ()
    warn_opening_headings: tuple[str, ...] = ()
    no_local_paths: bool = False
    require_evidence_label: str = ""
    require_evidence_for_kinds: tuple[str, ...] = ()
    warn_evidence_title_patterns: tuple[str, ...] = ()
    deliverable_lint_cmd: tuple[str, ...] = ()
    require_verified_flag: bool = True


@dataclass(frozen=True)
class TrackerConfig:
    repo: str | None = None
    board: int | None = None
    notes_dir: Path | None = None
    status_map: dict[str, str] = field(default_factory=dict)
    state_path: Path | None = None
    agent_prefix: str = "Agent:"
    timezone: str = "America/New_York"
    require_ascii: bool = True
    notes_branch: str = NOTES_BRANCH
    statuses: StatusConfig = field(default_factory=StatusConfig)
    fields: FieldsConfig = field(default_factory=FieldsConfig)
    labels: LabelConfig = field(default_factory=LabelConfig)
    gates: GateConfig = field(default_factory=GateConfig)
    links: LinkConfig = field(default_factory=LinkConfig)
    config_source: Path | None = None


def find_toml_config(env: Mapping[str, str] | None = None, start: Path | None = None) -> Path | None:
    """Locate optional `tracker.toml` via TRACKER_CONFIG, config/env/tracker.toml, NOTES_DIR/.tracker.toml, or ./.tracker.toml."""
    env = os.environ if env is None else env
    explicit = env.get(TOML_ENV_KEY)
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise TrackerError(f"{TOML_ENV_KEY} points to {path}, which does not exist.")
        return path
    root = workspace_root(env, start)
    if root and (root / TOML_WORKSPACE_FILE).is_file():
        return root / TOML_WORKSPACE_FILE
    notes_dir = config_value(DIR_KEY, env, start)
    if notes_dir:
        candidate = Path(notes_dir).expanduser() / ".tracker.toml"
        if candidate.is_file():
            return candidate
    local = (start or Path.cwd()).resolve() / ".tracker.toml"
    if local.is_file():
        return local
    return None


def _parse_lint_cmd(raw) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        return tuple(shlex.split(raw))
    if isinstance(raw, list):
        return tuple(str(x) for x in raw if str(x))
    raise TrackerError("gates.deliverable_lint_cmd must be a list of strings or a command string.")


def _build_statuses(raw: dict) -> StatusConfig:
    if not raw:
        return StatusConfig()
    order = tuple(str(s) for s in raw.get("order") or DEFAULT_STATUSES)
    if not order:
        raise TrackerError("statuses.order cannot be empty.")
    done_status = str(raw.get("done_status") or ("Done" if "Done" in order else order[-1]))
    review_status = str(raw.get("review_status") or ("Needs Me" if "Needs Me" in order else order[0]))
    inbox_status = str(raw.get("inbox_status") or ("Inbox" if "Inbox" in order else order[0]))
    later_default = "Later" if "Later" in order else ("Waiting" if "Waiting" in order else order[-1])
    later_status = str(raw.get("later_status") or later_default)

    if raw.get("list_order"):
        list_order = tuple(str(s) for s in raw["list_order"])
    else:
        ordered = []
        for candidate in (review_status, inbox_status, *order):
            if candidate != done_status and candidate in order and candidate not in ordered:
                ordered.append(candidate)
        list_order = tuple(ordered)

    aliases = {str(k): str(v) for k, v in (raw.get("aliases") or {}).items()}
    approval_required = tuple(str(s) for s in raw.get("approval_required_statuses") or ())
    colors = dict(DEFAULT_STATUS_COLORS)
    colors.update({str(k): str(v) for k, v in (raw.get("colors") or {}).items()})
    descriptions = dict(DEFAULT_STATUS_NOTES)
    descriptions.update({str(k): str(v) for k, v in (raw.get("descriptions") or {}).items()})

    return StatusConfig(
        order=order,
        list_order=list_order,
        inbox_status=inbox_status,
        review_status=review_status,
        done_status=done_status,
        later_status=later_status,
        approval_required_statuses=approval_required,
        aliases=aliases,
        colors=colors,
        descriptions=descriptions,
    )


def _build_fields(raw: dict) -> FieldsConfig:
    if not raw:
        return FieldsConfig()
    custom: list[BoardFieldConfig] = []
    for item in raw.get("custom") or ():
        name = str(item.get("name") or "").strip()
        if not name:
            raise TrackerError("Each [[fields.custom]] entry needs a `name`.")
        ftype = str(item.get("type") or "single_select").strip().lower()
        if ftype not in ("single_select", "date"):
            raise TrackerError(f"Custom field {name!r}: type must be 'single_select' or 'date', not {ftype!r}.")
        custom.append(
            BoardFieldConfig(
                name=name,
                field_type=ftype,
                board_names=tuple(str(n) for n in item.get("board_names") or ()),
                options=tuple(str(o) for o in item.get("options") or ()),
                required_on_new=bool(item.get("required_on_new", False)),
            )
        )
    group_by = str(raw["group_by_field"]).strip() if raw.get("group_by_field") else None
    warn_missing = tuple(str(x) for x in raw.get("warn_if_missing_in_review") or ())
    return FieldsConfig(custom=tuple(custom), group_by_field=group_by, warn_if_missing_in_review=warn_missing)


def _build_labels(raw: dict) -> LabelConfig:
    if not raw:
        return LabelConfig()
    parent = str(raw["parent_label"]).strip() if raw.get("parent_label") else None
    return LabelConfig(
        allowed=tuple(str(x) for x in raw.get("allowed") or ()),
        required=bool(raw.get("required", False)),
        parent_label=parent,
        block_parent_in_review=bool(raw.get("block_parent_in_review", True)),
    )


def _build_gates(raw: dict) -> GateConfig:
    if not raw:
        return GateConfig()
    mode = str(raw.get("action_mode") or "ask_line").strip().lower()
    if mode not in ("ask_line", "heading", "either", "none"):
        raise TrackerError(f"gates.action_mode must be ask_line, heading, either, or none (got {mode!r}).")
    return GateConfig(
        action_mode=mode,
        action_headings=tuple(str(h) for h in raw.get("action_headings") or ("## Your action", "## Needs you")),
        single_question=bool(raw.get("single_question", False)),
        blocked_opening_headings=tuple(str(h) for h in raw.get("blocked_opening_headings") or ()),
        warn_opening_headings=tuple(str(h) for h in raw.get("warn_opening_headings") or ()),
        no_local_paths=bool(raw.get("no_local_paths", False)),
        require_evidence_label=str(raw.get("require_evidence_label") or "").strip(),
        require_evidence_for_kinds=tuple(str(k) for k in raw.get("require_evidence_for_kinds") or ()),
        warn_evidence_title_patterns=tuple(str(p) for p in raw.get("warn_evidence_title_patterns") or ()),
        deliverable_lint_cmd=_parse_lint_cmd(raw.get("deliverable_lint_cmd")),
        require_verified_flag=bool(raw.get("require_verified_flag", True)),
    )


def load_tracker_config(
    env: Mapping[str, str] | None = None,
    start: Path | None = None,
    toml_path: Path | None = None,
) -> TrackerConfig:
    """Load complete TrackerConfig merging defaults, optional tracker.toml, tracker.env, and env vars."""
    env = os.environ if env is None else env
    source = toml_path if toml_path is not None else find_toml_config(env, start)
    data: dict = {}
    if source is not None:
        try:
            with open(source, "rb") as handle:
                data = tomllib.load(handle)
        except OSError as exc:
            raise TrackerError(f"Cannot read config file {source}: {exc.strerror or exc}") from None
        except tomllib.TOMLDecodeError as exc:
            raise TrackerError(f"Invalid TOML in {source}: {exc}") from None

    tsec = data.get("tracker") or {}
    repo_raw = config_value(CONFIG_KEY, env, start) or (str(tsec["repo"]) if tsec.get("repo") else None)
    repo = validate_repo(repo_raw) if repo_raw else None

    board_raw = config_value(BOARD_KEY, env, start)
    if board_raw is None and tsec.get("board") is not None:
        board_raw = str(tsec["board"])
    board: int | None = None
    if board_raw is not None:
        if not str(board_raw).isdigit():
            raise TrackerError(f"Board number must be a positive integer, not {board_raw!r}.")
        board = int(board_raw)

    dir_raw = config_value(DIR_KEY, env, start) or (str(tsec["notes_dir"]) if tsec.get("notes_dir") else None)
    notes_dir = Path(dir_raw).expanduser() if dir_raw else None

    status_map: dict[str, str] = {}
    if isinstance(tsec.get("status_map"), dict):
        status_map.update({str(k): str(v) for k, v in tsec["status_map"].items()})
    env_map = config_value(MAP_KEY, env, start)
    if env_map:
        status_map.update(parse_status_map(env_map))

    state_raw = env.get(STATE_KEY) or read_config_value(config_path(env, start), STATE_KEY)
    if not state_raw and tsec.get("state_file"):
        sf = Path(str(tsec["state_file"])).expanduser()
        state_path: Path | None = sf if sf.is_absolute() else (source.parent / sf if source else sf)
    elif state_raw:
        state_path = Path(state_raw).expanduser()
    else:
        state_path = None

    return TrackerConfig(
        repo=repo,
        board=board,
        notes_dir=notes_dir,
        status_map=status_map,
        state_path=state_path,
        agent_prefix=str(tsec.get("agent_prefix") or "Agent:"),
        timezone=str(tsec.get("timezone") or "America/New_York"),
        require_ascii=bool(tsec.get("require_ascii", True)),
        notes_branch=str(tsec.get("notes_branch") or NOTES_BRANCH),
        statuses=_build_statuses(data.get("statuses") or {}),
        fields=_build_fields(data.get("fields") or {}),
        labels=_build_labels(data.get("labels") or {}),
        gates=_build_gates(data.get("gates") or {}),
        links=load_link_config(env, start, data.get("links")),
        config_source=source,
    )
