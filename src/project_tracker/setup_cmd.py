"""Safe idempotent setup for a personal GitHub Issues + Projects v2 tracker repository and board."""
from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Mapping
from urllib.parse import quote

from .board import Board
from .config import (
    BOARD_KEY,
    BOARD_TITLE,
    CONFIG_KEY,
    DIR_KEY,
    MAP_KEY,
    MIGRATE_LIMIT,
    REPO_DESCRIPTION,
    REPO_NAME,
    TrackerConfig,
    VIEW_NAME,
    config_path,
    config_value,
    status_key,
    validate_repo,
    workspace_root,
    write_config,
)
from .gh import Gh, GhError, TrackerError

SEED_DIR = Path(__file__).resolve().parent / "seed"
SEED_TOP = {"README.md", "Projects", "Reference"}

VIEWER_Q = "query Viewer { viewer { id login projectsV2(first: 1) { totalCount } } }"
REPO_BOARDS_Q = """query RepoBoards($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { id projectsV2(first: 20) { nodes { number title closed } } }
}"""
CREATE_BOARD_M = """mutation CreateBoard($owner: ID!, $title: String!, $repo: ID) {
  createProjectV2(input: {ownerId: $owner, title: $title, repositoryId: $repo}) { projectV2 { id number url } }
}"""
LINK_BOARD_M = """mutation LinkBoard($board: ID!, $repo: ID!) {
  linkProjectV2ToRepository(input: {projectId: $board, repositoryId: $repo}) { repository { id } }
}"""
SET_OPTIONS_M = """mutation SetOptions($field: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]) {
  updateProjectV2Field(input: {fieldId: $field, singleSelectOptions: $options}) {
    projectV2Field { ... on ProjectV2SingleSelectField { id } }
  }
}"""
SET_VIEW_M = """mutation SetView($view: ID!, $name: String!) {
  updateProjectV2View(input: {viewId: $view, name: $name, layout: BOARD_LAYOUT}) { projectV2View { id } }
}"""
BOARD_URL_RE = re.compile(r"github\.com/(users|orgs)/([^/]+)/projects/(\d+)")
VIEW_HINT = (
    "Setup could not make a Board view. In the board, open the menu of the first view tab, choose Layout, "
    "then Board. The columns follow the Status field."
)


def seed_files() -> list[Path]:
    return sorted(p for p in SEED_DIR.rglob("*") if p.is_file())


def root_names(gh: Gh, repo: str) -> list[str]:
    """Top-level entries of the repository. An empty repository responds 404."""
    try:
        return [item["name"] for item in gh.api("GET", f"repos/{repo}/contents") or []]
    except GhError as exc:
        if not exc.not_found:
            raise
        return []


def seed_notes(
    gh: Gh,
    repo: str,
    default_branch: str,
    own: bool,
    dry_run: bool,
    verb: str,
    notes_branch: str,
) -> list[str]:
    """Add missing starter notes into a new/empty repo and switch a newly created repo's default branch."""
    names = [p.relative_to(SEED_DIR).as_posix() for p in seed_files()]
    if not own and root_names(gh, repo):
        return [
            f"{repo} already has files, so no starter notes are added. "
            f"Its default branch, {default_branch}, is left as it is."
        ]
    missing = names
    if own and root_names(gh, repo):
        missing = []
        for name in names:
            try:
                gh.api("GET", f"repos/{repo}/contents/{quote(name)}")
            except GhError as exc:
                if not exc.not_found:
                    raise
                missing.append(name)
    out = [f"{verb} add the starter notes: {', '.join(missing)}." if missing else "The starter notes exist."]
    swap = own and default_branch != notes_branch
    if swap:
        out.append(f"{verb} make {notes_branch} the default branch and delete {default_branch}.")
    elif not own:
        out.append(f"{repo} keeps its default branch, {default_branch}.")
    if dry_run:
        return out
    for name in missing:
        content = base64.b64encode((SEED_DIR / name).read_bytes()).decode("ascii")
        gh.api("PUT", f"repos/{repo}/contents/{quote(name)}", {"message": f"Add {name}", "content": content})
    if swap:
        sha = gh.api("GET", f"repos/{repo}/git/ref/heads/{default_branch}")["object"]["sha"]
        try:
            kept = gh.api("GET", f"repos/{repo}/git/ref/heads/{notes_branch}")["object"]["sha"]
        except GhError as exc:
            if not exc.not_found:
                raise
            kept = None
            gh.api("POST", f"repos/{repo}/git/refs", {"ref": f"refs/heads/{notes_branch}", "sha": sha})
        if kept not in (None, sha):
            out.append(f"The {notes_branch} branch differs from {default_branch}, so neither branch was changed.")
            return out
        gh.api("PATCH", f"repos/{repo}", {"default_branch": notes_branch})
        gh.api("DELETE", f"repos/{repo}/git/refs/heads/{default_branch}")
    return out


