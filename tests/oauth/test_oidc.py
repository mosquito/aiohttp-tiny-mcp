"""OpenID Connect sign-in against a local identity provider with real RSA signatures."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote_plus

import jwt
import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from yarl import URL

from aiohttp_tiny_mcp import Endpoint, Principal, Registry
from aiohttp_tiny_mcp.oauth import (
    Identity,
    OAuthClient,
    OAuthProvider,
    OAuthServer,
    UpstreamAuthError,
)
from aiohttp_tiny_mcp.oauth.oidc import OIDC, no_profile
from aiohttp_tiny_mcp.oauth.server import challenge
from tests.oauth.helpers import Nothing

CLIENT_ID = "mcp-oidc"
VERIFIER = "v" * 43


@pytest.fixture
async def idp():
    """An OIDC provider. Tests change its fields to produce invalid responses."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state = SimpleNamespace(
        key=key,
        kid="k1",
        jwks_kids=["k1"],
        algorithm="RS256",
        header={},
        claims={},
        raw_token=None,
        id_token=True,
        discovery={"id_token_signing_alg_values_supported": ["RS256"]},
        discovery_started=asyncio.Event(),
        discovery_gate=None,
        userinfo={"sub": "user-1", "preferred_username": "alice-info", "groups": ["dev"]},
        codes={},
        fetches=Counter(),
        client_auth=[],
        jwks_status=200,
        token_queries=[],
    )
    app = web.Application()

    async def discovery(request):
        state.fetches["discovery"] += 1
        state.discovery_started.set()
        if state.discovery_gate is not None:
            await state.discovery_gate.wait()
        return web.json_response(
            {
                "issuer": state.issuer,
                "authorization_endpoint": state.origin + "/authorize",
                "token_endpoint": state.origin + "/token",
                "jwks_uri": state.origin + "/jwks",
                "userinfo_endpoint": state.origin + "/userinfo",
                "response_types_supported": ["code"],
                **state.discovery,
            }
        )

    async def jwks(request):
        state.fetches["jwks"] += 1
        if state.jwks_status != 200:
            raise web.HTTPServiceUnavailable()
        public = json.loads(RSAAlgorithm.to_jwk(state.key.public_key()))
        return web.json_response(
            {"keys": [{**public, "kid": kid, "use": "sig"} for kid in state.jwks_kids]}
        )

    async def token(request):
        body = dict(await request.post())
        state.token_queries.append(dict(request.query))
        assert body["client_id"] == CLIENT_ID
        if "Authorization" in request.headers:
            scheme, encoded = request.headers["Authorization"].split(" ")
            assert scheme == "Basic"
            assert base64.b64decode(encoded) == f"{CLIENT_ID}:idp-secret".encode()
            assert "client_secret" not in body
            state.client_auth.append("client_secret_basic")
        else:
            assert body["client_secret"] == "idp-secret"
            state.client_auth.append("client_secret_post")
        nonce = state.codes.pop(body["code"])
        now = int(time.time())
        claims = {
            "iss": state.issuer,
            "sub": "user-1",
            "aud": CLIENT_ID,
            "exp": now + 300,
            "iat": now,
            "nonce": nonce,
            "preferred_username": "alice",
            "email": "alice@example.com",
            **state.claims,
        }
        claims = {name: value for name, value in claims.items() if value is not None}
        header = {"kid": state.kid, **state.header}
        signed = jwt.encode(
            claims,
            state.key if state.algorithm.startswith("RS") else "s" * 32,
            algorithm=state.algorithm,
            headers={name: value for name, value in header.items() if value is not None},
        )
        response = {"access_token": "idp-access", "token_type": "Bearer", "expires_in": 300}
        if state.id_token:
            response["id_token"] = state.raw_token(claims) if state.raw_token else signed
        state.fetches["token"] += 1
        return web.json_response(response)

    async def userinfo(request):
        assert request.headers["Authorization"] == "Bearer idp-access"
        if isinstance(state.userinfo, str):
            return web.Response(text=state.userinfo, content_type="application/jwt")
        return web.json_response(state.userinfo)

    app.router.add_get("/.well-known/openid-configuration", discovery)
    app.router.add_get("/jwks", jwks)
    app.router.add_post("/token", token)
    app.router.add_get("/userinfo", userinfo)
    async with TestServer(app) as server:
        state.origin = str(server.make_url("")).rstrip("/")
        state.issuer = state.origin
        yield state


