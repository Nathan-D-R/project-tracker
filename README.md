# project-tracker

A personal work tracker CLI backed by GitHub Issues and GitHub Projects v2, using only the Python 3.11+ standard library (plus `tzdata` on Windows) and the GitHub CLI (`gh`).

## Overview

Each tracker item is an issue in a private GitHub repository on your own account. Its status is stored in the single-select `Status` field of a GitHub Projects v2 board on that same account.

- **Zero-config default (5 columns):** Works immediately without any TOML file using `Inbox`, `Working`, `Needs Me`, `Waiting`, and `Done`.
- **Optional config-driven workflow (`tracker.toml`):** Define custom status buckets, approval-gated statuses, custom Projects v2 single-select and date fields, labels and native GitHub sub-issues, configurable readiness gates, linkify rules, and state-backed inbox polling (`watch`, `baseline`, `seen`).
- **Write safety:** Every mutating command refuses to write unless the target repository is private and owned by the currently signed-in `gh` user.

## Requirements

- Python 3.11 or newer
- GitHub CLI (`gh`) installed and authenticated (`gh auth login`)
- Project scope enabled for Projects v2 access: `gh auth refresh -s project`

## Installation and Running

Run directly from a checkout or subtree with `uv`:

```bash
uv run --project path/to/project-tracker project-tracker --help
```

A thin top-level `tracker.py` compatibility entrypoint is also included:

```bash
uv run --project path/to/project-tracker path/to/project-tracker/tracker.py --help
```

## Quick Start (Zero-Config 5-Column Mode)

Preview setup without changing anything:

```bash
project-tracker setup --dry-run
```

Create or attach a private notes repository and board, clone it, and write `config/env/tracker.env`:

```bash
project-tracker setup
```

`setup` is safe with existing resources:
- Pass `--repo owner/name` to attach an existing private repository (keeps existing files, labels, and default branch; seeds starter notes only if empty).
- Pass `--board <number-or-url>` to attach an existing Projects v2 board (keeps existing options and views).
- Pass `--map Status=Option` (repeatable) if your board's Status options use different names (for example, `--map Inbox=Backlog`). Nothing on the board is renamed.
- Pass `--clone-dir <folder>` to use an existing local clone or choose a custom clone directory.

`setup` writes `config/env/tracker.env` inside your workspace root (discovered from `TRACKER_WORKSPACE_ROOT`, `WORKSPACE_ROOT`, any `*_WORKSPACE_ROOT` directory containing `config/env`, or the nearest parent directory containing `config/env`):

```ini
NOTES_REPO=alice/notes
NOTES_BOARD=1
NOTES_DIR=/path/to/notes
NOTES_STATUS_MAP=Inbox=Backlog|Done=Shipped
```

Environment variables with the same names override `tracker.env`. Removing `NOTES_REPO` turns the tracker off cleanly.

## Commands

| Command | Description |
| --- | --- |
| `setup [--repo R] [--board B] [--clone-dir D] [--map S=O] [--dry-run]` | Find or create the private repository and Projects v2 board, clone it, and write `tracker.env`. |
| `list [--status S] [--review] [--label L] [--parents \| --tasks] [--all]` | List open items grouped by status. `--status done` or `--all` includes closed items. When `group_by_field` is configured, `--status` and `--review` group items by that field. |
| `inbox` | In stateless mode: lists `Inbox` items (oldest first) and `Needs Me` items whose last comment is the owner's. With a state file: lists issues with unseen user comments or state changes. |
| `show N` | Show an item's status, custom fields, labels, parent issue, native sub-issues, body, and all comments. |
| `new --title T (--body-file F \| --body B) [--status S] [--label L] [--project \| --parent P] [--field K=V] [--due D] [--size Z] [--kind K] [gate flags]` | Create an issue, attach labels or native sub-issue link, add to the board, and set Status plus custom fields. Use `--body -` to read stdin. |
| `link PARENT CHILD` | Attach an existing issue as a native GitHub sub-issue under `PARENT`. |
| `reply N [TEXT \| --body-file F \| --body B] [--ask TEXT] [--field K=V] [gate flags]` | Post a comment prefixed with `Agent: ` (configurable). `--ask` updates the body's action section and moves the item to the review status. |
| `edit N [--title T] [--body-file F \| --body B] [--field K=V]` | Update the title, body, or custom board fields. Re-runs readiness gates if editing a body currently in review status. |
| `status N S [--field K=V] [gate flags]` | Move an item to status `S` (and optionally update fields). Moving to Done closes the issue; any other status reopens it. |
| `due N YYYY-MM-DD\|none` | Set or clear the configured `Due` date field on the board. |
| `later N REASON` | Post `Agent: Later: REASON` and move the item to `later_status` (`Waiting` by default). |
| `close N [MESSAGE \| --body-file F]` | Mark the item Done and close it, optionally posting `Agent: Done: MESSAGE` first. |
| `baseline` | Mark all current issues and comments as seen in the state file (`TRACKER_STATE` or `tracker.toml`). |
| `seen N [N ...]` | Mark specific issue numbers as seen in the state file. |
| `watch [--interval 300] [--once]` | Poll `inbox` in the background (retrying transient `gh` errors) until new user activity arrives. |

