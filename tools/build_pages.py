#!/usr/bin/env python3
"""Build static GitHub Pages bundle with same-origin llms.txt, bundles, HTML mirrors, and raw txt files."""

from __future__ import annotations

import html
import shutil
import subprocess
import sys
from pathlib import Path

BASE_URL = "https://kevos98.github.io/home"

CORE_DOC_FILES = [
    "README.md",
    "AGENTS.md",
    "ROADMAP.md",
    "docs/homelab-context.md",
    "docs/deployment.md",
    "docs/coach-skill.md",
]


def safe_raw_relpath(rel_path: str) -> str:
    """Map a tracked repo path to a dotfile-safe .txt path under raw/."""
    parts = [f"dot_{p[1:]}" if p.startswith(".") else p for p in Path(rel_path).parts]
    return f"raw/{'/'.join(parts)}.txt"


def raw_url(rel_path: str) -> str:
    return f"{BASE_URL}/{safe_raw_relpath(rel_path)}"


def tracked_files(repo_root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    return sorted(
        entry.decode("utf-8")
        for entry in result.stdout.split(b"\0")
        if entry
    )


def doc_files(repo_root: Path, tracked: list[str]) -> list[str]:
    """Return existing core docs in pinned order, followed by any extra tracked docs/**/*.md."""
    ordered: list[str] = []
    seen: set[str] = set()
    for rel in CORE_DOC_FILES:
        if rel not in seen and (repo_root / rel).is_file():
            ordered.append(rel)
            seen.add(rel)
    for rel in sorted(tracked):
        if (
            rel not in seen
            and rel.startswith("docs/")
            and rel.endswith(".md")
            and (repo_root / rel).is_file()
        ):
            ordered.append(rel)
            seen.add(rel)
    return ordered


def render_html_page(title: str, body_html: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{html.escape(title)}</title>\n"
        "  <style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;line-height:1.5}"
        "nav{background:#f5f5f5;padding:1rem;border-radius:8px;margin-bottom:1.5rem}"
        "nav a{margin-right:1rem;display:inline-block}"
        "pre{white-space:pre-wrap;word-wrap:break-word;background:#fafafa;padding:1rem;border:1px solid #e5e5e5;border-radius:6px}"
        "</style>\n"
        "</head>\n<body>\n"
        f"{body_html}\n"
        "</body>\n</html>\n"
    )


def concat_files(repo_root: Path, paths: list[str], header: str) -> str:
    chunks = [header.rstrip(), ""]
    for rel in paths:
        file_path = repo_root / rel
        if not file_path.is_file():
            continue
        content = file_path.read_text(encoding="utf-8", errors="replace").rstrip()
        chunks.append(f"================ FILE: {rel} ================")
        chunks.append(content)
        chunks.append("")
    return "\n".join(chunks)


def build(repo_root: Path, out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    files = tracked_files(repo_root)

    # 1. Copy llms.txt verbatim to site root
    llms_src = repo_root / "llms.txt"
    if llms_src.is_file():
        shutil.copy2(llms_src, out_dir / "llms.txt")

    # 2. Mirror every tracked file to same-origin raw/<safe-path>.txt (fail on collisions)
    seen_dsts: dict[str, str] = {}
    for rel in files:
        src = repo_root / rel
        if not src.is_file():
            continue
        dst_rel = safe_raw_relpath(rel)
        if dst_rel in seen_dsts:
            raise ValueError(
                f"raw mirror path collision: {seen_dsts[dst_rel]!r} and {rel!r} both map to {dst_rel!r}"
            )
        seen_dsts[dst_rel] = rel
        dst = out_dir / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 3. Generate concatenated same-origin bundles
    docs_present = doc_files(repo_root, files)
    docs_list = "\n".join(f"- {rel}" for rel in docs_present)
    docs_bundle = concat_files(
        repo_root,
        docs_present,
        (
            "# KevOS98/home — Docs Bundle\n"
            f"Index: {BASE_URL}/llms.txt\n"
            f"Full repo bundle: {BASE_URL}/llms-full.txt\n"
            f"Included files ({len(docs_present)}):\n{docs_list}\n"
        ),
    )
    (out_dir / "llms-docs.txt").write_text(docs_bundle, encoding="utf-8")

    full_paths = [p for p in files if p != "llms.txt"]
    full_bundle = concat_files(
        repo_root,
        full_paths,
        (
            "# KevOS98/home — Full Repository Bundle\n"
            f"Index: {BASE_URL}/llms.txt\n"
            f"Docs bundle: {BASE_URL}/llms-docs.txt\n"
            f"Included files: {len(full_paths)}\n"
        ),
    )
    (out_dir / "llms-full.txt").write_text(full_bundle, encoding="utf-8")

    # 4. HTML mirrors for browsers & static crawlers
    nav = (
        "<nav><strong>LLM Context:</strong> "
        '<a href="llms.txt">llms.txt (index)</a>'
        '<a href="llms-docs.txt">llms-docs.txt (all docs)</a>'
        '<a href="llms-full.txt">llms-full.txt (full repo)</a>'
        '<a href="llms-docs.html">llms-docs.html</a>'
        "</nav>"
    )

    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    doc_links_items: list[str] = []
    if "README.md" in docs_present:
        doc_links_items.append(
            f'<li>README.md (<a href="{safe_raw_relpath("README.md")}">raw txt</a>)</li>'
        )
    for rel in docs_present:
        if rel != "README.md" and rel.endswith(".md"):
            html_rel = rel[:-3] + ".html"
            doc_links_items.append(
                f'<li><a href="{html_rel}">{html.escape(rel)}</a> '
                f'(<a href="{safe_raw_relpath(rel)}">raw txt</a>)</li>'
            )
    doc_links = "".join(doc_links_items)
    index_body = (
        f"{nav}"
        "<h1>KevOS98/home</h1>"
        f"<ul>{doc_links}</ul>"
        f"<pre>{html.escape(readme_text)}</pre>"
    )
    (out_dir / "index.html").write_text(
        render_html_page("home | Homelab configuration", index_body), encoding="utf-8"
    )

    (out_dir / "llms-docs.html").write_text(
        render_html_page(
            "KevOS98/home — Docs Bundle",
            f"{nav}<h1>KevOS98/home — Full Docs Bundle</h1><pre>{html.escape(docs_bundle)}</pre>",
        ),
        encoding="utf-8",
    )

    sitemap_urls = [f"{BASE_URL}/", f"{BASE_URL}/llms-docs.html"]
    for rel in docs_present:
        if rel != "README.md" and rel.endswith(".md"):
            html_rel = rel[:-3] + ".html"
            dst = out_dir / html_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            prefix = "../" * (len(Path(html_rel).parts) - 1)
            home_href = prefix or "./"
            text = (repo_root / rel).read_text(encoding="utf-8")
            dst.write_text(
                render_html_page(
                    rel,
                    f'<p><a href="{home_href}">&larr; Home</a> | '
                    f'<a href="{prefix}llms.txt">llms.txt</a> | '
                    f'<a href="{prefix}{safe_raw_relpath(rel)}">raw txt</a></p>'
                    f"<pre>{html.escape(text)}</pre>",
                ),
                encoding="utf-8",
            )
            sitemap_urls.append(f"{BASE_URL}/{html_rel}")

    # 5. sitemap.xml
    url_nodes = "\n".join(f"  <url><loc>{u}</loc></url>" for u in sitemap_urls)
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{url_nodes}\n"
        "</urlset>\n"
    )
    (out_dir / "sitemap.xml").write_text(sitemap, encoding="utf-8")

    # 6. robots.txt
    robots = f"User-agent: *\nAllow: /\nSitemap: {BASE_URL}/sitemap.xml\n"
    (out_dir / "robots.txt").write_text(robots, encoding="utf-8")


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "_site"
    build(root, out)
    print(f"Built GitHub Pages bundle at {out}")
