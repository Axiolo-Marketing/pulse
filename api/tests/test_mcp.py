"""HTTPS MCP server tests.

Eight cases from the plan's Phase 2 "Tests" section:

  1. tools/list returns the 11 tools (with a valid token — RS mode).
  2. Each tool round-trips with a valid admin key and the DB state
     matches expectations (we exercise create + delete here; the rest are
     covered structurally by tools/list shape + auth gating below).
  3. Missing Authorization header → HTTP 401 (RequireAuthMiddleware).
  4. Revoked key → HTTP 401.
  5. Non-member valid key → HTTP 401.
  6. pulse_create_engagement + pulse_import_deck chain creates the
     expected card rows in order.
  7. pulse_upload_attachment then pulse_add_card with the returned path
     links the attachment correctly.
  8. Oversize base64 payload rejected with a too-large error before any
     disk write happens.

Wire protocol: stateless HTTP, no session-id continuation. Each test
sends a single JSON-RPC POST per tool call.

Test infra notes:
  • MCPServer's streamable-HTTP transport needs `mcp.session_manager.run()`
    active while the test's HTTP client is alive. We enter that context
    manager once per test via the `mcp_runtime` fixture.
  • Tools open admin DB sessions via `_open_admin_session`. We monkeypatch
    it to bind through the test's rolled-back connection so mutations are
    visible to the test's `db` session AND wiped at teardown.
  • The streamable HTTP route lives at `/api/mcp/` (the mount point + the
    inner "/" route); `MCPEndpointMiddleware` serves the advertised
    `/api/mcp` directly, without a redirect.
"""
from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
)

from pulse_api.auth.api_keys import generate_key, hash_key, prefix_of
from pulse_api.config import settings
from pulse_api.mcp import endpoint as mcp_endpoint
from pulse_api.mcp import server as mcp_server


MCP_PATH = "/api/mcp/"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
# 2026-07-28 protocol: no `initialize` handshake, every request is
# self-contained and carries a `_meta` envelope plus routing headers.
MODERN_VERSION = "2026-07-28"
_META_VERSION = "io.modelcontextprotocol/protocolVersion"
_META_CAPS = "io.modelcontextprotocol/clientCapabilities"
_META_INFO = "io.modelcontextprotocol/clientInfo"


# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
async def mcp_runtime(
    db_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    mcp_session_manager: None,  # shared session-scoped fixture in conftest
) -> None:
    """Patch tool session factories to bind through the test's connection.

    The session manager itself comes from the session-scoped fixture
    above; per-test we only need to redirect DB writes through the
    rolled-back connection so they're visible to the test's `db` session
    and wiped at teardown.
    """
    @asynccontextmanager
    async def _override_session() -> AsyncIterator[AsyncSession]:
        # A previous request in the same test may have set role pulse_anon
        # via a different code path; reset before issuing admin queries.
        await db_conn.execute(text("reset role"))
        factory = async_sessionmaker(
            bind=db_conn, expire_on_commit=False, class_=AsyncSession
        )
        async with factory() as session:
            yield session

    @asynccontextmanager
    async def _override_member_session(org_id: str) -> AsyncIterator[AsyncSession]:
        # After PR 2 the tools open a ``pulse_member`` session per call;
        # in tests we route those through the same db_conn (the rollback
        # transaction). Flip the role + set the GUC, then yield. The
        # outer test transaction wipes everything at teardown.
        await db_conn.execute(text("reset role"))
        await db_conn.execute(text("set local role pulse_member"))
        await db_conn.execute(
            text("select set_config('pulse.org_id', :o, true)"),
            {"o": str(org_id)},
        )
        factory = async_sessionmaker(
            bind=db_conn, expire_on_commit=False, class_=AsyncSession
        )
        async with factory() as session:
            yield session

    monkeypatch.setattr(mcp_server, "_open_admin_session", _override_session)
    monkeypatch.setattr(mcp_server, "_open_member_session", _override_member_session)
    # `tools.py` captured these at import time, so patch the name there
    # too — both modules use them.
    from pulse_api.mcp import tools as mcp_tools

    monkeypatch.setattr(mcp_tools, "_open_member_session", _override_member_session)

    # RS mode: the bearer token is validated at the HTTP layer by the
    # `verifier` singleton, which opens its own admin session. Route that
    # through db_conn too so key lookups + membership checks see the
    # test's seeded rows.
    from pulse_api.mcp.oauth import verifier as verifier_mod

    monkeypatch.setattr(verifier_mod, "_admin_session", _override_session)

    # Patch _touch_last_used through the same conn (mirrors the override
    # in conftest's `client` fixture). Lives on `auth.api_keys` after the
    # bearer-validation extraction — both REST and MCP go through there.
    from pulse_api.auth import api_keys as _api_keys_lib
    from pulse_api.repos import api_keys as _api_keys_repo

    async def _patched_touch_last_used(api_key_id) -> None:
        await db_conn.execute(text("reset role"))
        factory = async_sessionmaker(
            bind=db_conn, expire_on_commit=False, class_=AsyncSession
        )
        async with factory() as touch_session:
            await _api_keys_repo.mark_used(touch_session, api_key_id)
            await touch_session.commit()

    monkeypatch.setattr(_api_keys_lib, "_touch_last_used", _patched_touch_last_used)


