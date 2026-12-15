from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import time

from mcp.server.auth.provider import AuthorizationParams, RegistrationError
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.fastmcp import FastMCP
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl
import pytest
from starlette.testclient import TestClient

from mcp_oauth import (
    CLIENT_RETENTION_TTL,
    LoginRateLimiter,
    SingleUserSQLiteOAuthProvider,
    SlidingWindowRateLimiter,
    register_login_route,
)


def _make_provider(
    tmp_dir: Path,
    *,
    login_limiter: LoginRateLimiter | None = None,
    register_limiter: SlidingWindowRateLimiter | None = None,
    prune_interval_seconds: int = 900,
) -> SingleUserSQLiteOAuthProvider:
    return SingleUserSQLiteOAuthProvider(
        db_path=str(tmp_dir / "oauth.db"),
        public_base_url="https://coach.test",
        admin_password="secret-passphrase",
        static_bearer_token="static-test-token",
        login_limiter=login_limiter,
        register_limiter=register_limiter,
        prune_interval_seconds=prune_interval_seconds,
    )


def _make_client(client_id: str = "client-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyHttpUrl("https://app.example/callback")],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post",
    )


def test_oauth_full_async_lifecycle_and_static_bearer(temp_db_dir: Path) -> None:
    provider = _make_provider(temp_db_dir)
    client = _make_client()

    async def scenario() -> None:
        await provider.register_client(client)
        loaded_client = await provider.get_client("client-1")
        assert loaded_client is not None
        assert loaded_client.client_id == "client-1"

        login_url = await provider.authorize(
            client,
            AuthorizationParams(
                state="st-1",
                scopes=["read", "write"],
                code_challenge="challenge-abc",
                redirect_uri=AnyHttpUrl("https://app.example/callback"),
                redirect_uri_provided_explicitly=True,
                resource="https://coach.test/mcp",
            ),
        )
        assert login_url.startswith("https://coach.test/login?tx=")
        tx_id = login_url.split("tx=", 1)[1]
        assert provider.has_pending_tx(tx_id) is True

        redirect_url = provider.approve_tx(tx_id)
        assert redirect_url is not None
        assert "code=" in redirect_url
        assert "state=st-1" in redirect_url
        code = redirect_url.split("code=", 1)[1].split("&", 1)[0]

        auth_code = await provider.load_authorization_code(client, code)
        assert auth_code is not None
        assert auth_code.code == code

        tok = await provider.exchange_authorization_code(client, auth_code)
        assert tok.access_token
        assert tok.refresh_token

        access = await provider.load_access_token(tok.access_token)
        assert access is not None
        assert access.client_id == "client-1"

        refresh = await provider.load_refresh_token(client, tok.refresh_token)
        assert refresh is not None

        tok2 = await provider.exchange_refresh_token(client, refresh, ["read"])
        assert tok2.access_token != tok.access_token
        assert await provider.load_refresh_token(client, tok.refresh_token) is None

        access2 = await provider.load_access_token(tok2.access_token)
        assert access2 is not None
        await provider.revoke_token(access2)
        assert await provider.load_access_token(tok2.access_token) is None

        static_tok = await provider.load_access_token("static-test-token")
        assert static_tok is not None
        assert static_tok.client_id == "static-bearer"

    asyncio.run(scenario())


def test_oauth_prunes_expired_rows_and_preserves_valid_rows(temp_db_dir: Path) -> None:
    provider = _make_provider(temp_db_dir, prune_interval_seconds=0)
    now = int(time.time())

    conn = sqlite3.connect(provider.db_path)
    try:
        conn.execute(
            """
            INSERT INTO pending_auth VALUES
              ('tx-exp', 'c1', 'https://app.example/cb', 1, 's', '[]', 'ch', NULL, ?),
              ('tx-ok',  'c1', 'https://app.example/cb', 1, 's', '[]', 'ch', NULL, ?)
            """,
            (now - 10, now + 300),
        )
        conn.execute(
            """
            INSERT INTO auth_codes VALUES
              ('code-exp', 'c1', 'https://app.example/cb', 1, '[]', 'ch', NULL, ?),
              ('code-ok',  'c1', 'https://app.example/cb', 1, '[]', 'ch', NULL, ?)
            """,
            (now - 10.0, now + 300.0),
        )
        conn.execute(
            """
            INSERT INTO access_tokens VALUES
              ('at-exp',  'c1', '[]', NULL, ?),
              ('at-ok',   'c1', '[]', NULL, ?),
              ('at-perm', 'c1', '[]', NULL, NULL)
            """,
            (now - 10, now + 300),
        )
        conn.execute(
            """
            INSERT INTO refresh_tokens VALUES
              ('rt-exp',  'c1', '[]', ?),
              ('rt-ok',   'c1', '[]', ?),
              ('rt-perm', 'c1', '[]', NULL)
            """,
            (now - 10, now + 300),
        )
        conn.commit()
    finally:
        conn.close()

    counts = provider.prune_expired(now=float(now))
    assert counts == {
        "pending_auth": 1,
        "auth_codes": 1,
        "access_tokens": 1,
        "refresh_tokens": 1,
        "clients": 0,
    }

    conn = sqlite3.connect(provider.db_path)
    try:
        assert [r[0] for r in conn.execute("SELECT tx_id FROM pending_auth").fetchall()] == ["tx-ok"]
        assert [r[0] for r in conn.execute("SELECT code FROM auth_codes").fetchall()] == ["code-ok"]
        assert sorted(r[0] for r in conn.execute("SELECT token FROM access_tokens").fetchall()) == [
            "at-ok",
            "at-perm",
        ]
        assert sorted(r[0] for r in conn.execute("SELECT token FROM refresh_tokens").fetchall()) == [
            "rt-ok",
            "rt-perm",
        ]
    finally:
        conn.close()


