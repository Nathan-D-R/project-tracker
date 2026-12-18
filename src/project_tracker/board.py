"""GitHub Projects v2 board client supporting Status plus optional custom single-select and date fields."""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field

from .config import (
    BoardFieldConfig,
    DEFAULT_STATUSES,
    STATUS_FIELD,
    TrackerConfig,
    status_key,
)
from .gh import Gh, TrackerError

BOARD_FIELDS_Q = """query BoardFields($owner: String!, $number: Int!) {
  user(login: $owner) { projectV2(number: $number) {
    id title url
    fields(first: 50) {
      nodes {
        ... on ProjectV2FieldCommon { id name }
        ... on ProjectV2SingleSelectField { id name options { id name } }
      }
    }
    views(first: 20) { nodes { id name layout } }
  } }
}"""

BOARD_ITEMS_BASE_Q = """query BoardItems($board: ID!, $field: String!, $cursor: String) {
  node(id: $board) { ... on ProjectV2 {
    items(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        content { ... on Issue { number repository { nameWithOwner } } }
        status: fieldValueByName(name: $field) { ... on ProjectV2ItemFieldSingleSelectValue { name } }%s
      }
    }
  } }
}"""

ADD_ITEM_M = """mutation AddItem($board: ID!, $issue: ID!) {
  addProjectV2ItemById(input: {projectId: $board, contentId: $issue}) { item { id } }
}"""

SET_STATUS_M = """mutation SetStatus($board: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $board, itemId: $item, fieldId: $field,
    value: {singleSelectOptionId: $option}}) { projectV2Item { id } }
}"""

SET_DATE_M = """mutation SetDateField($board: ID!, $item: ID!, $field: ID!, $date: Date!) {
  updateProjectV2ItemFieldValue(input: {projectId: $board, itemId: $item, fieldId: $field,
    value: {date: $date}}) { projectV2Item { id } }
}"""

CLEAR_FIELD_M = """mutation ClearField($board: ID!, $item: ID!, $field: ID!) {
  clearProjectV2ItemFieldValue(input: {projectId: $board, itemId: $item, fieldId: $field}) {
    projectV2Item { id }
  }
}"""


@dataclass
class BoardItem:
    item_id: str
    status_option: str | None = None
    fields: dict[str, str | None] = field(default_factory=dict)