@pytest.fixture
async def mcp_client(
    client: AsyncClient, mcp_runtime: None
) -> AsyncClient:
    """The httpx client from conftest, with the MCP runtime active.

    Reuses `client` because that fixture already wires up the DB-session
    dependency overrides for the rest of the FastAPI app (auth/me, etc.),
    which the MCP layer doesn't need but doesn't hurt either.
    """
    return client


async def _insert_admin_key(
    db: AsyncSession,
    *,
    user_id: str,
    org_id: str,
    revoked: bool = False,
) -> str:
    """Insert an MCP-test API key for ``(user, org)`` and return its raw value."""
    raw = generate_key()
    await db.execute(
        text(
            "insert into public.api_keys "
            "(user_id, org_id, prefix, key_hash, label, revoked_at) "
            "values (cast(:u as uuid), cast(:o as uuid), :p, :h, :l, "
            "  case when :r then now() else null end)"
        ),
        {
            "u": user_id,
            "o": org_id,
            "p": prefix_of(raw),
            "h": hash_key(raw),
            "l": "mcp test",
            "r": revoked,
        },
    )
    return raw


async def _fetch_audit_rows(
    db: AsyncSession,
    *,
    org_id: str,
    action: str | None = None,
) -> list[dict[str, Any]]:
    """Return audit rows for ``org_id``, optionally filtered by action.

    Mirrors the helper in ``tests/test_audit_log.py`` — kept local (not
    imported) so this module stays independently readable.
    """
    sql = (
        "select id::text as id, user_id::text as user_id, "
        "       action, target_type, target_id, metadata, created_at "
        "from public.audit_logs where org_id = cast(:org as uuid)"
    )
    params: dict[str, Any] = {"org": org_id}
    if action is not None:
        sql += " and action = :a"
        params["a"] = action
    sql += " order by created_at desc, id desc"
    result = await db.execute(text(sql), params)
    return [dict(r) for r in result.mappings().all()]


async def _mcp_post(
    mcp_client: AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    api_key: str | None = None,
    path: str = MCP_PATH,
    extra_headers: dict[str, str] | None = None,
):
    """POST a JSON-RPC call and return the raw httpx response.

    Used by auth-failure tests that assert on the HTTP status code:
    after RS-mode, a missing/invalid/non-member credential is rejected
    by ``RequireAuthMiddleware`` with a 401 before any tool body runs.
    """
    headers = dict(MCP_HEADERS)
    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(extra_headers or {})
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
    }
    if params is not None:
        body["params"] = params
    return await mcp_client.post(path, json=body, headers=headers)


async def _mcp_call(
    mcp_client: AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    api_key: str | None = None,
    path: str = MCP_PATH,
) -> dict[str, Any]:
    r = await _mcp_post(mcp_client, method, params, api_key=api_key, path=path)
    assert r.status_code == 200, f"unexpected status {r.status_code}: {r.text}"
    return r.json()


def _tool_call_payload(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "arguments": arguments}


def _structured(result: dict[str, Any]) -> Any:
    """Pull the structured content out of a tools/call result.

    MCPServer returns both `content` (text-rendered) and `structuredContent`
    (the original Python return value, JSON-serialized). We assert against
    the structured form because it's what the SDK exposes to model
    clients.
    """
    sc = result["result"].get("structuredContent")
    assert sc is not None, f"no structuredContent in result: {result}"
    # MCPServer wraps non-dict returns under {"result": ...}; dicts are
    # passed through as-is. Detect by checking for the wrapper key.
    return sc.get("result", sc)


# ── Tests ────────────────────────────────────────────────────────────────


# 1. tools/list returns the 11 expected tools (RS mode requires a token).
async def test_tools_list_returns_all_tools(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    resp = await _mcp_call(mcp_client, "tools/list", api_key=raw)
    tools = resp["result"]["tools"]
    names = sorted(t["name"] for t in tools)
    assert names == sorted(
        [
            "pulse_list_engagements",
            "pulse_get_engagement",
            "pulse_create_engagement",
            "pulse_update_engagement",
            "pulse_delete_engagement",
            "pulse_list_recipients",
            "pulse_add_recipient",
            "pulse_import_deck",
            "pulse_add_card",
            "pulse_update_card",
            "pulse_delete_card",
            "pulse_upload_attachment",
            "pulse_list_templates",
            "pulse_get_template",
            "pulse_save_template",
        ]
    )


# 2. Round-trip a couple of tools (create + delete) with a valid admin
#    key and verify DB state changes match the REST endpoint's behaviour.
async def test_create_then_delete_engagement_roundtrip(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )

    create_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_create_engagement",
            {"client_name": "MCP roundtrip"},
        ),
        api_key=raw,
    )
    assert create_resp["result"].get("isError") is not True, create_resp
    created = _structured(create_resp)
    client_id = created["id"]
    assert created["name"] == "MCP roundtrip"
    assert created["client_name"] == "MCP roundtrip"
    # The engagement + its client row exist in the DB now.
    row = (
        await db.execute(
            text(
                "select cl.name from public.engagements e "
                "join public.clients cl on cl.id = e.client_id "
                "where e.id = cast(:i as uuid)"
            ),
            {"i": client_id},
        )
    ).scalar_one_or_none()
    assert row == "MCP roundtrip"

    # Delete it.
    del_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_delete_engagement", {"engagement_id": client_id}),
        api_key=raw,
    )
    assert del_resp["result"].get("isError") is not True, del_resp
    assert _structured(del_resp) == {"ok": True}

    gone = (
        await db.execute(
            text("select 1 from public.engagements where id = cast(:i as uuid)"),
            {"i": client_id},
        )
    ).scalar_one_or_none()
    assert gone is None


