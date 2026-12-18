"""Turn configured repo references and backticked paths in Markdown into links.

Supports:
- Repo issue reference shorthands (e.g. ``N#12`` -> ``[N#12](https://github.com/alice/notes/issues/12)``).
- Configurable backticked path-to-URL rules (SharePoint personal/site, custom templates, or plain-only rules).
- Extensions that stay in backticks without linking (``plain_extensions``).
- Backward-compatible ``config/env/links.env`` loading (``ONEDRIVE_URL``, ``SHAREPOINT_URL``, ``TEAM_SITE_URL``).

Fenced code blocks, multi-backtick spans, existing Markdown links, autolinks, bare URLs and HTML comments
are left alone, and running ``linkify`` twice is idempotent.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import quote, urlsplit

LINKS_ENV_FILE = Path("config") / "env" / "links.env"

_BACKSLASH_SEG = r"[^\\<>*?|{}`\n]+"
_SLASH_SEG = r"[^/<>*?|{}`\n]+"
_FILE_TAIL = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,6}$")
_FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})")

_KEEP_GROUP = (
    r"(?P<keep><!--[\s\S]*?-->|(?P<ticks>`{2,}).+?(?P=ticks)"
    r"|\[(?:\\.|[^\]\\\n])*\]\([^)\n]*\)"
    r"|<https?://[^>\s]+>|https?://[^\s<>]+)"
)
_CODE_GROUP = r"(?<!`)`(?P<code>[^`\n]+)`(?!`)"


class BarePathError(ValueError):
    """A configured path in prose is not in backticks, so it cannot be linked or kept whole."""


@dataclass(frozen=True)
class LinkRule:
    """One backticked path matching and URL-formatting rule."""

    name: str
    prefixes: tuple[str, ...]
    style: str = "template"  # "sharepoint_personal" | "sharepoint_site" | "template" | "plain"
    base_url: str = ""
    library: str = "Shared Documents"
    folder_url_template: str = ""
    file_url_template: str = ""
    file_url_suffix: str = ""
    plain_extensions: tuple[str, ...] = ()
    require_backticks: bool = True
    case_insensitive: bool = False

    def _flags(self) -> int:
        if self.case_insensitive or any(p.startswith("\\\\") for p in self.prefixes):
            return re.IGNORECASE
        return 0

    def matches(self, path: str) -> bool:
        path = path.strip()
        flags = self._flags()
        for prefix in self.prefixes:
            pat = _prefix_fullmatch_pattern(prefix)
            if re.fullmatch(pat, path, flags):
                return True
        return False

    def bare_pattern(self) -> str | None:
        if not self.require_backticks or not self.prefixes:
            return None
        parts = [_prefix_bare_pattern(p) for p in self.prefixes]
        body = "|".join(parts)
        return f"(?i:{body})" if self._flags() & re.IGNORECASE else f"(?:{body})"


@dataclass(frozen=True)
class LinkConfig:
    """Configuration for repo reference and path linkification."""

    rules: tuple[LinkRule, ...] = ()
    repo_prefixes: dict[str, str] = field(default_factory=dict)
    plain_extensions: tuple[str, ...] = ()
    strict_bare_paths: bool = True


def _prefix_fullmatch_pattern(prefix: str) -> str:
    if prefix.startswith("\\\\"):
        body = prefix.rstrip("\\")
        return re.escape(body) + rf"(?:\.[\w.-]+)?(?:\\{_BACKSLASH_SEG})*\\?"
    if prefix.endswith("\\"):
        return re.escape(prefix) + rf"(?:{_BACKSLASH_SEG}(?:\\{_BACKSLASH_SEG})*\\?)?"
    if prefix.endswith("/"):
        return re.escape(prefix) + rf"(?:{_SLASH_SEG}(?:/{_SLASH_SEG})*/?)?"
    if "\\" in prefix:
        return re.escape(prefix) + rf"(?:\\{_BACKSLASH_SEG})*\\?"
    return re.escape(prefix) + rf"(?:/{_SLASH_SEG})*/?"


def _prefix_bare_pattern(prefix: str) -> str:
    if prefix.startswith("\\\\"):
        body = prefix.rstrip("\\")
        return re.escape(body) + r"\b"
    if prefix.endswith("\\"):
        return re.escape(prefix) + r"\w"
    if prefix.endswith("/"):
        return re.escape(prefix) + r"\w"
    return re.escape(prefix) + r"[\\/]\w"


def _usable_url(value: str | None) -> str:
    value = (value or "").strip().strip("\"'").rstrip("/")
    return "" if not value or "<" in value else value


_CONFIG_MARKERS = ("tracker.env", "tracker.toml", "links.env")


def _has_config_file(folder: Path) -> bool:
    env_dir = folder / "config" / "env"
    return any((env_dir / name).is_file() for name in _CONFIG_MARKERS)


def find_workspace_root(env: Mapping[str, str] | None = None, start: Path | None = None) -> Path | None:
    """Locate workspace root from explicit env vars, local config, any *_WORKSPACE_ROOT with config/env, or parent config/env."""
    env = os.environ if env is None else env
    for key in ("TRACKER_WORKSPACE_ROOT", "WORKSPACE_ROOT"):
        if env.get(key):
            return Path(env[key]).expanduser()
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        if _has_config_file(folder):
            return folder
    prefixed = [
        Path(env[key]).expanduser()
        for key in sorted(env)
        if key.endswith("_WORKSPACE_ROOT") and env.get(key) and (Path(env[key]).expanduser() / "config" / "env").is_dir()
    ]
    if prefixed:
        for candidate in prefixed:
            if _has_config_file(candidate):
                return candidate
        return prefixed[0]
    return next((f for f in (here, *here.parents) if (f / "config" / "env").is_dir()), None)


def _workspace_root(env: Mapping[str, str], start: Path | None) -> Path | None:
    return find_workspace_root(env, start)


def read_links_env(env: Mapping[str, str] | None = None, start: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from `config/env/links.env` (if present), overlaid by environment variables."""
    env = os.environ if env is None else env
    values: dict[str, str] = {}
    explicit = env.get("TRACKER_LINKS_ENV")
    if explicit:
        path: Path | None = Path(explicit)
    else:
        root = _workspace_root(env, start)
        path = root / LINKS_ENV_FILE if root else None
    if path and path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, eq, value = line.partition("=")
            if eq and key.strip():
                values[key.strip()] = value.strip().strip("\"'")
    for k, v in env.items():
        if v:
            values[k] = v
    return values