def age(oidc, seconds):
    """Move the JWKS fetch and the last fetch attempt into the past."""
    oidc.discovery.fetched_at -= seconds
    oidc.discovery.attempted_at -= seconds


def account(identity):
    return Principal(
        subject=f"{identity.provider}:{identity.sub}",
        scopes=frozenset({"read"}),
        claims=dict(identity.claims),
    )


@asynccontextmanager
async def mcp_server(provider, port, identity=account):
    origin = f"http://127.0.0.1:{port}"
    server = OAuthServer(
        origin + "/oauth",
        provider,
        resource=origin + "/mcp",
        clients=[OAuthClient("console", [origin + "/console/oauth-callback"])],
        scopes=["read"],
        identity=identity,
    )
    registry = Registry("private", "1", auth=server.resource(required_scopes=["read"]))

    @registry.tool()
    async def who(args: Nothing, principal: Principal) -> str:
        return principal.subject or ""

    app = Endpoint(registry).app()
    server.setup(app)
    async with TestClient(TestServer(app, port=port)) as client:
        yield server, client


def provider(idp, **options):
    return OIDC(idp.issuer, CLIENT_ID, "idp-secret", **options)


def parameters(server):
    return {
        "client_id": "console",
        "redirect_uri": server.origin + "/console/oauth-callback",
        "response_type": "code",
        "resource": server.resource_url,
        "code_challenge": challenge(VERIFIER),
        "code_challenge_method": "S256",
        "state": "client-state",
        "scope": "read",
    }


async def sign_in(server, client, idp, *, callback_provider=None):
    """Return the redirect to the MCP client and the redirect to the provider."""
    response = await client.get(
        "/oauth/authorize", params=parameters(server), allow_redirects=False
    )
    assert response.status == 303, await response.text()
    target = URL(response.headers["Location"])
    if target.query.get("error"):
        return target, target
    idp.codes["idp-code"] = target.query["nonce"]
    if callback_provider is not None:
        server.provider = callback_provider
    response = await client.get(
        "/oauth/callback",
        params={"state": target.query["state"], "code": "idp-code"},
        allow_redirects=False,
    )
    assert response.status == 303, await response.text()
    return URL(response.headers["Location"]), target


async def call_who(client, token):
    response = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "who",
                "arguments": {},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                },
            },
        },
        headers={
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "who",
            "Accept": "application/json",
        },
    )
    assert response.status == 200, await response.text()
    return (await response.json())["result"]["content"][0]["text"]


def test_account_key_uses_issuer_and_subject():
    def key(issuer, sub, **claims):
        return account(Identity(sub=sub, provider=issuer, claims=claims)).identity

    original = key("https://one.example", "1", preferred_username="alice")
    assert original == key("https://one.example", "1", preferred_username="bob")
    assert original == key("https://one.example", "1")
    assert original != key("https://one.example", "2", preferred_username="alice")
    assert original != key("https://two.example", "1", preferred_username="alice")