async def test_add_and_list_recipients_roundtrip(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    created = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Recip Co"}),
            api_key=raw,
        )
    )
    eid = created["id"]
    # create_engagement returns no token now — the deck link is per recipient.
    assert "token" not in created

    add_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_recipient",
            {"engagement_id": eid, "email": "r@example.com", "name": "Ren"},
        ),
        api_key=raw,
    )
    assert add_resp["result"].get("isError") is not True, add_resp
    recipient = _structured(add_resp)
    assert len(recipient["token"]) == 16  # the deck link is minted here
    assert recipient["email"] == "r@example.com"

    listed = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_list_recipients", {"engagement_id": eid}),
            api_key=raw,
        )
    )
    assert [r["email"] for r in listed] == ["r@example.com"]

    # A duplicate email on the same engagement is a tool error.
    dup = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_recipient", {"engagement_id": eid, "email": "r@example.com"}
        ),
        api_key=raw,
    )
    assert dup["result"].get("isError") is True


async def test_mcp_select_card_requires_options(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Sel Co"}),
            api_key=raw,
        )
    )
    args = {
        "engagement_id": eng["id"], "category": "c", "title": "t",
        "context": "x", "question": "q?", "response_type": "single-select",
    }
    bad = await _mcp_call(
        mcp_client, "tools/call", _tool_call_payload("pulse_add_card", args), api_key=raw
    )
    assert bad["result"].get("isError") is True
    ok = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_add_card", {**args, "options": ["A"]}),
        api_key=raw,
    )
    assert ok["result"].get("isError") is not True, ok
    card_id = _structured(ok)["id"]
    cleared = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_update_card", {"card_id": card_id, "options": []}),
        api_key=raw,
    )
    assert cleared["result"].get("isError") is True


# 2b. The advertised `/api/mcp` (no slash) is served directly, not redirected.
@pytest.mark.parametrize("path", ["/api/mcp", "/api/mcp/"])
async def test_endpoint_served_at_both_paths_without_redirect(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    path: str,
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    resp = await _mcp_post(mcp_client, "tools/list", api_key=raw, path=path)
    assert resp.status_code == 200, resp.status_code
    names = sorted(t["name"] for t in resp.json()["result"]["tools"])
    reference = await _mcp_call(mcp_client, "tools/list", api_key=raw)
    assert names == sorted(t["name"] for t in reference["result"]["tools"])


# 2c. 400s from the endpoint emit one `mcp.bad_request` diagnostic event.
async def test_bad_request_logged_once_and_ok_not_logged(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    class _Recorder:
        def info(self, event: str, **kw: Any) -> None:
            events.append((event, kw))

    monkeypatch.setattr(mcp_endpoint, "log", _Recorder())
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )

    ok = await _mcp_post(mcp_client, "tools/list", api_key=raw, path="/api/mcp")
    assert ok.status_code == 200
    assert events == []

    # In mcp 2.x a version outside the legacy handshake set is routed to the
    # per-request ("modern") path, which validates the `_meta` envelope first.
    # Send a well-formed envelope so the rejection is the version one.
    bad = await _mcp_post(
        mcp_client,
        "tools/list",
        {"_meta": {_META_VERSION: "1999-01-01", _META_CAPS: {}}},
        api_key=raw,
        path="/api/mcp",
        extra_headers={
            "MCP-Protocol-Version": "1999-01-01",
            "Mcp-Method": "tools/list",
        },
    )
    assert bad.status_code == 400
    assert len(events) == 1
    name, kw = events[0]
    assert name == "mcp.bad_request"
    assert kw["protocol_version"] == "1999-01-01"
    assert kw["method"] == "POST"
    assert "Unsupported protocol version" in kw["detail"]


async def _modern_post(
    mcp_client: AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    api_key: str,
    path: str = "/api/mcp",
):
    """POST one self-contained 2026-07-28 request (what Claude's connector sends)."""
    body_params = dict(params or {})
    body_params["_meta"] = {
        _META_VERSION: MODERN_VERSION,
        _META_CAPS: {},
        _META_INFO: {"name": "pytest", "version": "0"},
    }
    headers = {
        "MCP-Protocol-Version": MODERN_VERSION,
        "Mcp-Method": method,
    }
    if method == "tools/call":
        headers["Mcp-Name"] = body_params["name"]
    return await _mcp_post(
        mcp_client,
        method,
        body_params,
        api_key=api_key,
        path=path,
        extra_headers=headers,
    )


# 2026-07-28 request: authenticated tools/list + tools/call are served (no 400).
@pytest.mark.parametrize("path", ["/api/mcp", "/api/mcp/"])
async def test_modern_protocol_list_and_call(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    path: str,
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )

    listed = await _modern_post(mcp_client, "tools/list", api_key=raw, path=path)
    assert listed.status_code == 200, listed.text
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert "pulse_list_engagements" in names
    assert len(names) == 15

    called = await _modern_post(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_list_engagements", {}),
        api_key=raw,
        path=path,
    )
    assert called.status_code == 200, called.text
    result = called.json()["result"]
    assert result.get("isError") in (None, False)
    assert result["structuredContent"] is not None


async def test_modern_protocol_requires_auth(mcp_client: AsyncClient) -> None:
    """A 2026-07-28 request without a credential still 401s with discovery."""
    r = await _mcp_post(
        mcp_client,
        "tools/list",
        {
            "_meta": {_META_VERSION: MODERN_VERSION, _META_CAPS: {}},
        },
        path="/api/mcp",
        extra_headers={
            "MCP-Protocol-Version": MODERN_VERSION,
            "Mcp-Method": "tools/list",
        },
    )
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]