def _split_csv(text: str | None) -> tuple[str, ...]:
    if not text:
        return ()
    return tuple(part.strip() for part in text.split(",") if part.strip())


def _normalize_extensions(exts: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    out = []
    for ext in exts:
        clean = ext.strip().lower()
        if not clean:
            continue
        if not clean.startswith("."):
            clean = "." + clean
        out.append(clean)
    return tuple(out)


def load_link_config(
    env: Mapping[str, str] | None = None,
    start: Path | None = None,
    toml_links: dict | None = None,
) -> LinkConfig:
    """Build a LinkConfig from optional TOML `[links]` settings plus `links.env` / environment variables."""
    env = os.environ if env is None else env
    env_vals = read_links_env(env, start)
    cfg = toml_links or {}

    prefixes_raw = cfg.get("prefixes") or cfg.get("repo_prefixes") or {}
    repo_prefixes = {str(k).strip(): str(v).strip() for k, v in prefixes_raw.items() if str(k).strip() and str(v).strip()}
    global_plain = _normalize_extensions(cfg.get("plain_extensions") or _split_csv(env_vals.get("PLAIN_EXTENSIONS")))
    strict_bare = bool(cfg.get("strict_bare_paths", True))

    rules: list[LinkRule] = []
    if cfg.get("rules"):
        for raw in cfg["rules"]:
            base_url = _usable_url(raw.get("base_url"))
            base_env = raw.get("base_url_env")
            if base_env and env_vals.get(base_env):
                base_url = _usable_url(env_vals[base_env]) or base_url
            style = str(raw.get("style") or ("template" if raw.get("folder_url_template") or raw.get("file_url_template") else "plain"))
            rules.append(
                LinkRule(
                    name=str(raw.get("name") or "rule"),
                    prefixes=tuple(str(p) for p in raw.get("prefixes") or ()),
                    style=style,
                    base_url=base_url,
                    library=str(raw.get("library") or "Shared Documents"),
                    folder_url_template=str(raw.get("folder_url_template") or raw.get("folder_url") or ""),
                    file_url_template=str(raw.get("file_url_template") or raw.get("file_url") or ""),
                    file_url_suffix=str(raw.get("file_url_suffix") or ""),
                    plain_extensions=_normalize_extensions(raw.get("plain_extensions") or ()),
                    require_backticks=bool(raw.get("require_backticks", True)),
                    case_insensitive=bool(raw.get("case_insensitive", False)),
                )
            )
    else:
        # Backward-compatible defaults driven by links.env / env vars (zero hardcoded org URLs).
        onedrive = _usable_url(env_vals.get("ONEDRIVE_URL"))
        sharepoint = _usable_url(env_vals.get("SHAREPOINT_URL") or env_vals.get("TEAM_SITE_URL"))
        plain_prefixes = _split_csv(env_vals.get("PLAIN_PATH_PREFIXES"))
        if onedrive:
            rules.append(
                LinkRule(
                    name="onedrive",
                    prefixes=("Projects\\", "Packets\\"),
                    style="sharepoint_personal",
                    base_url=onedrive,
                )
            )
        if sharepoint:
            rules.append(
                LinkRule(
                    name="sharepoint",
                    prefixes=("General\\",),
                    style="sharepoint_site",
                    base_url=sharepoint,
                    library=env_vals.get("SHAREPOINT_LIBRARY") or "Shared Documents",
                )
            )
        if plain_prefixes:
            rules.append(
                LinkRule(
                    name="plain",
                    prefixes=plain_prefixes,
                    style="plain",
                )
            )

    return LinkConfig(
        rules=tuple(rules),
        repo_prefixes=repo_prefixes,
        plain_extensions=global_plain,
        strict_bare_paths=strict_bare,
    )


def is_folder(path: str) -> bool:
    forward = path.replace("\\", "/")
    return forward.endswith("/") or not _FILE_TAIL.search(forward)


def _has_plain_extension(path: str, rule: LinkRule, config: LinkConfig) -> bool:
    lower = path.strip().lower()
    for ext in (*config.plain_extensions, *rule.plain_extensions):
        if lower.endswith(ext):
            return True
    return False


def match_rule(path: str, config: LinkConfig) -> LinkRule | None:
    for rule in config.rules:
        if rule.matches(path):
            return rule
    return None


def _render_template(template: str, *, base: str, host: str, site: str, forward: str, raw_path: str,
                     is_file: bool, suffix: str) -> str:
    quoted_path = quote(forward, safe="")
    quoted_slash = quote(forward, safe="/")
    if "{" in template:
        return template.format(
            base=base,
            host=host,
            site=site,
            path=forward,
            quoted_path=quoted_path,
            quoted_slash_path=quoted_slash,
            raw_path=raw_path,
        )
    if is_file:
        return template + quoted_slash + suffix
    return template + quoted_path


def url(path: str, config: LinkConfig) -> str | None:
    """Resolve the URL for a configured path, or None if plain-only, plain-extension, or missing base URL."""
    path = path.strip()
    rule = match_rule(path, config)
    if rule is None or rule.style == "plain":
        return None
    if _has_plain_extension(path, rule, config):
        return None
    forward = path.replace("\\", "/").rstrip("/")
    folder = is_folder(path)
    base = rule.base_url.rstrip("/")
    parts = urlsplit(base) if base else None
    host = f"{parts.scheme}://{parts.netloc}" if parts and parts.scheme and parts.netloc else ""
    site = parts.path.rstrip("/") if parts else ""

    if rule.style == "sharepoint_personal":
        if not base:
            return None
        if folder:
            return host + "/my?id=" + quote(f"{site}/Documents/{forward}", safe="")
        return base + "/Documents/" + quote(forward, safe="/") + "?web=1"

    if rule.style == "sharepoint_site":
        if not base:
            return None
        lib = rule.library
        if folder:
            return (
                base
                + "/"
                + quote(lib)
                + "/Forms/AllItems.aspx?id="
                + quote(f"{site}/{lib}/{forward}", safe="")
            )
        return base + "/" + quote(lib) + "/" + quote(forward, safe="/") + "?web=1"

    if rule.style == "template":
        template = rule.folder_url_template if folder else rule.file_url_template
        if not template:
            return None
        if "{base}" in template and not base:
            return None
        if ("{host}" in template or "{site}" in template) and not host:
            return None
        return _render_template(
            template,
            base=base,
            host=host,
            site=site,
            forward=forward,
            raw_path=path,
            is_file=not folder,
            suffix=rule.file_url_suffix,
        )

    return None


def _escape_link_text(path: str) -> str:
    """Escape trailing/punctuation-leading backslashes and square brackets so Markdown preserves link text."""
    return re.sub(
        r"\\(?=$|[!-/:-@\[-`{-~])|[\[\]]",
        lambda m: "\\\\" if m.group() == "\\" else "\\" + m.group(),
        path,
    )


def link(path: str, config: LinkConfig) -> str:
    """Markdown for one path: `[path](url)` when linkable, otherwise `` `path` ``."""
    path = path.strip()
    address = url(path, config)
    return f"[{_escape_link_text(path)}]({address})" if address else f"`{path}`"


def ref_url(ref: str, config: LinkConfig) -> str | None:
    prefix, sep, number = ref.partition("#")
    if not sep or not number.isdigit():
        return None
    repo = config.repo_prefixes.get(prefix)
    if not repo:
        return None
    return f"https://github.com/{repo}/issues/{number}"


def _build_token_regex(config: LinkConfig) -> tuple[re.Pattern[str], re.Pattern[str] | None]:
    if config.repo_prefixes:
        keys = sorted(config.repo_prefixes, key=len, reverse=True)
        alt = "|".join(re.escape(k) for k in keys)
        ref_only = re.compile(rf"(?:{alt})#\d+")
        token = re.compile(
            rf"{_KEEP_GROUP}|{_CODE_GROUP}|(?<![\w/])(?P<ref>(?:{alt})#\d+)\b"
        )
        return token, ref_only
    return re.compile(rf"{_KEEP_GROUP}|{_CODE_GROUP}"), None


def _build_bare_regex(config: LinkConfig) -> re.Pattern[str] | None:
    parts = [p for rule in config.rules if (p := rule.bare_pattern())]
    if not parts:
        return None
    return re.compile(r"(?<![\w\\/])(?:" + "|".join(parts) + r")")


def bare_path(text: str, config: LinkConfig) -> str | None:
    """Return the first configured path appearing outside backticks, links, comments and URLs."""
    bare_re = _build_bare_regex(config)
    if bare_re is None:
        return None
    token_re, _ = _build_token_regex(config)
    cleaned = token_re.sub(lambda m: m.group(0) if m.groupdict().get("ref") else " ", text)
    match = bare_re.search(cleaned)
    return match.group(0) if match else None


def linkify(
    text: str,
    config: LinkConfig,
    *,
    strict: bool | None = None,
    warn: Callable[[str], None] | None = None,
) -> str:
    """Turn configured repo refs and backticked paths into Markdown links; fenced code is untouched.

    A path written in prose without backticks cannot be linked reliably: ``strict=True`` raises
    ``BarePathError``, while ``strict=False`` calls ``warn(message)`` if provided.
    """
    if strict is None:
        strict = config.strict_bare_paths
    if not config.rules and not config.repo_prefixes:
        return text

    token_re, ref_only_re = _build_token_regex(config)

    def replace(match: re.Match[str]) -> str:
        if match.group("keep"):
            return match.group(0)
        code = match.group("code")
        if code is not None:
            if ref_only_re and ref_only_re.fullmatch(code):
                target = ref_url(code, config)
                return f"[{code}]({target})" if target else match.group(0)
            if match_rule(code, config) is not None:
                return link(code, config)
            return match.group(0)
        ref = match.groupdict().get("ref")
        if ref:
            target = ref_url(ref, config)
            return f"[{ref}]({target})" if target else match.group(0)
        return match.group(0)

    out: list[str] = []
    prose: list[str] = []
    fence: str | None = None

    def flush() -> None:
        if not prose:
            return
        joined = "\n".join(prose)
        bare = bare_path(joined, config)
        if bare:
            message = f"the path starting {bare!r} is not in backticks; wrap file and folder paths in backticks"
            if strict:
                raise BarePathError(message)
            if warn:
                warn(message)
        out.extend(token_re.sub(replace, joined).split("\n"))
        prose.clear()

    for line in (text or "").split("\n"):
        match = _FENCE.match(line)
        if fence is None and match:
            flush()
            fence = match.group(1)
            out.append(line)
        elif fence is not None:
            out.append(line)
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
                and not line[match.end() :].strip()
            ):
                fence = None
        else:
            prose.append(line)
    flush()
    return "\n".join(out)