def test_login_rate_limiter_per_ip_exponential_backoff_and_reset(
    temp_db_dir: Path,
) -> None:
    fake_now = [1000.0]
    limiter = LoginRateLimiter(
        max_attempts=5,
        window_seconds=900,
        base_lockout_seconds=900,
        max_lockout_seconds=3600,
        clock=lambda: fake_now[0],
    )
    provider = _make_provider(temp_db_dir, login_limiter=limiter)
    client = _make_client()

    auth_settings = AuthSettings(
        issuer_url=AnyHttpUrl("https://coach.test"),
        resource_server_url=AnyHttpUrl("https://coach.test/mcp"),
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    mcp = FastMCP("test-oauth", stateless_http=True, auth_server_provider=provider, auth=auth_settings)
    register_login_route(mcp, provider)
    app = mcp.streamable_http_app()

    async def _seed_tx() -> str:
        await provider.register_client(client)
        url = await provider.authorize(
            client,
            AuthorizationParams(
                state="s1",
                scopes=[],
                code_challenge="ch",
                redirect_uri=AnyHttpUrl("https://app.example/callback"),
                redirect_uri_provided_explicitly=True,
            ),
        )
        return url.split("tx=", 1)[1]

    tx = asyncio.run(_seed_tx())

    with TestClient(app) as http:
        assert http.get("/login?tx=bad-tx").status_code == 400
        assert http.get(f"/login?tx={tx}").status_code == 200

        # 4 wrong password attempts -> 401; 5th attempt -> 429 (900s lockout)
        for idx in range(4):
            resp = http.post(
                "/login",
                data={"tx": tx, "password": "wrong"},
                headers={"CF-Connecting-IP": "1.2.3.4"},
            )
            assert resp.status_code == 401, idx

        locked = http.post(
            "/login",
            data={"tx": tx, "password": "wrong"},
            headers={"CF-Connecting-IP": "1.2.3.4"},
        )
        assert locked.status_code == 429
        assert locked.headers["retry-after"] == "900"

        # Even correct password is blocked while locked for that IP
        still_locked = http.post(
            "/login",
            data={"tx": tx, "password": "secret-passphrase"},
            headers={"CF-Connecting-IP": "1.2.3.4"},
        )
        assert still_locked.status_code == 429

        # Different IP (via X-Forwarded-For) is NOT locked
        other_ip = http.post(
            "/login",
            data={"tx": tx, "password": "wrong"},
            headers={"X-Forwarded-For": "9.8.7.6, 10.0.0.1"},
        )
        assert other_ip.status_code == 401

        # Advance past first 900s lockout -> second wave triggers 1800s backoff
        fake_now[0] += 901.0
        for _ in range(4):
            assert (
                http.post(
                    "/login",
                    data={"tx": tx, "password": "wrong"},
                    headers={"CF-Connecting-IP": "1.2.3.4"},
                ).status_code
                == 401
            )
        second_lock = http.post(
            "/login",
            data={"tx": tx, "password": "wrong"},
            headers={"CF-Connecting-IP": "1.2.3.4"},
        )
        assert second_lock.status_code == 429
        assert second_lock.headers["retry-after"] == "1800"

        # Advance past 1800s lockout and log in successfully -> clears failure/backoff state
        fake_now[0] += 1801.0
        ok_resp = http.post(
            "/login",
            data={"tx": tx, "password": "secret-passphrase"},
            headers={"CF-Connecting-IP": "1.2.3.4"},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 302
        assert ok_resp.headers["location"].startswith("https://app.example/callback?code=")

        # After reset, it takes a full 5 failures again (and base lockout resets to 900s)
        tx2 = asyncio.run(_seed_tx())
        for _ in range(4):
            assert (
                http.post(
                    "/login",
                    data={"tx": tx2, "password": "wrong"},
                    headers={"CF-Connecting-IP": "1.2.3.4"},
                ).status_code
                == 401
            )
        reset_lock = http.post(
            "/login",
            data={"tx": tx2, "password": "wrong"},
            headers={"CF-Connecting-IP": "1.2.3.4"},
        )
        assert reset_lock.status_code == 429
        assert reset_lock.headers["retry-after"] == "900"


def test_register_client_sliding_window_rate_limit(temp_db_dir: Path) -> None:
    fake_now = [500.0]
    reg_limiter = SlidingWindowRateLimiter(
        max_requests=2,
        window_seconds=3600,
        clock=lambda: fake_now[0],
    )
    provider = _make_provider(temp_db_dir, register_limiter=reg_limiter)

    async def scenario() -> None:
        await provider.register_client(_make_client("c1"))
        await provider.register_client(_make_client("c2"))
        with pytest.raises(RegistrationError):
            await provider.register_client(_make_client("c3"))

        fake_now[0] += 3601.0
        await provider.register_client(_make_client("c3"))
        assert await provider.get_client("c3") is not None

    asyncio.run(scenario())


def test_oauth_migrates_clients_created_at_and_prunes_stale_unreferenced_clients(
    temp_db_dir: Path,
) -> None:
    db_path = temp_db_dir / "legacy_oauth.db"
    legacy_conn = sqlite3.connect(str(db_path))
    try:
        legacy_conn.executescript(
            """
            CREATE TABLE clients (
                client_id TEXT PRIMARY KEY,
                data TEXT NOT NULL
            );
            """
        )
        legacy_conn.execute(
            "INSERT INTO clients (client_id, data) VALUES (?, ?)",
            ("legacy-client", _make_client("legacy-client").model_dump_json()),
        )
        legacy_conn.commit()
    finally:
        legacy_conn.close()

    provider = SingleUserSQLiteOAuthProvider(
        db_path=str(db_path),
        public_base_url="https://coach.test",
        admin_password="secret-passphrase",
        prune_interval_seconds=0,
    )

    now = int(time.time())
    old_ts = now - CLIENT_RETENTION_TTL - 60
    fresh_ts = now - CLIENT_RETENTION_TTL + 600

    # Verify created_at column added and legacy row backfilled
    check_conn = sqlite3.connect(str(db_path))
    try:
        cols = {r[1] for r in check_conn.execute("PRAGMA table_info(clients);").fetchall()}
        assert "created_at" in cols
        legacy_created = check_conn.execute(
            "SELECT created_at FROM clients WHERE client_id = 'legacy-client'"
        ).fetchone()[0]
        assert isinstance(legacy_created, int) and legacy_created > 0

        for cid, ts in (
            ("stale-orphan", old_ts),
            ("stale-with-access", old_ts),
            ("stale-with-refresh", old_ts),
            ("stale-with-code", old_ts),
            ("stale-with-pending", old_ts),
            ("stale-expired-tok", old_ts),
            ("recent-orphan", fresh_ts),
        ):
            check_conn.execute(
                "INSERT INTO clients (client_id, data, created_at) VALUES (?, ?, ?)",
                (cid, _make_client(cid).model_dump_json(), ts),
            )

        check_conn.execute(
            "INSERT INTO access_tokens VALUES ('at-active', 'stale-with-access', '[]', NULL, ?)",
            (now + 300,),
        )
        check_conn.execute(
            "INSERT INTO refresh_tokens VALUES ('rt-active', 'stale-with-refresh', '[]', ?)",
            (now + 300,),
        )
        check_conn.execute(
            "INSERT INTO auth_codes VALUES ('ac-active', 'stale-with-code', 'https://app.example/cb', 1, '[]', 'ch', NULL, ?)",
            (float(now + 300),),
        )
        check_conn.execute(
            "INSERT INTO pending_auth VALUES ('tx-active', 'stale-with-pending', 'https://app.example/cb', 1, 's', '[]', 'ch', NULL, ?)",
            (now + 300,),
        )
        check_conn.execute(
            "INSERT INTO access_tokens VALUES ('at-expired', 'stale-expired-tok', '[]', NULL, ?)",
            (now - 10,),
        )
        check_conn.commit()
    finally:
        check_conn.close()

    counts = provider.prune_expired(now=float(now))
    assert counts["access_tokens"] == 1
    assert counts["clients"] == 2  # stale-orphan + stale-expired-tok

    check_conn = sqlite3.connect(str(db_path))
    try:
        remaining = {
            r[0] for r in check_conn.execute("SELECT client_id FROM clients").fetchall()
        }
    finally:
        check_conn.close()

    assert remaining == {
        "legacy-client",
        "stale-with-access",
        "stale-with-refresh",
        "stale-with-code",
        "stale-with-pending",
        "recent-orphan",
    }