# Legacy handshake (Claude Code, Claude Desktop, older SDKs) keeps working:
# initialize -> notifications/initialized -> tools/list.
async def test_legacy_initialize_flow(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    legacy = {"MCP-Protocol-Version": "2025-06-18"}

    init = await _mcp_post(
        mcp_client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
        api_key=raw,
        path="/api/mcp",
    )
    assert init.status_code == 200, init.text
    assert init.json()["result"]["serverInfo"]["name"] == "pulse"

    notified = await mcp_client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={
            **MCP_HEADERS,
            "Authorization": f"Bearer {raw}",
            **legacy,
        },
    )
    assert notified.status_code == 202

    listed = await _mcp_post(
        mcp_client,
        "tools/list",
        api_key=raw,
        path="/api/mcp",
        extra_headers=legacy,
    )
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["result"]["tools"]) == 15


# 3. Missing Authorization header → HTTP 401 (RequireAuthMiddleware).
#    RS-mode validates the bearer at the HTTP layer, so an unauthenticated
#    call never reaches a tool body — it's rejected with 401 +
#    WWW-Authenticate, the discovery trigger Claude Desktop relies on.
@pytest.mark.parametrize("path", ["/api/mcp", "/api/mcp/"])
async def test_missing_authorization_returns_401(
    mcp_client: AsyncClient,
    path: str,
) -> None:
    resp = await _mcp_post(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_list_engagements", {}),
        api_key=None,
        path=path,
    )
    assert resp.status_code == 401
    www = resp.headers.get("www-authenticate", "")
    assert "resource_metadata=" in www


# 4. Revoked key → HTTP 401 (the verifier returns None for a revoked key).
async def test_revoked_key_returns_401(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db,
        user_id=seed_admin_user["id"],
        org_id=seed_admin_user["org_id"],
        revoked=True,
    )
    resp = await _mcp_post(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_list_engagements", {}),
        api_key=raw,
    )
    assert resp.status_code == 401


# 5. Valid key on a user who is NOT a member of the key's org → HTTP 401.
#    Post-PR-2 "admin only" is gone — what matters is membership in the
#    org the key was minted against. The verifier re-checks membership
#    and returns None when it's missing, so the middleware 401s.
async def test_non_member_key_returns_401(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_user: dict[str, str],
    axiolo_org: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_user["id"], org_id=axiolo_org["id"]
    )
    resp = await _mcp_post(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_list_engagements", {}),
        api_key=raw,
    )
    assert resp.status_code == 401


# 6. create_engagement + import_deck chain.
async def test_create_engagement_then_import_deck_orders_cards(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"])

    create_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_create_engagement", {"client_name": "Deck import"}
        ),
        api_key=raw,
    )
    client_id = _structured(create_resp)["id"]

    deck = (
        "## Card 1: First\n\n"
        "**Category:** Onboarding\n"
        "**Type:** confirm-edit\n"
        "**Skip:** optional\n\n"
        "**Context:**\n"
        "hi\n\n"
        "**Question:**\n"
        "ready?\n\n"
        "---\n\n"
        "## Card 2: Second\n\n"
        "**Category:** Onboarding\n"
        "**Type:** single-select\n"
        "**Skip:** required\n\n"
        "**Context:**\n"
        "pick\n\n"
        "**Question:**\n"
        "which?\n\n"
        "**Options:**\n"
        "- A\n"
        "- B\n"
    )
    import_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_import_deck", {"engagement_id": client_id, "markdown": deck}
        ),
        api_key=raw,
    )
    assert import_resp["result"].get("isError") is not True, import_resp
    created_cards = _structured(import_resp)["created"]
    assert [c["title"] for c in created_cards] == ["First", "Second"]
    # Order indices should be 1 and 2.
    assert [c["order_index"] for c in created_cards] == [1, 2]

    # DB cross-check: the same cards are present and ordered.
    rows = (
        await db.execute(
            text(
                "select title, order_index from public.cards "
                "where engagement_id = cast(:i as uuid) order by order_index"
            ),
            {"i": client_id},
        )
    ).all()
    assert [(r[0], r[1]) for r in rows] == [("First", 1), ("Second", 2)]

    # replace=true swaps the deck instead of appending.
    replace_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_import_deck",
            {"engagement_id": client_id, "markdown": deck, "replace": True},
        ),
        api_key=raw,
    )
    assert replace_resp["result"].get("isError") is not True, replace_resp
    assert _structured(replace_resp)["replaced"] == 2
    rows = (
        await db.execute(
            text(
                "select title, order_index from public.cards "
                "where engagement_id = cast(:i as uuid) order by order_index"
            ),
            {"i": client_id},
        )
    ).all()
    assert [(r[0], r[1]) for r in rows] == [("First", 1), ("Second", 2)]


