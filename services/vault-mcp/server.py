import os
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from mcp_oauth import build_oauth_config, register_login_route

VAULT_ROOT = Path(os.environ.get("VAULT_ROOT", "/data/vault")).resolve()

provider, auth_settings = build_oauth_config()

mcp = FastMCP(
    "vault-mcp",
    stateless_http=True,
    auth_server_provider=provider,
    auth=auth_settings,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    ),
)
register_login_route(mcp, provider)


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request):
    return PlainTextResponse("ok")


def _safe_path(rel_path: str) -> Path:
    candidate = (VAULT_ROOT / rel_path.lstrip("/")).resolve()
    if candidate != VAULT_ROOT and VAULT_ROOT not in candidate.parents:
        raise ValueError("Path escapes vault root.")
    return candidate


def _is_hidden(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts)


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


@mcp.tool()
def list_folders(folder: str = "") -> dict:
    """List non-hidden subdirectories in the vault (or inside a subfolder)."""
    base = _safe_path(folder) if folder else VAULT_ROOT
    if not base.exists():
        return {"folder": folder, "count": 0, "folders": []}
    dirs = sorted(
        str(p.relative_to(VAULT_ROOT))
        for p in base.rglob("*")
        if p.is_dir() and not _is_hidden(p.relative_to(VAULT_ROOT))
    )
    return {"folder": folder, "count": len(dirs), "folders": dirs}


@mcp.tool()
def list_notes(folder: str = "", limit: int = 100, sort_by: str = "name") -> dict:
    """List Markdown notes in the vault (or a subfolder). sort_by accepts 'name' or 'modified'."""
    base = _safe_path(folder) if folder else VAULT_ROOT
    if not base.exists():
        return {"folder": folder, "count": 0, "total": 0, "notes": []}
    paths = [
        p for p in base.rglob("*.md")
        if not _is_hidden(p.relative_to(VAULT_ROOT))
    ]
    if sort_by == "modified":
        paths.sort(key=_safe_mtime, reverse=True)
    else:
        paths.sort()
    results = [str(p.relative_to(VAULT_ROOT)) for p in paths[:limit]]
    return {
        "folder": folder,
        "count": len(results),
        "total": len(paths),
        "notes": results,
    }


@mcp.tool()
def search_notes(query: str, folder: str = "", max_results: int = 20) -> dict:
    """Case-insensitive search across Markdown note titles and contents, newest matches first."""
    base = _safe_path(folder) if folder else VAULT_ROOT
    if not base.exists():
        return {"query": query, "folder": folder, "count": 0, "results": []}
    q = query.lower()
    paths = [
        p for p in base.rglob("*.md")
        if not _is_hidden(p.relative_to(VAULT_ROOT))
    ]
    paths.sort(key=_safe_mtime, reverse=True)
    hits = []
    for p in paths:
        rel = p.relative_to(VAULT_ROOT)
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if q in str(rel).lower() or q in text.lower():
            idx = text.lower().find(q)
            snippet = (
                text[max(0, idx - 80) : idx + 160].replace("\n", " ")
                if idx != -1
                else text[:160].replace("\n", " ")
            )
            hits.append({"path": str(rel), "snippet": snippet})
            if len(hits) >= max_results:
                break
    return {
        "query": query,
        "folder": folder,
        "count": len(hits),
        "results": hits,
    }


@mcp.tool()
def read_note(path: str) -> dict:
    """Read the full contents of a note by its relative path (e.g., 'Inbox/ideas.md')."""
    target = _safe_path(path)
    if not target.is_file():
        return {"error": f"Note not found: {path}"}
    return {
        "path": str(target.relative_to(VAULT_ROOT)),
        "content": target.read_text(encoding="utf-8"),
    }


@mcp.tool()
def write_note(path: str, content: str, overwrite: bool = False) -> dict:
    """Create or overwrite a Markdown note in the vault."""
    target = _safe_path(path)
    if target.exists() and not overwrite:
        return {"error": f"Note already exists: {path}. Pass overwrite=True or use append_note/replace_in_note."}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "status": "written",
        "path": str(target.relative_to(VAULT_ROOT)),
        "bytes": len(content.encode("utf-8")),
    }


@mcp.tool()
def append_note(path: str, text: str) -> dict:
    """Append text to an existing note (creates it if it does not exist)."""
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix = "\n" if target.exists() and target.stat().st_size > 0 else ""
    with target.open("a", encoding="utf-8") as f:
        f.write(prefix + text)
    return {"status": "appended", "path": str(target.relative_to(VAULT_ROOT))}


@mcp.tool()
def replace_in_note(path: str, old_text: str, new_text: str) -> dict:
    """Replace an exact, unique substring inside an existing Markdown note."""
    target = _safe_path(path)
    if not target.is_file():
        return {"error": f"Note not found: {path}"}
    content = target.read_text(encoding="utf-8")
    matches = content.count(old_text)
    if matches == 0:
        return {"error": "old_text not found in note."}
    if matches > 1:
        return {"error": f"old_text matched {matches} times; include more surrounding context for a unique match."}
    updated = content.replace(old_text, new_text, 1)
    target.write_text(updated, encoding="utf-8")
    return {"status": "updated", "path": str(target.relative_to(VAULT_ROOT))}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=True, forwarded_allow_ips="*")