def clone_notes(
    gh: Gh,
    repo: str,
    dry_run: bool,
    env: Mapping[str, str] | None = None,
    start: Path | None = None,
    folder: str | None = None,
) -> tuple[str, Path | None]:
    """Clone the repository to `folder` or `<workspace_root>/notes`, unless already cloned."""
    root = workspace_root(env, start)
    if folder is None and root is None:
        return f"No workspace folder was found. Clone it yourself: gh repo clone {repo} notes", None
    dest = Path(folder).expanduser() if folder else root / "notes"
    if (dest / ".git").exists():
        origin = gh.origin(dest)
        if not origin or not re.search(rf"[/:]{re.escape(repo)}(\.git)?/?$", origin, re.IGNORECASE):
            what = f"a clone of {origin}" if origin else "a Git folder with no origin remote"
            return (
                f"{dest} is {what}, not a clone of {repo}, so nothing was cloned. "
                f"If you have a clone of {repo} in another folder, run setup again with --clone-dir <folder>."
            ), None
        return f"{dest} is already cloned, so nothing was cloned.", dest
    if dest.exists() and any(dest.iterdir()):
        return (
            f"{dest} exists and is not a Git clone, so nothing was cloned. "
            "Move it aside or pass --clone-dir <folder>."
        ), None
    if dry_run:
        return f"Would clone {repo} to {dest}.", dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        gh.clone(repo, dest, root)
    except TrackerError as exc:
        return f"{exc} Run setup again to retry the clone.", None
    return f"Did clone {repo} to {dest}.", dest


def parse_board(text: str, me: str) -> int:
    """Parse a board number or GitHub Projects URL owned by `me`."""
    text = text.strip()
    if text.isdigit():
        return int(text)
    found = BOARD_URL_RE.search(text)
    if not found:
        raise TrackerError(
            "--board takes the board number or its web address, "
            "for example https://github.com/users/<account>/projects/3."
        )
    if found.group(1) != "users" or found.group(2).lower() != me.lower():
        raise TrackerError(f"The board must be on your own account, {me}.")
    return int(found.group(3))


def resolve_map(options: list[str], explicit: dict[str, str], statuses: tuple[str, ...]) -> dict[str, str]:
    """Match board options to configured statuses by name or explicit `--map` overrides."""
    keys = {status_key(option): option for option in options}
    found: dict[str, str] = {}
    unmapped: list[str] = []
    for status in statuses:
        if status in explicit:
            if status_key(explicit[status]) not in keys:
                raise TrackerError(
                    f"--map {status}={explicit[status]}: the board has no option by that name. "
                    f"Its options are: {', '.join(options)}."
                )
            found[status] = keys[status_key(explicit[status])]
        elif status_key(status) in keys:
            found[status] = keys[status_key(status)]
        else:
            unmapped.append(status)
    if unmapped:
        raise TrackerError(
            f"The Status field has no option that matches {', '.join(unmapped)}. Its options are: "
            f"{', '.join(options)}. Nothing was renamed. Pass --map <status>=<option> for each missing status, "
            f"for example --map {unmapped[0]}=<option>."
        )
    if len(set(found.values())) < len(statuses):
        raise TrackerError(
            "Two statuses map to the same option. Give each status its own option with --map <status>=<option>."
        )
    return found