# 7. upload_attachment → add_card chain links the attachment.
async def test_upload_attachment_then_add_card_links_path(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"])

    # 1x1 transparent PNG (smallest valid PNG)
    png_bytes = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d49444154789c6300010000000500010d0a2db40000000049454e44ae42"
        "6082"
    )
    encoded = base64.b64encode(png_bytes).decode()

    upload_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_upload_attachment",
            {"filename": "tiny.png", "content_base64": encoded},
        ),
        api_key=raw,
    )
    assert upload_resp["result"].get("isError") is not True, upload_resp
    attachment = _structured(upload_resp)
    assert attachment["path"].startswith("attachments/")
    assert attachment["path"].endswith(".png")
    assert attachment["mime_type"] == "image/png"

    # File written to the test's tmp upload dir.
    from pulse_api import storage as _storage

    on_disk = _storage.resolve_within_upload_dir(attachment["path"])
    assert on_disk.exists()
    assert on_disk.read_bytes() == png_bytes

    # Create an engagement + card linking that attachment.
    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_create_engagement", {"client_name": "Attachment link"}
            ),
            api_key=raw,
        )
    )
    card_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_card",
            {
                "engagement_id": eng["id"],
                "category": "ref",
                "title": "PNG ref",
                "context": "look",
                "question": "see?",
                "response_type": "document-link",
                "attachment_path": attachment["path"],
            },
        ),
        api_key=raw,
    )
    assert card_resp["result"].get("isError") is not True, card_resp
    card = _structured(card_resp)
    assert card["attachment_path"] == attachment["path"]


# Bonus coverage: exercise the remaining tools in one flow so the broader
# tool surface stays under test. Not one of the eight required cases, but
# a regression net for the other ~half of `tools.py`.
async def test_remaining_tool_surface_roundtrip(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"])

    # list_engagements (empty path)
    listed = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_list_engagements", {}),
            api_key=raw,
        )
    )
    assert isinstance(listed, list)

    # create
    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_create_engagement", {"client_name": "Surface"}
            ),
            api_key=raw,
        )
    )
    cid = eng["id"]

    # get_engagement
    got = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_get_engagement", {"engagement_id": cid}),
            api_key=raw,
        )
    )
    assert got["engagement"]["id"] == cid
    assert got["cards"] == []

    # update_engagement
    updated = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_update_engagement",
                {"engagement_id": cid, "engagement_name": "Org", "brief": "Hello"},
            ),
            api_key=raw,
        )
    )
    assert updated["engagement_name"] == "Org"
    assert updated["brief"] == "Hello"

    # add_card
    card = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_add_card",
                {
                    "engagement_id": cid,
                    "category": "Intro",
                    "title": "Welcome",
                    "context": "ctx",
                    "question": "ready?",
                    "response_type": "short-text",
                },
            ),
            api_key=raw,
        )
    )
    card_id = card["id"]

    # update_card
    updated_card = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_update_card",
                {"card_id": card_id, "title": "Welcome v2"},
            ),
            api_key=raw,
        )
    )
    assert updated_card["title"] == "Welcome v2"

    # delete_card
    del_card = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_delete_card", {"card_id": card_id}),
            api_key=raw,
        )
    )
    assert del_card == {"ok": True}


# 8. Oversize base64 payload rejected before any disk write.
async def test_oversize_attachment_rejected_before_disk_write(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = await _insert_admin_key(db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"])

    # Shrink the limit way down so the test payload doesn't need to be
    # megabytes long.
    monkeypatch.setattr(settings, "max_upload_bytes", 64)

    # 128 bytes of zeroes — twice the limit.
    encoded = base64.b64encode(b"\x00" * 128).decode()

    # Trip-wire: assert no write_upload is called on the rejection path.
    from pulse_api import storage as _storage

    write_calls: list[Any] = []
    real_write = _storage.write_upload

    def _spy_write(**kwargs: Any) -> None:
        write_calls.append(kwargs)
        return real_write(**kwargs)

    monkeypatch.setattr(_storage, "write_upload", _spy_write)
    # tools.py imported `storage` directly as a module reference; the
    # monkeypatch above hits the same object via attribute access.

    resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_upload_attachment",
            {"filename": "big.png", "content_base64": encoded},
        ),
        api_key=raw,
    )
    assert resp["result"]["isError"] is True
    txt = resp["result"]["content"][0]["text"].lower()
    assert "too large" in txt
    # No disk write happened. This is the load-bearing assertion the plan
    # called out specifically: the size guard runs BEFORE storage.
    assert write_calls == []