async def test_oidc_sign_in_uses_the_issuer_and_subject(idp, unused_tcp_port):
    seen = []

    def identity(found):
        seen.append(found)
        return account(found)

    async with mcp_server(provider(idp), unused_tcp_port, identity) as (server, client):
        callback, target = await sign_in(server, client, idp)
        assert target.with_query(None) == URL(idp.origin + "/authorize")
        assert target.query["scope"] == "openid profile email"
        assert target.query["client_id"] == CLIENT_ID
        assert len(target.query["nonce"]) >= 43
        assert callback.query["state"] == "client-state"
        response = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "console",
                "code": callback.query["code"],
                "code_verifier": VERIFIER,
                "redirect_uri": server.origin + "/console/oauth-callback",
                "resource": server.resource_url,
            },
        )
        assert response.status == 200, await response.text()
        token = (await response.json())["access_token"]
        assert await call_who(client, token) == f"{idp.issuer}:user-1"

        assert seen[0].sub == "user-1"
        assert seen[0].provider == idp.issuer
        assert seen[0].claims["preferred_username"] == "alice"
        assert seen[0].claims["email"] == "alice@example.com"
        assert "groups" not in seen[0].claims

        await sign_in(server, client, idp)
        assert idp.fetches == {"discovery": 1, "jwks": 1, "token": 2}
        # Without token_endpoint_auth_methods_supported, discovery defaults to Basic.
        assert idp.client_auth == ["client_secret_basic", "client_secret_basic"]


async def test_without_kid_a_single_matching_key_is_used(idp, unused_tcp_port):
    idp.header = {"kid": None}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


@pytest.mark.parametrize("signed", [False, True])
async def test_userinfo_adds_claims_and_id_token_claims_win(idp, unused_tcp_port, signed):
    seen = []
    if signed:
        idp.userinfo = jwt.encode(
            {"iss": idp.issuer, "aud": CLIENT_ID, **idp.userinfo}, idp.key, algorithm="RS256"
        )

    def identity(found):
        seen.append(found)
        return account(found)

    async with mcp_server(provider(idp, userinfo=True), unused_tcp_port, identity) as (
        server,
        client,
    ):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query
        assert seen[0].claims["groups"] == ["dev"]
        assert seen[0].claims["preferred_username"] == "alice"
        assert idp.fetches["jwks"] == 1


@pytest.mark.parametrize("field", ["email", "phone_number"])
@pytest.mark.parametrize(
    "token, info, expected",
    [
        (("old", None), ("new", True), ("old", None)),
        (("same", None), ("same", True), ("same", True)),
        (("same", False), ("same", True), ("same", False)),
        (("old", True), ("new", False), ("old", True)),
        ((None, None), ("new", True), ("new", True)),
        ((None, True), ("new", None), ("new", None)),
        (("old", None), (None, True), ("old", None)),
    ],
)
async def test_contact_verification_follows_the_value(
    idp, unused_tcp_port, field, token, info, expected
):
    flag = field + "_verified"
    idp.claims = {field: token[0], flag: token[1]}
    for key, value in zip((field, flag), info, strict=True):
        if value is not None:
            idp.userinfo[key] = value
    seen = []

    def identity(found):
        seen.append((found.claims[field], found.claims.get(flag)))
        return account(found)

    async with mcp_server(provider(idp, userinfo=True), unused_tcp_port, identity) as (
        server,
        client,
    ):
        await sign_in(server, client, idp)
    assert seen == [expected]