def make_board_view(gh: Gh, board: Board) -> str:
    views = board.info()["views"]
    if any(v["layout"] == "BOARD_LAYOUT" for v in views):
        return "The board already has a Board view."
    try:
        gh.graphql(SET_VIEW_M, {"view": views[0]["id"], "name": VIEW_NAME})
    except (GhError, IndexError):
        return VIEW_HINT
    return "Made its first view a Board view with a column for each status."


def setup_board(
    gh: Gh,
    me: str,
    repo: str,
    repo_exists: bool,
    board_arg: str | None,
    explicit: dict[str, str],
    dry_run: bool,
    verb: str,
    config: TrackerConfig,
) -> tuple[list[str], Board | None, dict[str, str]]:
    """Find the board for the repository or create one."""
    out: list[str] = []
    repo_id: str | None = None
    linked: dict[int, str] = {}
    statuses = config.statuses.order
    if repo_exists:
        data = gh.graphql(REPO_BOARDS_Q, {"owner": me, "name": repo.split("/")[1]})["repository"]
        repo_id = data["id"]
        linked = {n["number"]: n["title"] for n in data["projectsV2"]["nodes"] if not n.get("closed")}
    if board_arg:
        number: int | None = parse_board(board_arg, me)
    elif len(linked) == 1:
        number = next(iter(linked))
    elif linked:
        raise TrackerError(
            f"{repo} is linked to several boards: "
            + ", ".join(f"{n} ({t})" for n, t in linked.items())
            + ". Run setup again with --board <number>."
        )
    else:
        number = None

    if number is None:
        out.append(
            f"{verb} create the board {BOARD_TITLE} on your account, linked to {repo}, "
            f"with the Status options {', '.join(statuses)}."
        )
        if dry_run:
            out.append("Would turn its first view into a Board view with a column for each status.")
            return out, None, {}
        owner_id = gh.graphql(VIEWER_Q)["viewer"]["id"]
        made = gh.graphql(CREATE_BOARD_M, {"owner": owner_id, "title": BOARD_TITLE, "repo": repo_id})
        board = Board(gh, me, made["createProjectV2"]["projectV2"]["number"], config=config)
        try:
            made_info = board.info()
            gh.graphql(
                SET_OPTIONS_M,
                {
                    "field": made_info["field"],
                    "options": [
                        {
                            "name": s,
                            "color": config.statuses.colors.get(s, "GRAY"),
                            "description": config.statuses.descriptions.get(s, ""),
                            **({"id": made_info["options"][s]} if s in made_info["options"] else {}),
                        }
                        for s in statuses
                    ],
                },
            )
        except GhError:
            raise TrackerError(
                f"Board {board.number} was created, but setup could not set its Status options. In the board, "
                f"open Settings, then Status, and make the options {', '.join(statuses)}. Then run setup "
                f"again with --board {board.number}."
            ) from None
        board = Board(gh, me, board.number, config=config)
        out.append(f"Board {board.number} is {board.info()['url']}.")
        out.append(make_board_view(gh, board))
        return out, board, {}

    info = Board(gh, me, number, config=config).info()
    mapping = resolve_map(list(info["options"]), explicit, statuses)
    board = Board(gh, me, number, mapping, config=config)
    out.append(f'Board {number}, "{info["title"]}", is {info["url"]}.')
    renamed = {s: o for s, o in mapping.items() if o != s}
    if renamed:
        out.append(
            "Status options in use: "
            + ", ".join(f"{s} is {o}" for s, o in renamed.items())
            + ". Nothing is renamed on the board."
        )
    else:
        out.append(
            f"Its Status field has an option for each of the {len(statuses)} statuses. "
            "Its options and views are left as they are."
        )
    if number not in linked:
        out.append(f"{verb} link the board to {repo}.")
        if not dry_run:
            gh.graphql(LINK_BOARD_M, {"board": info["id"], "repo": repo_id})
    kept = {s: o for s, o in mapping.items() if status_key(o) != status_key(s)}
    return out, board, kept


