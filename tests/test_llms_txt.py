from __future__ import annotations

from pathlib import Path
import re
import subprocess

REPO_ROOT = Path(__file__).resolve().parent.parent
LLMS_TXT = REPO_ROOT / "llms.txt"
README_MD = REPO_ROOT / "README.md"

RAW_URL_RE = re.compile(
    r"https://raw\.githubusercontent\.com/([^/\s]+)/([^/\s]+)/main/([^\s)>`\"']+)"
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


def _parse_llms_entries() -> tuple[set[tuple[str, str]], list[str]]:
    content = LLMS_TXT.read_text(encoding="utf-8")
    matches = RAW_URL_RE.findall(content)
    repos = {(owner, repo) for owner, repo, _ in matches}
    paths = [path for _, _, path in matches]
    return repos, paths


def test_llms_txt_covers_every_tracked_file_without_drift() -> None:
    repos, paths = _parse_llms_entries()
    assert paths, "llms.txt contains no raw.githubusercontent.com file URLs"
    assert len(repos) == 1, f"llms.txt must reference a single owner/repo, got: {sorted(repos)}"

    seen: set[str] = set()
    duplicates: set[str] = set()
    for path in paths:
        if path in seen:
            duplicates.add(path)
        seen.add(path)
    assert not duplicates, f"llms.txt contains duplicate entries: {sorted(duplicates)}"

    expected = _git_tracked_files() - {"llms.txt"}
    missing = sorted(expected - seen)
    extra = sorted(seen - expected)
    assert not missing and not extra, (
        f"llms.txt is out of sync with git-tracked files "
        f"(missing={missing}, extra={extra})"
    )


def test_llms_txt_uses_visible_literal_urls() -> None:
    content = LLMS_TXT.read_text(encoding="utf-8")
    wrapped = MD_LINK_RAW_RE.findall(content)
    assert wrapped == [], (
        f"llms.txt must list bare literal raw URLs instead of Markdown links: {wrapped}"
    )


def test_readme_prints_literal_llms_txt_urls() -> None:
    repos, _ = _parse_llms_entries()
    assert len(repos) == 1, f"llms.txt must reference a single owner/repo, got: {sorted(repos)}"
    owner, repo = next(iter(repos))

    readme = README_MD.read_text(encoding="utf-8")
    pages_url = f"https://{owner.lower()}.github.io/{repo.lower()}/llms.txt"
    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/main/llms.txt"

    assert pages_url in readme.lower(), f"README.md is missing literal Pages URL: {pages_url}"
    assert raw_url in readme, f"README.md is missing literal raw URL: {raw_url}"
    assert re.search(r"\]\(\s*(?:\./)?llms\.txt\s*\)", readme) is None, (
        "README.md must not hide llms.txt behind a relative Markdown link"
    )