# ── Audit parity with the REST twins (audit finding H4) ───────────────────
#
# Every mutating MCP tool must write the SAME audit_logs row its REST
# route does, on the same member session, before commit. These tests
# drive each mutating tool and assert the expected row landed.


async def test_mcp_create_update_delete_engagement_write_audit_rows(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    org_id = seed_admin_user["org_id"]

    created = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_create_engagement", {"client_name": "Audit Co"}
            ),
            api_key=raw,
        )
    )
    eid = created["id"]

    create_rows = await _fetch_audit_rows(db, org_id=org_id, action="engagement.create")
    assert any(r["target_id"] == eid for r in create_rows)
    assert any(r["user_id"] == seed_admin_user["id"] for r in create_rows)

    await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_update_engagement",
            {"engagement_id": eid, "engagement_name": "Renamed"},
        ),
        api_key=raw,
    )
    update_rows = await _fetch_audit_rows(db, org_id=org_id, action="engagement.update")
    assert any(
        r["target_id"] == eid
        and sorted((r["metadata"] or {}).get("changed_fields") or []) == ["engagement_name"]
        for r in update_rows
    )

    await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_delete_engagement", {"engagement_id": eid}),
        api_key=raw,
    )
    delete_rows = await _fetch_audit_rows(db, org_id=org_id, action="engagement.delete")
    assert any(r["target_id"] == eid for r in delete_rows)


async def test_mcp_add_recipient_audits_and_sends_only_when_asked(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    captured_emails: list[Any],
) -> None:
    """``pulse_add_recipient`` audits like the REST twin and never emails on
    its own; ``send_invite=True`` sends (the deck already has a card)."""
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    org_id = seed_admin_user["org_id"]

    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Invite Co"}),
            api_key=raw,
        )
    )
    eid = eng["id"]

    # A card must exist before an invite can be sent.
    await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_card",
            {
                "engagement_id": eid,
                "category": "Intro",
                "title": "Welcome",
                "context": "ctx",
                "question": "ready?",
                "response_type": "short-text",
            },
        ),
        api_key=raw,
    )

    add_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_recipient",
            {"engagement_id": eid, "email": "invitee@example.com", "name": "Inv"},
        ),
        api_key=raw,
    )
    assert add_resp["result"].get("isError") is not True, add_resp
    recipient = _structured(add_resp)

    audit_rows = await _fetch_audit_rows(db, org_id=org_id, action="recipient.add")
    assert any(r["target_id"] == recipient["id"] for r in audit_rows)
    # Adding alone never emails.
    assert captured_emails == []
    assert recipient["invited_at"] is None

    send_resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_recipient",
            {
                "engagement_id": eid,
                "email": "second@example.com",
                "send_invite": True,
            },
        ),
        api_key=raw,
    )
    assert send_resp["result"].get("isError") is not True, send_resp
    recipient = _structured(send_resp)

    # The invite was actually sent (not just audited).
    assert [e.to for e in captured_emails] == ["second@example.com"]
    invites_sent_rows = await _fetch_audit_rows(
        db, org_id=org_id, action="engagement.invites_sent"
    )
    assert any(r["target_id"] == eid for r in invites_sent_rows)

    # invited_at got stamped on the recipient row.
    row = (
        await db.execute(
            text(
                "select invited_at from public.recipients where id = cast(:i as uuid)"
            ),
            {"i": recipient["id"]},
        )
    ).mappings().one()
    assert row["invited_at"] is not None


async def test_mcp_add_recipient_send_invite_on_empty_deck_adds_nothing(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    captured_emails: list[Any],
) -> None:
    """``send_invite=True`` on a deck with no cards fails BEFORE the add, so
    the error doesn't leave a half-done recipient behind and a retry after
    adding a card works."""
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    eid = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Empty Co"}),
            api_key=raw,
        )
    )["id"]

    resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_recipient",
            {"engagement_id": eid, "email": "early@example.com", "send_invite": True},
        ),
        api_key=raw,
    )
    assert resp["result"].get("isError") is True, resp
    assert "no cards" in str(resp["result"])
    assert captured_emails == []
    count = (
        await db.execute(
            text(
                "select count(*) from public.recipients "
                "where engagement_id = cast(:e as uuid)"
            ),
            {"e": eid},
        )
    ).scalar()
    assert count == 0


async def test_mcp_card_lifecycle_writes_audit_rows(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    org_id = seed_admin_user["org_id"]

    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Card Audit"}),
            api_key=raw,
        )
    )
    eid = eng["id"]

    card = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_add_card",
                {
                    "engagement_id": eid,
                    "category": "Intro",
                    "title": "Welcome",
                    "context": "ctx",
                    "question": "ready?",
                    "response_type": "short-text",
                },
            ),
            api_key=raw,
        )
    )
    card_id = card["id"]
    create_rows = await _fetch_audit_rows(db, org_id=org_id, action="card.create")
    assert any(r["target_id"] == card_id for r in create_rows)

    await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_update_card", {"card_id": card_id, "title": "V2"}),
        api_key=raw,
    )
    update_rows = await _fetch_audit_rows(db, org_id=org_id, action="card.update")
    assert any(r["target_id"] == card_id for r in update_rows)

    await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_delete_card", {"card_id": card_id}),
        api_key=raw,
    )
    delete_rows = await _fetch_audit_rows(db, org_id=org_id, action="card.delete")
    assert any(
        r["target_id"] == card_id and (r["metadata"] or {}).get("title") == "V2"
        for r in delete_rows
    )