@pytest.mark.parametrize(
    "case", ["issuer", "audience", "subject", "signature", "unsigned", "encrypted"]
)
async def test_invalid_signed_userinfo_is_refused(idp, unused_tcp_port, case):
    claims = {"iss": idp.issuer, "aud": CLIENT_ID, "sub": "user-1"}
    key = idp.key
    if case == "issuer":
        claims["iss"] = "https://other.example"
    elif case == "audience":
        claims["aud"] = "other"
    elif case == "subject":
        claims["sub"] = "other"
    elif case == "signature":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if case == "unsigned":
        idp.userinfo = unsigned(claims)
    elif case == "encrypted":
        idp.userinfo = "header.key.iv.ciphertext.tag"
    else:
        idp.userinfo = jwt.encode(claims, key, algorithm="RS256")
    async with mcp_server(provider(idp, userinfo=True), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert "code" not in callback.query


async def test_userinfo_of_another_subject_is_refused(idp, unused_tcp_port):
    idp.userinfo = {"sub": "user-2", "preferred_username": "mallory"}
    async with mcp_server(provider(idp, userinfo=True), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert "code" not in callback.query
        assert idp.fetches["token"] == 1


def part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def unsigned(claims):
    return part({"alg": "none", "typ": "JWT", "kid": "k1"}) + "." + part(claims) + "."


def list_algorithm(claims):
    return part({"alg": ["RS256"], "kid": "k1"}) + "." + part(claims) + "." + part("signature")


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"claims": {"iss": "https://other.example"}}, id="issuer"),
        pytest.param({"claims": {"aud": "another-client"}}, id="audience"),
        pytest.param({"claims": {"aud": None}}, id="missing-audience"),
        pytest.param({"claims": {"aud": []}}, id="empty-audience"),
        pytest.param({"claims": {"aud": [CLIENT_ID, 1], "azp": CLIENT_ID}}, id="bad-audience"),
        pytest.param({"claims": {"aud": [CLIENT_ID, "other"], "azp": CLIENT_ID}}, id="extra-last"),
        pytest.param({"claims": {"aud": ["other", CLIENT_ID], "azp": CLIENT_ID}}, id="extra-first"),
        pytest.param({"claims": {"aud": [CLIENT_ID, "another"]}}, id="audiences-without-azp"),
        pytest.param(
            {"claims": {"aud": [CLIENT_ID, "another"], "azp": "another"}}, id="foreign-azp"
        ),
        pytest.param({"claims": {"azp": "another"}}, id="azp"),
        pytest.param({"claims": {"exp": int(time.time()) - 120}}, id="expired"),
        pytest.param({"claims": {"exp": None}}, id="no-expiry"),
        pytest.param({"claims": {"iat": int(time.time()) + 3600}}, id="future-iat"),
        pytest.param({"claims": {"nonce": "x" * 43}}, id="nonce"),
        pytest.param({"claims": {"nonce": None}}, id="no-nonce"),
        pytest.param({"claims": {"nonce": "нонс"}}, id="non-ascii-nonce"),
        pytest.param({"claims": {"nonce": "\ud800"}}, id="surrogate-nonce"),
        pytest.param({"raw_token": list_algorithm}, id="algorithm-not-string"),
        pytest.param({"claims": {"sub": None}}, id="no-subject"),
        pytest.param({"claims": {"sub": ""}}, id="empty-subject"),
        pytest.param({"claims": {"sub": "a" * 256}}, id="long-subject"),
        pytest.param({"claims": {"sub": "café"}}, id="non-ascii-subject"),
        pytest.param({"claims": {"sub": 1}}, id="numeric-subject"),
        pytest.param({"claims": {"iat": None}}, id="missing-iat"),
        pytest.param({"algorithm": "HS256"}, id="symmetric"),
        pytest.param({"raw_token": unsigned}, id="unsigned"),
        pytest.param({"kid": "unknown"}, id="unknown-key"),
        pytest.param({"header": {"kid": None}, "jwks_kids": ["k1", "k2"]}, id="ambiguous-key"),
        pytest.param({"id_token": False}, id="no-id-token"),
    ],
)
async def test_invalid_id_tokens_are_refused(idp, unused_tcp_port, change):
    for name, value in change.items():
        setattr(idp, name, value)
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert callback.query["state"] == "client-state"
        assert "code" not in callback.query
        assert not any("/code/" in key for key in server.store.records)
        # The provider answered, so the refusal comes from the ID token checks.
        assert idp.fetches["token"] == 1


@pytest.mark.parametrize(
    "max_age, age, accepted",
    [
        ("60", 5, True),
        ("60", 120, True),
        ("60", 121, False),
        ("60", -61, False),
        ("0", 0, True),
        ("0", 61, False),
    ],
)
async def test_max_age_across_provider_instances(idp, unused_tcp_port, max_age, age, accepted):
    now = int(time.time())
    idp.claims = {"auth_time": now - age}
    params = {"max_age": max_age}
    first = provider(idp, extra_authorize_params=params)
    second = provider(idp, extra_authorize_params=params)
    async with mcp_server(first, unused_tcp_port) as (server, client):
        with patch("aiohttp_tiny_mcp.oauth.oidc.time", wraps=time) as clock:
            clock.time.return_value = now
            callback, target = await sign_in(server, client, idp, callback_provider=second)
        assert target.query["max_age"] == max_age
        assert ("code" in callback.query) is accepted
        if not accepted:
            assert callback.query["error"] == "temporarily_unavailable"


