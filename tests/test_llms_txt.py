from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import subprocess

REPO_ROOT = Path(__file__).resolve().parent.parent
LLMS_TXT = REPO_ROOT / "llms.txt"
README_MD = REPO_ROOT / "README.md"
BUILD_PAGES_PATH = REPO_ROOT / "tools" / "build_pages.py"

_spec = importlib.util.spec_from_file_location("build_pages", BUILD_PAGES_PATH)
assert _spec is not None and _spec.loader is not None
build_pages = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_pages)

BASE_URL = build_pages.BASE_URL
SAME_ORIGIN_RAW_RE = re.compile(
    rf"{re.escape(BASE_URL)}/raw/[^\s)>`\"']+"
)
MD_LINK_SAME_ORIGIN_RE = re.compile(
    rf"\[[^\]]+\]\({re.escape(BASE_URL)}/[^)]+\)"
)
MD_LINK_RAW_RE = re.compile(
    r"\[[^\]]+\]\(https://raw\.githubusercontent\.com/[^)]+\)"
)


def _git_tracked_files() -> set[str]:
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    return {
        entry.decode("utf-8")
        for entry in result.stdout.split(b"\0")
        if entry
    }


def test_llms_txt_covers_every_tracked_file_without_drift() -> None:
    content = LLMS_TXT.read_text(encoding="utf-8")
    assert "raw.githubusercontent.com" not in content, (
        "llms.txt must use same-origin GitHub Pages raw/ URLs, not raw.githubusercontent.com"
    )

    found = SAME_ORIGIN_RAW_RE.findall(content)
    assert found, f"llms.txt contains no {BASE_URL}/raw/ file URLs"

    seen: set[str] = set()
    duplicates: set[str] = set()
    for url in found:
        if url in seen:
            duplicates.add(url)
        seen.add(url)
    assert not duplicates, f"llms.txt contains duplicate entries: {sorted(duplicates)}"

    expected = {
        build_pages.raw_url(path)
        for path in (_git_tracked_files() - {"llms.txt"})
    }
    missing = sorted(expected - seen)
    extra = sorted(seen - expected)
    assert not missing and not extra, (
        f"llms.txt is out of sync with git-tracked files "
        f"(missing={missing}, extra={extra})"
    )


def test_llms_txt_uses_visible_literal_urls() -> None:
    content = LLMS_TXT.read_text(encoding="utf-8")
    wrapped_pages = MD_LINK_SAME_ORIGIN_RE.findall(content)
    wrapped_raw = MD_LINK_RAW_RE.findall(content)
    assert wrapped_pages == [] and wrapped_raw == [], (
        f"llms.txt must list bare literal URLs instead of Markdown links: "
        f"{wrapped_pages + wrapped_raw}"
    )


def test_llms_txt_and_readme_expose_same_origin_bundles() -> None:
    llms_text = LLMS_TXT.read_text(encoding="utf-8")
    readme_text = README_MD.read_text(encoding="utf-8")

    required_urls = (
        f"{BASE_URL}/llms.txt",
        f"{BASE_URL}/llms-docs.txt",
        f"{BASE_URL}/llms-full.txt",
        f"{BASE_URL}/llms-docs.html",
    )
    for url in required_urls:
        assert url in llms_text, f"llms.txt is missing literal URL: {url}"
        assert url in readme_text, f"README.md is missing literal URL: {url}"

    for rel_name in ("llms.txt", "llms-docs.txt", "llms-full.txt"):
        assert re.search(rf"\]\(\s*(?:\./)?{re.escape(rel_name)}\s*\)", readme_text) is None, (
            f"README.md must not hide {rel_name} behind a relative Markdown link"
        )


def test_build_pages_outputs_bundles_mirrors_and_sitemap(tmp_path: Path) -> None:
    build_pages.build(REPO_ROOT, tmp_path)

    for rel in (
        ".nojekyll",
        "index.html",
        "robots.txt",
        "sitemap.xml",
        "llms.txt",
        "llms-docs.txt",
        "llms-full.txt",
        "llms-docs.html",
    ):
        assert (tmp_path / rel).is_file(), f"Missing generated file: {rel}"

    tracked = _git_tracked_files()
    for rel in tracked:
        mirror_rel = build_pages.safe_raw_relpath(rel)
        assert (tmp_path / mirror_rel).is_file(), f"Missing raw mirror for {rel}: {mirror_rel}"

    # Verify no dot-prefixed segments exist under raw/
    raw_root = tmp_path / "raw"
    for path in raw_root.rglob("*"):
        assert not path.name.startswith("."), f"Dot-prefixed path leaked into raw/: {path}"

    # Explicit dotfile mapping checks
    for src_rel, expected_mirror in (
        (".env.example", "raw/dot_env.example.txt"),
        (".gitignore", "raw/dot_gitignore.txt"),
        (".github/workflows/ci.yml", "raw/dot_github/workflows/ci.yml.txt"),
        (".github/workflows/pages.yml", "raw/dot_github/workflows/pages.yml.txt"),
    ):
        if (REPO_ROOT / src_rel).is_file():
            assert (tmp_path / expected_mirror).is_file(), f"Missing {expected_mirror}"

    docs_bundle = (tmp_path / "llms-docs.txt").read_text(encoding="utf-8")
    for doc_rel in build_pages.CORE_DOC_FILES:
        assert f"================ FILE: {doc_rel} ================" in docs_bundle

    full_bundle = (tmp_path / "llms-full.txt").read_text(encoding="utf-8")
    full_headers = set(full_bundle.splitlines())
    assert "================ FILE: docker-compose.yml ================" in full_headers
    assert "================ FILE: services/coach-mcp/server.py ================" in full_headers
    assert "================ FILE: tools/build_pages.py ================" in full_headers
    assert "================ FILE: llms.txt ================" not in full_headers

    sitemap = (tmp_path / "sitemap.xml").read_text(encoding="utf-8")
    assert f"<loc>{BASE_URL}/</loc>" in sitemap
    assert f"<loc>{BASE_URL}/llms-docs.html</loc>" in sitemap
    for html_rel in (
        "AGENTS.html",
        "ROADMAP.html",
        "docs/homelab-context.html",
        "docs/deployment.html",
        "docs/coach-skill.html",
    ):
        assert (tmp_path / html_rel).is_file(), f"Missing HTML mirror: {html_rel}"
        assert f"<loc>{BASE_URL}/{html_rel}</loc>" in sitemap

    robots = (tmp_path / "robots.txt").read_text(encoding="utf-8")
    assert f"Sitemap: {BASE_URL}/sitemap.xml" in robots