## Optional Configuration (`tracker.toml`)

`project-tracker` looks for an optional TOML configuration file in this order:

1. `--config <path>` CLI flag
2. `TRACKER_CONFIG` environment variable
3. `<workspace_root>/config/env/tracker.toml`
4. `<NOTES_DIR>/.tracker.toml`
5. `./.tracker.toml`

See [examples/tracker.example.toml](examples/tracker.example.toml) for a complete annotated example.

### Custom Status Buckets (`[statuses]`)

- `order`: Ordered list of status names on the board.
- `list_order`: Display order for `list` (defaults to review status, inbox status, then remaining non-done statuses).
- `inbox_status`, `review_status`, `done_status`, `later_status`: Semantic roles for statuses.
- `approval_required_statuses`: Statuses that require `--approved` on `new` or `status`.
- `aliases`: Legacy or shorthand status names mapped to canonical status names.

### Custom Board Fields (`[fields]` and `[[fields.custom]]`)

- Declare extra Projects v2 `single_select` or `date` fields with optional `board_names` aliases, allowed `options`, and `required_on_new`.
- Pass values via `--field Name=Value` (use `Name=none` to clear). When fields named `Due`, `Size`, or `Kind` are declared, `--due`, `--size`, and `--kind` work as convenient aliases.
- Set `group_by_field` to group `list --status` and `list --review` views by a single-select field in its configured option order.
- Set `warn_if_missing_in_review` to emit a stderr warning when entering review status without those fields set.

### Labels and Native Sub-Issues (`[labels]`)

- `allowed` and `required`: Optionally constrain or require `--label` values on `new`.
- `parent_label`: Label applied by `new --project` (for example, `Project`).
- `block_parent_in_review`: When `true`, parent-labeled issues cannot enter `review_status` or `approval_required_statuses`.
- Use `new --parent <n>` or `link <parent> <child>` to connect native GitHub sub-issues.

### Readiness Gates (`[gates]`)

Enforced before an item enters `review_status` (and when editing the body of an item already in `review_status`):

- `action_mode`:
  - `"ask_line"` (default): Requires exactly one line starting with `Ask: `.
  - `"heading"`: Requires a non-empty section under one of `action_headings` (default `["## Your action", "## Needs you"]`).
  - `"either"`: Accepts either an `Ask: ` line or a configured action heading.
  - `"none"`: Disables the action presence check.
- `single_question`: Refuses more than one `?` (outside URLs) or 2+ `Q<n>` markers in the action section unless `--allow-multi` is passed.
- `blocked_opening_headings` / `warn_opening_headings`: Refuse or warn when the body starts with a history/status heading instead of the action.
- `no_local_paths`: Refuses local machine paths (`C:\`, `/home/`, `/Users/`, `~/`, `.local/`, etc.) in the action section and warns if found elsewhere in the body.
- `require_evidence_label` / `require_evidence_for_kinds` / `warn_evidence_title_patterns`: Require an evidence line (such as `Rests on:`) for configured kinds (or all items).
- `deliverable_lint_cmd` / `require_verified_flag`: Run an external lint command on each `--deliverable <path>` (requiring `--verified` by default). Non-zero exit refuses; `WARN` lines are forwarded to stderr.

### Linkify Rules (`[links]` and `links.env`)

- `[links.prefixes]`: Shorthand issue references such as `N = "alice/notes"` turn `N#12` (bare or backticked) into `[N#12](https://github.com/alice/notes/issues/12)`.
- `[[links.rules]]`: Turn backticked paths matching configured prefixes into browser URLs using `sharepoint_personal`, `sharepoint_site`, `template` (`folder_url_template` / `file_url_template`), or `plain` (kept in backticks).
- `plain_extensions`: File extensions (global or per-rule) that stay in backticks without linking.
- `config/env/links.env` backward compatibility: Without `[[links.rules]]`, setting `ONEDRIVE_URL` links backticked `Projects\...` and `Packets\...` paths, and `SHAREPOINT_URL` / `TEAM_SITE_URL` links backticked `General\...` paths. Fenced code, comments, existing links, and URLs are untouched, and `linkify` is idempotent.

### State File and Polling (`TRACKER_STATE`)

Set `TRACKER_STATE=/path/to/state.json` (or `[tracker].state_file` in `tracker.toml`) to enable stateful inbox tracking:

- `baseline` snapshots all current issues and comment timestamps.
- `inbox` reports unseen issues, state changes (`closed`/`reopened`), and new non-agent comments.
- `seen <n>...` advances the seen cursor for specific issues.
- `watch --interval 300` polls until new user activity arrives.

Without a state file, `inbox` operates statelessly against live board status and last-comment authorship.

## Development and Tests

```bash
uv sync --dev
uv run pytest -q
```

All tests use an in-memory GitHub mock and make zero network calls.