class Board:
    """Projects v2 board whose Status field holds item status, with optional custom fields."""

    def __init__(
        self,
        gh: Gh,
        owner: str,
        number: int,
        status_map: dict[str, str] | None = None,
        config: TrackerConfig | None = None,
    ):
        self.gh = gh
        self.owner = owner
        self.number = number
        self.map = status_map or {}
        self.config = config or TrackerConfig()
        self._info: dict | None = None

    @property
    def statuses(self) -> tuple[str, ...]:
        return self.config.statuses.order if self.config else DEFAULT_STATUSES

    @property
    def inbox_status(self) -> str:
        return self.config.statuses.inbox_status if self.config else "Inbox"

    def info(self) -> dict:
        """Fetch and cache board id, title, URL, Status field, custom fields, and views."""
        if self._info is None:
            data = self.gh.graphql(BOARD_FIELDS_Q, {"owner": self.owner, "number": self.number})
            board = (data.get("user") or {}).get("projectV2")
            if not board:
                raise TrackerError(f"There is no board {self.number} on the account {self.owner}.")
            nodes = board["fields"]["nodes"]
            status_node = next(
                (n for n in nodes if n.get("name", "").lower() == STATUS_FIELD.lower() and "options" in n),
                None,
            )
            if status_node is None:
                raise TrackerError(
                    f"Board {self.number} has no single-select field called {STATUS_FIELD}. "
                    "Add one in the board settings, or use another board."
                )

            all_fields: dict[str, dict] = {}
            for node in nodes:
                name = node.get("name")
                if not name:
                    continue
                entry = {
                    "id": node["id"],
                    "name": name,
                    "options": {o["name"]: o["id"] for o in node.get("options") or ()},
                    "is_single_select": "options" in node,
                }
                all_fields[name.lower()] = entry

            self._info = {
                "id": board["id"],
                "title": board["title"],
                "url": board["url"],
                "field": status_node["id"],
                "field_name": status_node["name"],
                "options": {o["name"]: o["id"] for o in status_node["options"]},
                "fields": all_fields,
                "views": board["views"]["nodes"],
            }
        return self._info

    def _custom_field_meta(self, field_cfg: BoardFieldConfig) -> dict | None:
        all_fields = self.info()["fields"]
        for candidate in field_cfg.match_names():
            meta = all_fields.get(candidate.lower())
            if meta is not None:
                return meta
        return None

    def resolve_custom_field(self, field_name: str, value: str | None) -> tuple[BoardFieldConfig, dict, str | None]:
        """Validate a custom field assignment and return `(field_cfg, board_field_meta, resolved_value_or_option_id)`."""
        cfg = self.config.fields.get(field_name)
        if cfg is None:
            raise TrackerError(f"Unknown custom field {field_name!r}. Declare it under [[fields.custom]] in tracker.toml.")
        meta = self._custom_field_meta(cfg)
        if meta is None:
            raise TrackerError(f"Board {self.number} has no field matching {cfg.name!r}.")
        if value is None or (isinstance(value, str) and value.strip().lower() == "none"):
            return cfg, meta, None

        clean = value.strip()
        if cfg.field_type == "date":
            try:
                iso = dt.date.fromisoformat(clean).isoformat()
            except ValueError:
                raise TrackerError(f"Field {cfg.name} expects an ISO date (YYYY-MM-DD) or 'none', not {value!r}.") from None
            return cfg, meta, iso

        # single_select
        if cfg.options:
            allowed_match = next((opt for opt in cfg.options if status_key(opt) == status_key(clean)), None)
            if allowed_match is None:
                raise TrackerError(
                    f"Field {cfg.name} must be one of: {', '.join(cfg.options)} (got {value!r})."
                )
            clean = allowed_match
        board_options = meta["options"]
        opt_id = next(
            (oid for oname, oid in board_options.items() if status_key(oname) == status_key(clean)),
            None,
        )
        if opt_id is None:
            avail = ", ".join(board_options) if board_options else "(none)"
            raise TrackerError(f"Board field {meta['name']!r} has no option matching {clean!r} (available: {avail}).")
        return cfg, meta, opt_id

    def option_for(self, status: str) -> tuple[str, str]:
        """Return `(option_name, option_id)` on the board for `status`."""
        options = self.info()["options"]
        want = status_key(self.map.get(status, status))
        for name, option_id in options.items():
            if status_key(name) == want:
                return name, option_id
        raise TrackerError(
            f"The Status field of board {self.number} has no option for {status}. "
            "Run `project-tracker setup` again to map it."
        )

    def status_for(self, option: str | None) -> str:
        """Map a board Status option name back to a configured tracker status (unknown -> inbox_status)."""
        if option is None:
            return self.inbox_status
        for status in self.statuses:
            try:
                if self.option_for(status)[0] == option:
                    return status
            except TrackerError:
                continue
        return self.inbox_status

    def _items_query(self) -> tuple[str, list[tuple[str, str]]]:
        """Build the BoardItems query and `(alias, cfg_name)` pairs for configured custom fields present on board."""
        frags: list[str] = []
        aliases: list[tuple[str, str]] = []
        for idx, cfg in enumerate(self.config.fields.custom):
            meta = self._custom_field_meta(cfg)
            if meta is None:
                continue
            alias = f"cf_{idx}"
            if cfg.field_type == "date":
                frags.append(
                    f"\n        {alias}: fieldValueByName(name: {json.dumps(meta['name'])}) "
                    "{ ... on ProjectV2ItemFieldDateValue { date } }"
                )
            else:
                frags.append(
                    f"\n        {alias}: fieldValueByName(name: {json.dumps(meta['name'])}) "
                    "{ ... on ProjectV2ItemFieldSingleSelectValue { name } }"
                )
            aliases.append((alias, cfg.name))
        return BOARD_ITEMS_BASE_Q % "".join(frags), aliases

    def items_detail(self, repo: str) -> dict[int, BoardItem]:
        """Return `{issue_number: BoardItem}` for every issue of `repo` on the board."""
        info = self.info()
        query, aliases = self._items_query()
        cursor: str | None = None
        out: dict[int, BoardItem] = {}
        while True:
            page = self.gh.graphql(query, {"board": info["id"], "field": info["field_name"], "cursor": cursor})
            items = page["node"]["items"]
            for node in items["nodes"]:
                if not node:
                    continue
                content = node.get("content") or {}
                if content.get("number") and content["repository"]["nameWithOwner"].lower() == repo.lower():
                    custom_vals: dict[str, str | None] = {}
                    for alias, cfg_name in aliases:
                        raw = node.get(alias) or {}
                        custom_vals[cfg_name] = raw.get("name") or raw.get("date")
                    out[content["number"]] = BoardItem(
                        item_id=node["id"],
                        status_option=(node.get("status") or {}).get("name"),
                        fields=custom_vals,
                    )
            if not items["pageInfo"]["hasNextPage"]:
                return out
            cursor = items["pageInfo"]["endCursor"]

    def items(self, repo: str) -> dict[int, tuple[str, str | None]]:
        """Compatibility helper returning `{issue_number: (item_id, status_option)}`."""
        return {num: (it.item_id, it.status_option) for num, it in self.items_detail(repo).items()}

    def validate_fields(self, field_values: dict[str, str | None] | None) -> list[tuple[BoardFieldConfig, dict, str | None]]:
        resolved = []
        for name, val in (field_values or {}).items():
            resolved.append(self.resolve_custom_field(name, val))
        return resolved

    def place(
        self,
        issue_node_id: str,
        status: str | None,
        item_id: str | None = None,
        field_values: dict[str, str | None] | None = None,
    ) -> str:
        """Ensure the issue is on the board, set its Status (if given), and update any custom fields."""
        info = self.info()
        option_id: str | None = None
        if status is not None:
            _, option_id = self.option_for(status)
        resolved_fields = self.validate_fields(field_values)

        if item_id is None:
            added = self.gh.graphql(ADD_ITEM_M, {"board": info["id"], "issue": issue_node_id})
            item_id = added["addProjectV2ItemById"]["item"]["id"]

        if option_id is not None:
            self.gh.graphql(
                SET_STATUS_M,
                {"board": info["id"], "item": item_id, "field": info["field"], "option": option_id},
            )

        for cfg, meta, val in resolved_fields:
            if val is None:
                self.gh.graphql(
                    CLEAR_FIELD_M,
                    {"board": info["id"], "item": item_id, "field": meta["id"]},
                )
            elif cfg.field_type == "date":
                self.gh.graphql(
                    SET_DATE_M,
                    {"board": info["id"], "item": item_id, "field": meta["id"], "date": val},
                )
            else:
                self.gh.graphql(
                    SET_STATUS_M,
                    {"board": info["id"], "item": item_id, "field": meta["id"], "option": val},
                )
        return item_id