def migrate_labels(
    gh: Gh,
    repo: str,
    board: Board | None,
    dry_run: bool,
    verb: str,
    config: TrackerConfig,
) -> str | None:
    """Copy status labels of open issues onto the board (up to MIGRATE_LIMIT items)."""
    rows = gh.api("GET", f"repos/{repo}/issues?state=open&per_page=100", paginate=True) or []
    on_board = board.items(repo) if board else {}
    non_inbox = [s for s in config.statuses.order if s != config.statuses.inbox_status]
    todo = []
    for row in rows:
        names = {lb["name"] for lb in row.get("labels", [])}
        status = next((s for s in non_inbox if s in names), None)
        if status and "pull_request" not in row and row["number"] not in on_board:
            todo.append((row, status))
    if not todo:
        return None
    if len(todo) > MIGRATE_LIMIT:
        return (
            f"{len(todo)} open items carry status labels. Setup did not copy them to the board because that is a lot. "
            "See the README for moving larger backlogs."
        )
    if not dry_run and board is not None:
        for row, status in todo:
            board.place(row["node_id"], status)
    return f"{verb} copy the status label of {len(todo)} open items into the board. The labels stay on the items."


def setup(
    gh: Gh,
    repo: str | None,
    dry_run: bool,
    env: Mapping[str, str] | None = None,
    start: Path | None = None,
    clone_dir: str | None = None,
    board_arg: str | None = None,
    mapping: dict[str, str] | None = None,
    config: TrackerConfig | None = None,
) -> str:
    """Find or create the private repo and Projects v2 board, seed starter notes, clone, and write tracker.env."""
    cfg = config or TrackerConfig()
    me = gh.api("GET", "user")["login"]
    repo = validate_repo(repo or f"{me}/{REPO_NAME}")
    if repo.split("/")[0].lower() != me.lower():
        raise TrackerError(f"Your notes and tracker live on your own account. Use {me}/{REPO_NAME}, not {repo}.")
    gh.graphql(VIEWER_Q)
    verb = "Would" if dry_run else "Did"
    out = [f"Signed in as {me}. Notes and tracker repository: {repo}."]
    own, default_branch, exists, existed = False, "main", True, True
    try:
        info = gh.api("GET", f"repos/{repo}")
        if not info.get("private"):
            raise TrackerError(f"{repo} exists but is public. Make it private on GitHub, then run setup again.")
        if info["owner"]["login"].lower() != me.lower():
            raise TrackerError(f"{repo} belongs to {info['owner']['login']}, not to {me}.")
        default_branch = info.get("default_branch") or "main"
        out.append(f"{repo} already exists and is private.")
        own = info.get("description") == REPO_DESCRIPTION and set(root_names(gh, repo)) <= SEED_TOP
    except GhError as exc:
        if not exc.not_found:
            raise
        own, exists, existed = True, False, False
        out.append(f"{verb} create the private repository {repo}.")
        if not dry_run:
            made = gh.api(
                "POST",
                "user/repos",
                {
                    "name": repo.split("/")[1],
                    "private": True,
                    "description": REPO_DESCRIPTION,
                    "has_issues": True,
                },
            )
            default_branch = (made or {}).get("default_branch") or "main"
            exists = True

    lines, board, kept = setup_board(gh, me, repo, exists, board_arg, mapping or {}, dry_run, verb, cfg)
    out += lines
    out += seed_notes(gh, repo, default_branch, own, dry_run, verb, cfg.notes_branch)
    if existed:
        migrated = migrate_labels(gh, repo, board, dry_run, verb, cfg)
        if migrated:
            out.append(migrated)
    text, folder = clone_notes(gh, repo, dry_run, env, start, clone_dir)
    values = {
        CONFIG_KEY: repo,
        BOARD_KEY: str(board.number) if board else "<the new board number>",
        MAP_KEY: "|".join(f"{s}={o}" for s, o in kept.items()),
    }
    if folder:
        values[DIR_KEY] = str(folder)
    path = config_path(env, start)
    if path is None:
        out.append(
            "No workspace folder was found. Add these lines to your tracker config file: "
            + " ".join(f"{k}={v}" for k, v in values.items() if v)
        )
    elif all((config_value(k, env, start) or "") == v for k, v in values.items()):
        out.append(f"{path} already has the config lines.")
    else:
        out.append(f"{verb} write {', '.join(f'{k}={v}' for k, v in values.items() if v)} to {path}.")
        if not dry_run:
            write_config(path, values)
    out.append(text)
    if dry_run:
        out.append("Dry run: nothing was changed.")
    return "\n".join(out)