async def test_mcp_import_deck_writes_single_audit_row_with_count(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    org_id = seed_admin_user["org_id"]

    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Import Audit"}),
            api_key=raw,
        )
    )
    eid = eng["id"]

    deck = (
        "## Card 1: A\n\n**Category:** C\n**Type:** short-text\n"
        "**Skip:** optional\n\n**Context:** ctx\n\n**Question:** q?\n\n"
        "## Card 2: B\n\n**Category:** C\n**Type:** short-text\n"
        "**Skip:** optional\n\n**Context:** ctx\n\n**Question:** q?\n"
    )
    r = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload("pulse_import_deck", {"engagement_id": eid, "markdown": deck}),
        api_key=raw,
    )
    assert r["result"].get("isError") is not True, r

    rows = await _fetch_audit_rows(db, org_id=org_id, action="card.import")
    assert len(rows) == 1
    assert rows[0]["target_id"] == eid
    assert (rows[0]["metadata"] or {}).get("count") == 2


# Phase 4: pulse_update_engagement enforces the same org-allow gate as the
# REST PATCH /api/admin/engagements/{id} route (both call
# `reactive.ensure_org_allowed`) — turning `reactive_cards_enabled` on
# fails as a tool error while the org disallows it, and succeeds once the
# org-level flag is flipped on.
async def test_mcp_update_engagement_reactive_cards_gate(
    mcp_client: AsyncClient,
    db: AsyncSession,
    db_conn: AsyncConnection,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )

    eng = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload("pulse_create_engagement", {"client_name": "Gate Co"}),
            api_key=raw,
        )
    )
    eid = eng["id"]

    # Org disallows by default (`reactive_cards_allowed = false`) → the
    # tool call surfaces as a JSON-RPC tool error, not an exception.
    denied = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_update_engagement",
            {"engagement_id": eid, "reactive_cards_enabled": True},
        ),
        api_key=raw,
    )
    assert denied["result"].get("isError") is True, denied
    assert "reactive cards" in str(denied["result"]).lower()

    # Flip the org-level allow flag directly (bypassing whatever role the
    # prior tool call left the shared connection in) and retry → succeeds.
    await db_conn.execute(text("reset role"))
    await db.execute(
        text(
            "update public.organizations set reactive_cards_allowed = true "
            "where id = cast(:o as uuid)"
        ),
        {"o": seed_admin_user["org_id"]},
    )
    await db.flush()

    allowed = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_update_engagement",
                {"engagement_id": eid, "reactive_cards_enabled": True},
            ),
            api_key=raw,
        )
    )
    assert allowed["reactive_cards_enabled"] is True

    # Setting it back off never needs the gate.
    disabled = _structured(
        await _mcp_call(
            mcp_client,
            "tools/call",
            _tool_call_payload(
                "pulse_update_engagement",
                {"engagement_id": eid, "reactive_cards_enabled": False},
            ),
            api_key=raw,
        )
    )
    assert disabled["reactive_cards_enabled"] is False


# ── Deck templates ───────────────────────────────────────────────────────


async def _call(mcp_client: AsyncClient, raw: str, name: str, args: dict[str, Any]):
    return await _mcp_call(
        mcp_client, "tools/call", _tool_call_payload(name, args), api_key=raw
    )