@pytest.mark.parametrize("auth_time", [None, "123", True, []])
async def test_max_age_requires_signed_auth_time(idp, unused_tcp_port, auth_time):
    idp.claims = {"auth_time": auth_time}
    idp.userinfo["auth_time"] = int(time.time())
    oidc = provider(idp, userinfo=True, extra_authorize_params={"max_age": "60"})
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert "code" not in callback.query


@pytest.mark.parametrize("name", ["iat", "exp", "nbf"])
@pytest.mark.parametrize("value", ["number", True, None, [], {}, float("inf"), float("nan")])
async def test_invalid_date_types_are_refused(idp, unused_tcp_port, name, value):
    if value == "number":
        value = str(int(time.time()))

    def signed(claims):
        return jwt.encode({**claims, name: value}, idp.key, algorithm="RS256")

    idp.raw_token = signed
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert "code" not in callback.query


@pytest.mark.parametrize("length", [1, 255])
async def test_valid_subject_and_fractional_dates(idp, unused_tcp_port, length):
    now = time.time()
    idp.claims = {"sub": "a" * length, "iat": now, "nbf": now, "exp": now + 300}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


async def test_single_audience_array_is_accepted(idp, unused_tcp_port):
    idp.claims = {"aud": [CLIENT_ID], "azp": CLIENT_ID}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


async def test_expiry_within_leeway_is_accepted(idp, unused_tcp_port):
    idp.claims = {"exp": int(time.time()) - 30}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


async def test_rotated_key_is_fetched_again_at_most_once_a_minute(idp, unused_tcp_port):
    oidc = provider(idp)
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        assert "code" in (await sign_in(server, client, idp))[0].query
        idp.kid = idp.jwks_kids[0] = "k2"
        age(oidc, 120)
        assert "code" in (await sign_in(server, client, idp))[0].query
        assert idp.fetches["jwks"] == 2
        idp.kid = "k3"
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert idp.fetches["jwks"] == 2


async def test_discovery_failure_is_retried_on_the_next_sign_in(idp, unused_tcp_port):
    idp.discovery = {"issuer": "https://other.example"}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert callback.query["state"] == "client-state"
        idp.discovery = {}
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query
        assert idp.fetches["discovery"] == 2


@pytest.mark.parametrize(
    "discovery",
    [
        pytest.param({"jwks_uri": None}, id="no-jwks"),
        pytest.param({"token_endpoint": "ftp://example.com/token"}, id="bad-endpoint"),
        pytest.param({"id_token_signing_alg_values_supported": ["HS256", "none"]}, id="no-alg"),
        pytest.param({"id_token_signing_alg_values_supported": [{}]}, id="alg-not-string"),
        pytest.param({"id_token_signing_alg_values_supported": "RS256"}, id="alg-not-list"),
        pytest.param(
            {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}, id="no-secret-method"
        ),
        pytest.param(
            {"token_endpoint_auth_methods_supported": "client_secret_basic"}, id="methods-not-list"
        ),
    ],
)
async def test_invalid_discovery_documents_are_refused(idp, unused_tcp_port, discovery):
    idp.discovery = discovery
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"


