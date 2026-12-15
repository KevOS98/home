from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import hmac
import html
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qs

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

ACCESS_TOKEN_TTL = 60 * 60 * 24  # 24 hours
REFRESH_TOKEN_TTL = 60 * 60 * 24 * 90  # 90 days
CLIENT_RETENTION_TTL = 60 * 60 * 24 * 90  # 90 days
AUTH_CODE_TTL = 300  # 5 minutes
LOGIN_TX_TTL = 600  # 10 minutes

DEFAULT_PRUNE_INTERVAL_SECONDS = 900  # 15 minutes


def _get_client_ip(request: Request) -> str:
    """Extract real client IP behind Cloudflare Tunnel / reverse proxy headers."""
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


@dataclass
class _LoginRecord:
    failures: deque[float] = field(default_factory=deque)
    locked_until: float = 0.0
    lockout_count: int = 0
    last_seen: float = 0.0


class LoginRateLimiter:
    """Thread-safe in-memory per-IP login failure rate limiter with exponential backoff."""

    def __init__(
        self,
        *,
        max_attempts: int = 5,
        window_seconds: int = 900,
        base_lockout_seconds: int = 900,
        max_lockout_seconds: int = 3600,
        max_tracked_ips: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.base_lockout_seconds = base_lockout_seconds
        self.max_lockout_seconds = max_lockout_seconds
        self.max_tracked_ips = max_tracked_ips
        self._clock = clock
        self._lock = threading.Lock()
        self._records: dict[str, _LoginRecord] = {}

    def _evict_if_needed(self, now: float) -> None:
        if len(self._records) < self.max_tracked_ips:
            return
        stale_ips = [
            ip
            for ip, rec in self._records.items()
            if rec.locked_until <= now and (now - rec.last_seen) > self.window_seconds
        ]
        for ip in stale_ips:
            self._records.pop(ip, None)
        while len(self._records) >= self.max_tracked_ips:
            oldest_ip = min(self._records, key=lambda k: self._records[k].last_seen)
            self._records.pop(oldest_ip, None)

    def check_locked(self, ip: str) -> int:
        """Return remaining lockout seconds for ip, or 0 if not locked."""
        now = self._clock()
        with self._lock:
            rec = self._records.get(ip)
            if rec is None:
                return 0
            if now < rec.locked_until:
                return max(1, math.ceil(rec.locked_until - now))
            return 0

    def record_failure(self, ip: str) -> int:
        """Record a failed login attempt for ip; return lockout seconds if locked, else 0."""
        now = self._clock()
        with self._lock:
            rec = self._records.get(ip)
            if rec is None:
                self._evict_if_needed(now)
                rec = _LoginRecord()
                self._records[ip] = rec

            rec.last_seen = now
            if now < rec.locked_until:
                return max(1, math.ceil(rec.locked_until - now))

            cutoff = now - self.window_seconds
            while rec.failures and rec.failures[0] < cutoff:
                rec.failures.popleft()
            rec.failures.append(now)

            if len(rec.failures) >= self.max_attempts:
                rec.lockout_count += 1
                duration = min(
                    self.max_lockout_seconds,
                    self.base_lockout_seconds * (2 ** (rec.lockout_count - 1)),
                )
                rec.locked_until = now + duration
                rec.failures.clear()
                return int(duration)
            return 0

    def record_success(self, ip: str) -> None:
        """Clear failure history and lockout state for ip after successful login."""
        with self._lock:
            self._records.pop(ip, None)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory global sliding-window rate limiter (e.g. for DCR)."""

    def __init__(
        self,
        *,
        max_requests: int = 10,
        window_seconds: int = 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def allow(self) -> bool:
        """Return True and record a request if under the window cap, else False."""
        now = self._clock()
        with self._lock:
            cutoff = now - self.window_seconds
            while self._timestamps and self._timestamps[0] < cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.max_requests:
                return False
            self._timestamps.append(now)
            return True


class SingleUserSQLiteOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Single-user OAuth 2.1 provider with SQLite persistence and static Bearer fallback."""

    def __init__(
        self,
        db_path: str,
        public_base_url: str,
        admin_password: str,
        static_bearer_token: str | None = None,
        *,
        login_limiter: LoginRateLimiter | None = None,
        register_limiter: SlidingWindowRateLimiter | None = None,
        prune_interval_seconds: int = DEFAULT_PRUNE_INTERVAL_SECONDS,
    ) -> None:
        self.db_path = db_path
        self.public_base_url = public_base_url.rstrip("/")
        self.admin_password = admin_password
        self.static_bearer_token = static_bearer_token or ""
        self.login_limiter = login_limiter or LoginRateLimiter()
        self.register_limiter = register_limiter or SlidingWindowRateLimiter()
        self.prune_interval_seconds = prune_interval_seconds
        self._last_pruned_at = 0.0
        self._prune_lock = threading.Lock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if write and conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._db(write=False) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    created_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS pending_auth (
                    tx_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    redirect_uri_provided_explicitly INTEGER NOT NULL,
                    state TEXT,
                    scopes TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    redirect_uri_provided_explicitly INTEGER NOT NULL,
                    scopes TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS access_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT,
                    expires_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    expires_at INTEGER
                );
                """
            )
            client_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(clients);").fetchall()
            }
            if "created_at" not in client_cols:
                conn.execute("ALTER TABLE clients ADD COLUMN created_at INTEGER;")

        with self._db(write=True) as conn:
            now = time.time()
            conn.execute(
                "UPDATE clients SET created_at = ? WHERE created_at IS NULL",
                (int(now),),
            )
            self._prune_expired_in_conn(conn, now, force=True)

        with self._db(write=False) as conn:
            conn.execute("PRAGMA optimize;")

    def _prune_expired_in_conn(
        self, conn: sqlite3.Connection, now: float, *, force: bool = False
    ) -> dict[str, int]:
        """Prune expired OAuth artifacts inside an active write connection, throttled by prune_interval_seconds."""
        with self._prune_lock:
            if not force and (now - self._last_pruned_at) < self.prune_interval_seconds:
                return {}
            self._last_pruned_at = now

        now_int = int(now)
        counts = {
            "pending_auth": conn.execute(
                "DELETE FROM pending_auth WHERE expires_at < ?", (now_int,)
            ).rowcount,
            "auth_codes": conn.execute(
                "DELETE FROM auth_codes WHERE expires_at < ?", (now,)
            ).rowcount,
            "access_tokens": conn.execute(
                "DELETE FROM access_tokens WHERE expires_at IS NOT NULL AND expires_at < ?",
                (now_int,),
            ).rowcount,
            "refresh_tokens": conn.execute(
                "DELETE FROM refresh_tokens WHERE expires_at IS NOT NULL AND expires_at < ?",
                (now_int,),
            ).rowcount,
        }
        counts["clients"] = conn.execute(
            """
            DELETE FROM clients
            WHERE created_at IS NOT NULL
              AND created_at < ?
              AND NOT EXISTS (SELECT 1 FROM access_tokens WHERE access_tokens.client_id = clients.client_id)
              AND NOT EXISTS (SELECT 1 FROM refresh_tokens WHERE refresh_tokens.client_id = clients.client_id)
              AND NOT EXISTS (SELECT 1 FROM auth_codes WHERE auth_codes.client_id = clients.client_id)
              AND NOT EXISTS (SELECT 1 FROM pending_auth WHERE pending_auth.client_id = clients.client_id)
            """,
            (now_int - CLIENT_RETENTION_TTL,),
        ).rowcount
        return counts

    def prune_expired(self, now: float | None = None) -> dict[str, int]:
        """Force immediate cleanup of expired pending_auth, auth_codes, access_tokens, and refresh_tokens."""
        ts = time.time() if now is None else now
        with self._db(write=True) as conn:
            return self._prune_expired_in_conn(conn, ts, force=True)

    def _get_client_sync(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT data FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
            if not row:
                return None
            return OAuthClientInformationFull.model_validate_json(row["data"])

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return await asyncio.to_thread(self._get_client_sync, client_id)

    def _register_client_sync(self, client_info: OAuthClientInformationFull) -> None:
        now = time.time()
        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, now)
            conn.execute(
                "INSERT OR REPLACE INTO clients (client_id, data, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), int(now)),
            )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("Missing client_id during registration")
        if not self.register_limiter.allow():
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Too many client registration requests. Try again later.",
            )
        await asyncio.to_thread(self._register_client_sync, client_info)

    def _authorize_sync(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        tx_id = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, float(now))
            conn.execute("DELETE FROM pending_auth WHERE expires_at < ?", (now,))
            conn.execute(
                """
                INSERT INTO pending_auth (
                    tx_id, client_id, redirect_uri, redirect_uri_provided_explicitly,
                    state, scopes, code_challenge, resource, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx_id,
                    client.client_id,
                    str(params.redirect_uri),
                    1 if params.redirect_uri_provided_explicitly else 0,
                    params.state,
                    json.dumps(list(params.scopes or [])),
                    params.code_challenge,
                    getattr(params, "resource", None),
                    now + LOGIN_TX_TTL,
                ),
            )
        return f"{self.public_base_url}/login?tx={tx_id}"

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        return await asyncio.to_thread(self._authorize_sync, client, params)

    def has_pending_tx(self, tx_id: str) -> bool:
        if not tx_id:
            return False
        with self._db() as conn:
            row = conn.execute(
                "SELECT 1 FROM pending_auth WHERE tx_id = ? AND expires_at >= ?",
                (tx_id, int(time.time())),
            ).fetchone()
            return row is not None

    def approve_tx(self, tx_id: str) -> str | None:
        now = time.time()
        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, now)
            row = conn.execute(
                "SELECT * FROM pending_auth WHERE tx_id = ? AND expires_at >= ?",
                (tx_id, int(now)),
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM pending_auth WHERE tx_id = ?", (tx_id,))
            code = secrets.token_urlsafe(32)
            conn.execute(
                """
                INSERT INTO auth_codes (
                    code, client_id, redirect_uri, redirect_uri_provided_explicitly,
                    scopes, code_challenge, resource, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code,
                    row["client_id"],
                    row["redirect_uri"],
                    row["redirect_uri_provided_explicitly"],
                    row["scopes"],
                    row["code_challenge"],
                    row["resource"],
                    now + AUTH_CODE_TTL,
                ),
            )
            return construct_redirect_uri(row["redirect_uri"], code=code, state=row["state"])

    def _load_authorization_code_sync(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM auth_codes WHERE code = ?", (authorization_code,)
            ).fetchone()
        if not row:
            return None
        if row["client_id"] != client.client_id or row["expires_at"] < time.time():
            with self._db(write=True) as conn:
                conn.execute("DELETE FROM auth_codes WHERE code = ?", (authorization_code,))
            return None
        return AuthorizationCode(
            code=row["code"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["redirect_uri_provided_explicitly"]),
            resource=row["resource"],
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return await asyncio.to_thread(
            self._load_authorization_code_sync, client, authorization_code
        )

    def _exchange_authorization_code_sync(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        now = int(time.time())
        access_token = secrets.token_urlsafe(48)
        refresh_token = secrets.token_urlsafe(48)
        scopes = list(authorization_code.scopes or [])
        resource = getattr(authorization_code, "resource", None)

        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, float(now))
            conn.execute("DELETE FROM auth_codes WHERE code = ?", (authorization_code.code,))
            conn.execute(
                """
                INSERT INTO access_tokens (token, client_id, scopes, resource, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (access_token, client.client_id, json.dumps(scopes), resource, now + ACCESS_TOKEN_TTL),
            )
            conn.execute(
                """
                INSERT INTO refresh_tokens (token, client_id, scopes, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (refresh_token, client.client_id, json.dumps(scopes), now + REFRESH_TOKEN_TTL),
            )

        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=refresh_token,
            scope=" ".join(scopes) if scopes else None,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return await asyncio.to_thread(
            self._exchange_authorization_code_sync, client, authorization_code
        )

    def _load_refresh_token_sync(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM refresh_tokens WHERE token = ?", (refresh_token,)
            ).fetchone()
        if not row:
            return None
        if row["client_id"] != client.client_id or (
            row["expires_at"] is not None and row["expires_at"] < int(time.time())
        ):
            with self._db(write=True) as conn:
                conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (refresh_token,))
            return None
        return RefreshToken(
            token=row["token"],
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        return await asyncio.to_thread(
            self._load_refresh_token_sync, client, refresh_token
        )

    def _exchange_refresh_token_sync(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        now = int(time.time())
        new_scopes = scopes or list(refresh_token.scopes or [])
        new_access = secrets.token_urlsafe(48)
        new_refresh = secrets.token_urlsafe(48)

        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, float(now))
            conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (refresh_token.token,))
            conn.execute(
                """
                INSERT INTO access_tokens (token, client_id, scopes, resource, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    new_access,
                    client.client_id,
                    json.dumps(new_scopes),
                    f"{self.public_base_url}/mcp",
                    now + ACCESS_TOKEN_TTL,
                ),
            )
            conn.execute(
                """
                INSERT INTO refresh_tokens (token, client_id, scopes, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (new_refresh, client.client_id, json.dumps(new_scopes), now + REFRESH_TOKEN_TTL),
            )

        return OAuthToken(
            access_token=new_access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=new_refresh,
            scope=" ".join(new_scopes) if new_scopes else None,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        return await asyncio.to_thread(
            self._exchange_refresh_token_sync, client, refresh_token, scopes
        )

    def _load_access_token_sync(self, token: str) -> AccessToken | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM access_tokens WHERE token = ?", (token,)
            ).fetchone()
        if not row:
            return None
        if row["expires_at"] is not None and row["expires_at"] < int(time.time()):
            with self._db(write=True) as conn:
                conn.execute("DELETE FROM access_tokens WHERE token = ?", (token,))
            return None
        return AccessToken(
            token=row["token"],
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.static_bearer_token and hmac.compare_digest(token, self.static_bearer_token):
            return AccessToken(
                token=token,
                client_id="static-bearer",
                scopes=[],
                expires_at=None,
                resource=f"{self.public_base_url}/mcp",
            )
        return await asyncio.to_thread(self._load_access_token_sync, token)

    def _revoke_token_sync(self, token: AccessToken | RefreshToken) -> None:
        with self._db(write=True) as conn:
            self._prune_expired_in_conn(conn, time.time())
            conn.execute("DELETE FROM access_tokens WHERE token = ?", (token.token,))
            conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (token.token,))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await asyncio.to_thread(self._revoke_token_sync, token)


def build_oauth_config() -> tuple[SingleUserSQLiteOAuthProvider, AuthSettings]:
    base_url = os.environ["PUBLIC_BASE_URL"].rstrip("/")
    admin_password = os.environ["OAUTH_ADMIN_PASSWORD"]
    db_path = os.environ.get("OAUTH_DB_PATH", "/oauth/oauth.db")
    static_token = os.environ.get("MCP_BEARER_TOKEN", "")

    if not admin_password:
        raise RuntimeError("OAUTH_ADMIN_PASSWORD must be set and non-empty")

    provider = SingleUserSQLiteOAuthProvider(
        db_path=db_path,
        public_base_url=base_url,
        admin_password=admin_password,
        static_bearer_token=static_token,
    )
    auth_settings = AuthSettings(
        issuer_url=AnyHttpUrl(base_url),
        resource_server_url=AnyHttpUrl(f"{base_url}/mcp"),
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    return provider, auth_settings


def _render_login_html(tx_id: str, error: str = "") -> str:
    safe_tx = html.escape(tx_id, quote=True)
    err_html = f'<p style="color:#c0392b;">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize MCP Access</title></head>
<body style="font-family:system-ui,sans-serif;max-width:360px;margin:64px auto;padding:0 16px;">
  <h2>Authorize MCP Client</h2>
  {err_html}
  <form method="post" action="/login">
    <input type="hidden" name="tx" value="{safe_tx}" />
    <label for="pw">Admin Passphrase</label><br />
    <input id="pw" name="password" type="password" autofocus required
           style="width:100%;padding:8px;margin:8px 0 14px;box-sizing:border-box;" />
    <button type="submit" style="width:100%;padding:10px;cursor:pointer;">Approve</button>
  </form>
</body>
</html>"""


def register_login_route(mcp, provider: SingleUserSQLiteOAuthProvider) -> None:
    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def oauth_login(request: Request):
        if request.method == "GET":
            tx = request.query_params.get("tx", "")
            if not await asyncio.to_thread(provider.has_pending_tx, tx):
                return HTMLResponse("Invalid or expired authorization request.", status_code=400)
            return HTMLResponse(_render_login_html(tx))

        client_ip = _get_client_ip(request)
        body = (await request.body()).decode("utf-8", errors="ignore")
        form = parse_qs(body)
        tx = form.get("tx", [""])[0]
        password = form.get("password", [""])[0]

        retry_after = provider.login_limiter.check_locked(client_ip)
        if retry_after > 0:
            return HTMLResponse(
                _render_login_html(tx, "Too many failed attempts. Try again later."),
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        if not await asyncio.to_thread(provider.has_pending_tx, tx):
            return HTMLResponse("Invalid or expired authorization request.", status_code=400)

        if not hmac.compare_digest(password, provider.admin_password):
            lockout = provider.login_limiter.record_failure(client_ip)
            if lockout > 0:
                return HTMLResponse(
                    _render_login_html(tx, "Too many failed attempts. Try again later."),
                    status_code=429,
                    headers={"Retry-After": str(lockout)},
                )
            return HTMLResponse(
                _render_login_html(tx, "Invalid passphrase. Try again."), status_code=401
            )

        provider.login_limiter.record_success(client_ip)
        redirect_url = await asyncio.to_thread(provider.approve_tx, tx)
        if not redirect_url:
            return HTMLResponse("Authorization request expired.", status_code=400)
        return RedirectResponse(url=redirect_url, status_code=302)