async def test_templates_save_list_get_update_and_create_engagement(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    seed_client: dict[str, str],
    seed_cards: list[dict[str, str]],
) -> None:
    org = seed_admin_user["org_id"]
    raw = await _insert_admin_key(db, user_id=seed_admin_user["id"], org_id=org)

    saved = await _call(
        mcp_client, raw, "pulse_save_template",
        {"engagement_id": seed_client["id"], "name": "MCP deck", "description": "d"},
    )
    assert saved["result"].get("isError") is not True, saved
    tpl = _structured(saved)
    assert tpl["card_count"] == 8 and tpl["description"] == "d"

    listed = _structured(await _call(mcp_client, raw, "pulse_list_templates", {}))
    assert [t["name"] for t in listed] == ["MCP deck"]
    assert "cards" not in listed[0]
    got = _structured(
        await _call(mcp_client, raw, "pulse_get_template", {"template_id": tpl["id"]})
    )
    assert len(got["cards"]) == 8 and set(got["settings"]) >= {"voice_enabled"}

    # Update in place: re-snapshot + rename via template_id.
    updated = _structured(
        await _call(
            mcp_client, raw, "pulse_save_template",
            {"engagement_id": seed_client["id"], "template_id": tpl["id"],
             "name": "MCP deck v2"},
        )
    )
    assert updated["id"] == tpl["id"] and updated["name"] == "MCP deck v2"

    created = _structured(
        await _call(
            mcp_client, raw, "pulse_create_engagement",
            {"client_name": "From Template", "template_id": tpl["id"]},
        )
    )
    assert created["template_id"] == tpl["id"]
    count = (
        await db.execute(
            text("select count(*) from public.cards where engagement_id = cast(:e as uuid)"),
            {"e": created["id"]},
        )
    ).scalar_one()
    assert count == 8
    actions = {
        r["action"] for r in await _fetch_audit_rows(db, org_id=org)
    }
    assert {"template.create", "template.update", "engagement.create"} <= actions
    eng_audit = await _fetch_audit_rows(db, org_id=org, action="engagement.create")
    assert eng_audit[0]["metadata"]["template_id"] == tpl["id"]


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("pulse_get_template",
         {"template_id": "00000000-0000-0000-0000-000000000000"}, "template not found"),
        ("pulse_create_engagement",
         {"client_name": "X", "template_id": "00000000-0000-0000-0000-000000000000"},
         "template not found"),
        ("pulse_save_template", {"engagement_id": "$eng", "name": "n"},
         "no questions to save"),
        ("pulse_save_template", {"engagement_id": "$eng"}, "name is required"),
        ("pulse_save_template",
         {"engagement_id": "$eng", "template_id": "00000000-0000-0000-0000-000000000000"},
         "template not found"),
    ],
)
async def test_template_tool_errors(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
    seed_client: dict[str, str],
    tool: str,
    args: dict[str, Any],
    message: str,
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    args = {k: (seed_client["id"] if v == "$eng" else v) for k, v in args.items()}
    resp = await _call(mcp_client, raw, tool, args)
    assert resp["result"].get("isError") is True
    assert message in resp["result"]["content"][0]["text"]


# Bodies over mcp 2.x's default 4 MiB cap must still reach the tool: a ~3.3 MB
# file is ~4.4 MB of base64 JSON, under max_upload_bytes once decoded.
async def test_upload_attachment_body_over_default_cap(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    content = b"\x00" * 3_300_000
    encoded = base64.b64encode(content).decode()
    assert len(encoded) > 4 * 1024 * 1024
    assert len(content) < settings.max_upload_bytes

    resp = await _mcp_post(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_upload_attachment",
            {"filename": "big.png", "content_base64": encoded},
        ),
        api_key=raw,
    )
    assert resp.status_code == 200, resp.text[:200]
    body = resp.json()
    assert body["result"].get("isError") is not True, body
    assert _structured(body)["path"].startswith("attachments/")


# `response_type` is a Literal: the schema lists the values and a bad one is a
# readable validation error rather than a DB CHECK failure hidden by mcp 2.x.
async def test_add_card_response_type_enum_and_bad_value(
    mcp_client: AsyncClient,
    db: AsyncSession,
    seed_admin_user: dict[str, str],
) -> None:
    raw = await _insert_admin_key(
        db, user_id=seed_admin_user["id"], org_id=seed_admin_user["org_id"]
    )
    listed = await _mcp_call(mcp_client, "tools/list", api_key=raw)
    tool = next(
        t for t in listed["result"]["tools"] if t["name"] == "pulse_add_card"
    )
    enum = tool["inputSchema"]["properties"]["response_type"]["enum"]
    assert "confirm-edit" in enum and "contact-share" in enum
    assert len(enum) == 8

    resp = await _mcp_call(
        mcp_client,
        "tools/call",
        _tool_call_payload(
            "pulse_add_card",
            {
                "engagement_id": str(uuid.uuid4()),
                "category": "c",
                "title": "t",
                "context": "x",
                "question": "q",
                "response_type": "bogus",
            },
        ),
        api_key=raw,
    )
    assert resp["result"]["isError"] is True
    text_out = resp["result"]["content"][0]["text"]
    assert text_out != "Error executing tool pulse_add_card"
    assert "response_type" in text_out


@pytest.mark.parametrize(
    ("frontend", "legacy", "expected", "absent"),
    [
        (
            "https://pulsecheck.ing",
            "https://pulse.axiolo.com, https://old.example:8443/",
            ["pulsecheck.ing", "pulsecheck.ing:*", "pulse.axiolo.com",
             "pulse.axiolo.com:*", "old.example", "old.example:8443"],
            ["old.example:*"],
        ),
        ("https://pulsecheck.ing", "", ["pulsecheck.ing"], ["pulse.axiolo.com"]),
        ("", "https://pulse.axiolo.com", ["pulse.axiolo.com"], ["pulsecheck.ing"]),
    ],
)
def test_allowed_hosts_include_legacy_bases(
    monkeypatch: pytest.MonkeyPatch,
    frontend: str,
    legacy: str,
    expected: list[str],
    absent: list[str],
) -> None:
    monkeypatch.setattr(settings, "frontend_base_url", frontend)
    monkeypatch.setattr(settings, "legacy_base_urls", legacy)
    hosts = mcp_server._allowed_hosts()
    assert "localhost:*" in hosts
    for h in expected:
        assert h in hosts
    for h in absent:
        assert h not in hosts