async def test_userinfo_flag_requires_a_userinfo_endpoint(idp, unused_tcp_port):
    idp.discovery = {"userinfo_endpoint": None}
    async with mcp_server(provider(idp, userinfo=True), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"


async def test_metadata_url_reaches_a_provider_with_a_public_issuer(idp, unused_tcp_port):
    idp.issuer = "https://id.example.com"
    oidc = OIDC(
        "https://id.example.com",
        CLIENT_ID,
        "idp-secret",
        metadata_url=idp.origin + "/.well-known/openid-configuration",
    )
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


async def test_consent_page_allows_the_discovered_authorization_origin(idp, unused_tcp_port):
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        server.clients["console"] = OAuthClient(
            "console", [server.origin + "/console/oauth-callback"], require_consent=True
        )
        response = await client.get("/oauth/authorize", params=parameters(server))
        assert response.status == 200, await response.text()
        assert idp.origin in response.headers["Content-Security-Policy"]


async def test_provider_unreachable_before_consent_redirects_with_an_error(unused_tcp_port):
    oidc = OIDC("http://127.0.0.1:9", CLIENT_ID, "idp-secret")
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        response = await client.get(
            "/oauth/authorize", params=parameters(server), allow_redirects=False
        )
        assert response.status == 303
        assert URL(response.headers["Location"]).query["error"] == "temporarily_unavailable"


@pytest.mark.parametrize(
    "options",
    [
        {"scopes": ("profile",)},
        {"extra_authorize_params": {"nonce": "fixed"}},
        {"extra_authorize_params": {"max_age": "-1"}},
        {"extra_authorize_params": {"max_age": "1.5"}},
        {"extra_authorize_params": {"max_age": ""}},
        {"metadata_url": "ftp://example.com/metadata"},
    ],
)
def test_invalid_configuration(options):
    with pytest.raises(ValueError):
        OIDC("https://id.example.com", CLIENT_ID, **options)


def test_issuer_with_a_query_is_refused():
    with pytest.raises(ValueError):
        OIDC("https://id.example.com?tenant=1", CLIENT_ID)


async def test_extra_authorize_params_are_sent(idp):
    oidc = provider(idp, extra_authorize_params={"prompt": "consent"})
    async with ClientSession() as http:
        target = URL(
            await oidc.authorization_url(
                http, redirect_uri="https://mcp.example/cb", state="s", challenge="c", nonce="n"
            )
        )
    assert target.query["prompt"] == "consent"
    assert target.query["nonce"] == "n"


@pytest.mark.parametrize(
    "methods, expected",
    [
        (["client_secret_post"], "client_secret_post"),
        (["client_secret_post", "client_secret_basic"], "client_secret_basic"),
    ],
)
async def test_client_secret_method_comes_from_discovery(idp, unused_tcp_port, methods, expected):
    idp.discovery = {"token_endpoint_auth_methods_supported": methods}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query
        assert idp.client_auth == [expected]


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
async def test_registered_client_method_controls_the_request(idp, unused_tcp_port, method):
    idp.discovery = {
        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"]
    }
    oidc = provider(idp, token_endpoint_auth_method=method)
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query
        assert idp.client_auth == [method]


@pytest.mark.parametrize("registered, accepted", [(None, True), ("RS512", True), ("RS256", False)])
async def test_registered_signing_algorithm(idp, unused_tcp_port, registered, accepted):
    idp.discovery = {"id_token_signing_alg_values_supported": ["RS256", "RS512"]}
    idp.algorithm = "RS512"
    oidc = provider(idp, id_token_signed_response_alg=registered)
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert idp.fetches["token"] == 1
        assert ("code" in callback.query) is accepted
        if not accepted:
            assert callback.query["error"] == "temporarily_unavailable"


async def test_missing_algorithm_list_allows_only_rs256(idp, unused_tcp_port):
    idp.discovery = {}
    oidc = provider(idp, id_token_signed_response_alg="RS512")
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert not idp.token_queries


async def test_registered_post_requires_provider_support(idp, unused_tcp_port):
    oidc = provider(idp, token_endpoint_auth_method="client_secret_post")
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert callback.query["error"] == "temporarily_unavailable"
        assert not idp.token_queries


def test_invalid_registered_client_method(idp):
    with pytest.raises(ValueError):
        provider(idp, token_endpoint_auth_method="unknown")
    with pytest.raises(ValueError):
        OIDC(idp.issuer, CLIENT_ID, token_endpoint_auth_method="client_secret_basic")


@pytest.mark.parametrize("algorithm", ["none", "HS256", "unknown"])
def test_invalid_registered_algorithm(idp, algorithm):
    with pytest.raises(ValueError):
        provider(idp, id_token_signed_response_alg=algorithm)


async def test_public_client_can_discover_without_a_secret(idp):
    idp.discovery = {"token_endpoint_auth_methods_supported": ["none"]}
    async with ClientSession() as http:
        found = await OIDC(idp.issuer, CLIENT_ID).discover(http)
        assert not found.endpoints.client_secret


@pytest.mark.parametrize(
    "client_id, secret, encoded",
    [
        ("id:1", "s p/+", b"id%3A1:s+p%2F%2B"),
        ("a +/:%é", "b +/:%é", b"a+%2B%2F%3A%25%C3%A9:b+%2B%2F%3A%25%C3%A9"),
    ],
)
async def test_basic_client_authentication_encodes_credentials(client_id, secret, encoded):
    seen = []

    async def token(request):
        seen.append((request.headers["Authorization"], dict(await request.post())))
        return web.json_response({"access_token": "a", "token_type": "Bearer"})

    app = web.Application()
    app.router.add_post("/token", token)
    async with TestServer(app) as server, ClientSession() as http:
        oauth = OAuthProvider(
            name="Example",
            authorize_url=str(server.make_url("/authorize")),
            token_url=str(server.make_url("/token")),
            client_id=client_id,
            client_secret=secret,
            scopes=(),
            profile=no_profile,
            token_endpoint_auth_method="client_secret_basic",
        )
        await oauth.exchange(http, code="c", redirect_uri="https://mcp.example/cb", verifier="v")
    header, body = seen[0]
    assert header == "Basic " + base64.b64encode(encoded).decode()
    pair = base64.b64decode(header.removeprefix("Basic ")).decode()
    assert [unquote_plus(value) for value in pair.split(":")] == [client_id, secret]
    assert "client_secret" not in body


def test_unknown_client_authentication_method_is_refused():
    with pytest.raises(ValueError):
        OAuthProvider(
            name="Example",
            authorize_url="https://id.example.com/authorize",
            token_url="https://id.example.com/token",
            client_id="id",
            scopes=(),
            profile=no_profile,
            token_endpoint_auth_method="private_key_jwt",
        )


async def test_non_string_algorithms_in_discovery_are_ignored(idp, unused_tcp_port):
    idp.discovery = {"id_token_signing_alg_values_supported": [{}, ["RS256"], "RS256"]}
    async with mcp_server(provider(idp), unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query


def id_token(idp, nonce, *, kid="k1"):
    now = int(time.time())
    claims = {
        "iss": idp.issuer,
        "sub": "user-1",
        "aud": CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": nonce,
    }
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, idp.key, algorithm="RS256", headers=headers)


@pytest.mark.parametrize("kid", ["k1", None], ids=["same-kid", "no-kid"])
async def test_a_key_replaced_without_a_new_kid_is_fetched_again(idp, kid):
    oidc = provider(idp)
    async with ClientSession() as http:
        assert (await oidc.verify_id_token(http, id_token(idp, "n", kid=kid), nonce="n"))["sub"]
        idp.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        age(oidc, 120)
        assert (await oidc.verify_id_token(http, id_token(idp, "n", kid=kid), nonce="n"))["sub"]
        assert idp.fetches["jwks"] == 2
        # A second replacement within a minute is not fetched.
        idp.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with pytest.raises(UpstreamAuthError):
            await oidc.verify_id_token(http, id_token(idp, "n", kid=kid), nonce="n")
        assert idp.fetches["jwks"] == 2


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_concurrent_discovery_shares_failure_and_retries(idp, cancel_first):
    oidc = provider(idp)
    idp.discovery_gate = asyncio.Event()
    idp.discovery = {"issuer": "https://other.example"}
    async with ClientSession() as http:
        calls = [asyncio.create_task(oidc.discover(http)) for _ in range(5)]
        await idp.discovery_started.wait()
        if cancel_first:
            first = calls.pop(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        idp.discovery_gate.set()
        results = await asyncio.gather(*calls, return_exceptions=True)
        assert all(isinstance(result, UpstreamAuthError) for result in results)
        assert idp.fetches["discovery"] == 1

        idp.discovery = {}
        found = await oidc.discover(http)
        assert await oidc.discover(http) is found
        assert idp.fetches["discovery"] == 2
        assert await provider(idp).discover(http) is not found
        assert idp.fetches["discovery"] == 3


async def test_last_discovery_waiter_stops_the_request(idp):
    oidc = provider(idp)
    idp.discovery_gate = asyncio.Event()
    async with ClientSession() as http:
        call = asyncio.create_task(oidc.discover(http))
        await idp.discovery_started.wait()
        pending = oidc.pending_discovery
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert pending.done()
        idp.discovery_gate.set()
        await oidc.discover(http)
        assert idp.fetches["discovery"] == 2


async def test_concurrent_sign_ins_fetch_discovery_and_keys_once(idp):
    oidc = provider(idp)
    async with ClientSession() as http:
        await asyncio.gather(
            *(
                oidc.authorization_url(
                    http, redirect_uri="https://mcp.example/cb", state="s", challenge="c", nonce="n"
                )
                for _ in range(5)
            )
        )
        assert idp.fetches["discovery"] == 1
        await asyncio.gather(
            *(oidc.verify_id_token(http, id_token(idp, "n"), nonce="n") for _ in range(5))
        )
        assert idp.fetches["jwks"] == 1
        idp.kid = idp.jwks_kids[0] = "k2"
        age(oidc, 120)
        await asyncio.gather(
            *(oidc.verify_id_token(http, id_token(idp, "n", kid="k2"), nonce="n") for _ in range(5))
        )
        assert idp.fetches["jwks"] == 2


async def test_a_jwks_older_than_five_minutes_is_fetched_again(idp):
    oidc = provider(idp)
    async with ClientSession() as http:
        await oidc.verify_id_token(http, id_token(idp, "n"), nonce="n")
        await oidc.verify_id_token(http, id_token(idp, "n"), nonce="n")
        assert idp.fetches["jwks"] == 1
        # The provider removes key k1, for example after a compromise.
        idp.jwks_kids = ["k2"]
        age(oidc, 301)
        with pytest.raises(UpstreamAuthError):
            await oidc.verify_id_token(http, id_token(idp, "n"), nonce="n")
        assert idp.fetches["jwks"] == 2


async def test_failed_jwks_fetches_wait_a_minute(idp):
    oidc = provider(idp)
    async with ClientSession() as http:
        await oidc.verify_id_token(http, id_token(idp, "n"), nonce="n")
        idp.jwks_status = 503
        idp.kid = idp.jwks_kids[0] = "k2"
        age(oidc, 120)
        for _ in range(3):
            with pytest.raises(UpstreamAuthError):
                await oidc.verify_id_token(http, id_token(idp, "n", kid="k2"), nonce="n")
        assert idp.fetches["jwks"] == 2
        # Keys that are still young keep working while the provider fails.
        idp.kid = "k1"
        idp.jwks_kids = ["k1"]
        assert (await oidc.verify_id_token(http, id_token(idp, "n"), nonce="n"))["sub"]
        assert idp.fetches["jwks"] == 2


async def test_metadata_url_and_token_endpoint_can_have_a_query(idp, unused_tcp_port):
    idp.discovery = {"token_endpoint": idp.origin + "/token?tenant=t1"}
    oidc = OIDC(
        idp.issuer,
        CLIENT_ID,
        "idp-secret",
        metadata_url=idp.origin + "/.well-known/openid-configuration?p=signin",
    )
    async with mcp_server(oidc, unused_tcp_port) as (server, client):
        callback, _ = await sign_in(server, client, idp)
        assert "code" in callback.query
        assert idp.token_queries == [{"tenant": "t1"}]
