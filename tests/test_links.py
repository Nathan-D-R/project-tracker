"""Tests for configurable linkify: repo refs, path rules, plain_extensions, and links.env compatibility."""
from __future__ import annotations

from pathlib import Path

import pytest

from project_tracker import links


CONFIG = links.LinkConfig(
    repo_prefixes={"N": "alice/notes", "A": "acme/analytics", "DOC": "acme/docs"},
    plain_extensions=(".zip",),
    rules=(
        links.LinkRule(
            name="onedrive",
            prefixes=("Projects\\", "Packets\\"),
            style="sharepoint_personal",
            base_url="https://tenant-my.sharepoint.com/personal/alice_example_com",
            plain_extensions=(".bin",),
        ),
        links.LinkRule(
            name="team_site",
            prefixes=("General\\",),
            style="sharepoint_site",
            base_url="https://tenant.sharepoint.com/sites/TeamSite",
            library="Shared Documents",
        ),
        links.LinkRule(
            name="custom_cloud",
            prefixes=("Shared/",),
            style="template",
            base_url="https://cloud.example.com/team",
            folder_url_template="{base}/folders/{quoted_path}",
            file_url_template="{base}/files/{quoted_slash_path}?view=1",
        ),
        links.LinkRule(
            name="network_share",
            prefixes=("\\\\fileserver",),
            style="plain",
            require_backticks=True,
        ),
    ),
)


def test_repo_reference_shorthands_bare_and_backticked_and_idempotent():
    text = "See N#12, `A#45`, and DOC#9. Skip https://example.com/N#99 and `code N#7`."
    once = links.linkify(text, CONFIG)
    assert "[N#12](https://github.com/alice/notes/issues/12)" in once
    assert "[A#45](https://github.com/acme/analytics/issues/45)" in once
    assert "[DOC#9](https://github.com/acme/docs/issues/9)" in once
    assert "https://example.com/N#99" in once
    assert "`code N#7`" in once
    assert links.linkify(once, CONFIG) == once


def test_path_link_formats_and_plain_extensions():
    assert links.link("General\\", CONFIG) == (
        "[General\\\\](https://tenant.sharepoint.com/sites/TeamSite/Shared%20Documents/Forms/AllItems.aspx"
        "?id=%2Fsites%2FTeamSite%2FShared%20Documents%2FGeneral)"
    )
    assert links.url(r"General\FY26 Plan - Q1 & Q2.docx", CONFIG) == (
        "https://tenant.sharepoint.com/sites/TeamSite/Shared%20Documents/General/"
        "FY26%20Plan%20-%20Q1%20%26%20Q2.docx?web=1"
    )
    assert links.url("Projects\\Alpha\\2026-12-01 - Draft\\", CONFIG) == (
        "https://tenant-my.sharepoint.com/my?id=%2Fpersonal%2Falice_example_com%2FDocuments%2FProjects"
        "%2FAlpha%2F2026-12-01%20-%20Draft"
    )
    assert links.url(r"Projects\Alpha\Draft.docx", CONFIG) == (
        "https://tenant-my.sharepoint.com/personal/alice_example_com/Documents/Projects/Alpha/Draft.docx?web=1"
    )
    # Template rule (forward slashes)
    assert links.url("Shared/Q4 Reports/", CONFIG) == "https://cloud.example.com/team/folders/Shared%2FQ4%20Reports"
    assert links.url("Shared/Q4 Reports/Summary.pdf", CONFIG) == (
        "https://cloud.example.com/team/files/Shared/Q4%20Reports/Summary.pdf?view=1"
    )
    # Plain extensions stay in backticks
    assert links.url(r"Projects\Alpha\archive.zip", CONFIG) is None
    assert links.url(r"Projects\Alpha\tool.bin", CONFIG) is None
    assert links.link(r"Projects\Alpha\archive.zip", CONFIG) == r"`Projects\Alpha\archive.zip`"
    # Plain network share stays in backticks
    share = r"\\fileserver.example.local\Team\Data\table.csv"
    assert links.url(share, CONFIG) is None and links.link(share, CONFIG) == f"`{share}`"


def test_linkify_respects_fences_comments_brackets_and_idempotency():
    text = (
        "Open `General\\Reports\\` and `Projects\\Foo [old]\\Draft.docx`; data in `\\\\fileserver\\Team\\Runs\\`.\n"
        "```\n`General\\Inside a fence\\` and N#1\n```\n"
        "~~~\n`Projects\\Tilde\\`\n~~~\n"
        "<!-- `General\\Hidden\\` N#2 -->"
    )
    once = links.linkify(text, CONFIG)
    assert "[General\\Reports\\\\](https://tenant.sharepoint.com/" in once
    assert "[Projects\\Foo \\[old\\]\\Draft.docx](https://tenant-my.sharepoint.com/" in once
    assert "`\\\\fileserver\\Team\\Runs\\`" in once
    assert "`General\\Inside a fence\\` and N#1" in once
    assert "`Projects\\Tilde\\`" in once
    assert "<!-- `General\\Hidden\\` N#2 -->" in once
    assert links.linkify(once, CONFIG) == once


def test_bare_paths_refused_in_strict_mode_and_warned_otherwise():
    for bare in ("See General\\Reports\\ for it.", "Data is on \\\\fileserver\\Team\\Runs."):
        with pytest.raises(links.BarePathError, match="not in backticks"):
            links.linkify(bare, CONFIG, strict=True)
        warned: list[str] = []
        assert links.linkify(bare, CONFIG, strict=False, warn=warned.append) == bare and warned


def test_links_env_backward_compatibility(tmp_path: Path):
    env_dir = tmp_path / "config" / "env"
    env_dir.mkdir(parents=True)
    (env_dir / "links.env").write_text(
        "ONEDRIVE_URL=https://tenant-my.sharepoint.com/personal/alice_example_com/\n"
        "TEAM_SITE_URL=https://tenant.sharepoint.com/sites/TeamSite\n"
        "PLAIN_PATH_PREFIXES=\\\\fileserver\n"
        "PLAIN_EXTENSIONS=.zip,.tar\n",
        encoding="utf-8",
    )
    loaded = links.load_link_config({"TRACKER_WORKSPACE_ROOT": str(tmp_path)})
    assert links.url(r"Projects\Demo\Notes.docx", loaded).endswith("/Documents/Projects/Demo/Notes.docx?web=1")
    assert links.url(r"General\Guide.pdf", loaded).endswith("/Shared%20Documents/General/Guide.pdf?web=1")
    assert links.url(r"Projects\Demo\bundle.zip", loaded) is None
    with pytest.raises(links.BarePathError):
        links.linkify(r"Check \\fileserver\Team now", loaded)

    # Unedited placeholder URL is ignored
    (env_dir / "links.env").write_text("ONEDRIVE_URL=https://t/personal/<your-id>\n", encoding="utf-8")
    loaded2 = links.load_link_config({"TRACKER_WORKSPACE_ROOT": str(tmp_path)})
    assert loaded2.rules == ()


def test_multiline_html_comments_preserved_untouched():
    text = (
        "Before N#12.\n"
        "<!--\n"
        "Ignore N#99 and `Projects\\Secret\\File.docx` and General\\Bare\\Path\n"
        "-->\n"
        "After `A#5`."
    )
    out = links.linkify(text, CONFIG)
    assert "[N#12](https://github.com/alice/notes/issues/12)" in out
    assert "[A#5](https://github.com/acme/analytics/issues/5)" in out
    assert "Ignore N#99 and `Projects\\Secret\\File.docx` and General\\Bare\\Path" in out
    assert links.linkify(out, CONFIG) == out

