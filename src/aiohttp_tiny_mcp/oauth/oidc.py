"""OpenID Connect sign-in. Install aiohttp-tiny-mcp[jwt] to use this module."""

from __future__ import annotations

import asyncio
import math
import secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard

try:
    import jwt
except ImportError as error:
    raise ImportError("OpenID Connect requires aiohttp-tiny-mcp[jwt]") from error

from aiohttp import ClientSession
from yarl import URL

from .provider import Identity, OAuthProvider, UpstreamAuthError, checked_url, provider_json

LEEWAY = 60
# PyJWKClient uses the same JWKS lifetime. A key that the provider removes stops working after it.
JWKS_MAX_AGE = 300
JWKS_REFRESH = 60
# Symmetric algorithms need the client secret as the key. The "none" algorithm has no signature.
ASYMMETRIC = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
        "EdDSA",
    }
)


@dataclass
class Discovery:
    """Provider metadata and signing keys that one OIDC instance keeps after discovery."""

    endpoints: OAuthProvider
    algorithms: frozenset[str]
    jwks_uri: str
    userinfo_endpoint: str
    jwks: Mapping[str, Any] | None = None
    fetched_at: float = field(default=float("-inf"))
    attempted_at: float = field(default=float("-inf"))


def numeric_date(value: object) -> TypeGuard[int | float]:
    """A JWT date is a finite JSON number."""
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


async def no_profile(tokens: dict[str, Any], http: ClientSession) -> Identity:
    raise TypeError("OIDC verifies the identity in identify()")


class OIDC(OAuthProvider):
    """OpenID Connect authorization-code sign-in with discovery.

    The first sign-in fetches the discovery document and keeps it. The provider
    always checks the ID token signature with keys from jwks_uri. It also checks
    iss, aud, azp, exp, iat and nonce. Set userinfo to add the claims of the
    userinfo endpoint; its sub must be the ID token sub. Set metadata_url when
    the server reaches the provider at an address other than the issuer.
    """

    issuer: str
    userinfo: bool
    metadata_url: str
    max_age: int | None
    discovery: Discovery | None

    def __init__(
        self,
        issuer: str,
        client_id: str,
        client_secret: str = "",
        *,
        scopes: Sequence[str] = ("openid", "profile", "email"),
        userinfo: bool = False,
        metadata_url: str = "",
        name: str = "OpenID Connect",
        token_endpoint_auth_method: str | None = None,
        id_token_signed_response_alg: str | None = None,
        extra_authorize_params: Mapping[str, str] | None = None,
    ) -> None:
        if checked_url(issuer).query_string:
            raise ValueError("the OpenID Connect issuer must not contain a query")
        if "openid" not in scopes:
            raise ValueError("OpenID Connect scopes must contain openid")
        params = dict(extra_authorize_params or {})
        if "nonce" in params:
            raise ValueError("the provider sets the nonce for each sign-in")
        self.max_age = None
        if "max_age" in params:
            age = params["max_age"]
            if not isinstance(age, str) or not age.isascii() or not age.isdecimal():
                raise ValueError("max_age must be a nonnegative integer in seconds")
            self.max_age = int(age)
        metadata_url = metadata_url or issuer.rstrip("/") + "/.well-known/openid-configuration"
        checked_url(metadata_url, query=True)
        if (
            id_token_signed_response_alg is not None
            and id_token_signed_response_alg not in ASYMMETRIC
        ):
            raise ValueError("the ID token requires a supported asymmetric signing algorithm")
        self.id_token_signed_response_alg = id_token_signed_response_alg
        self.auto_auth_method = token_endpoint_auth_method is None
        if token_endpoint_auth_method is None:
            token_endpoint_auth_method = "client_secret_post"
        elif not client_secret:
            raise ValueError("the selected authentication method requires a client secret")
        # The issuer is a placeholder until discovery supplies the real endpoints.
        super().__init__(
            name=name,
            authorize_url=issuer,
            token_url=issuer,
            client_id=client_id,
            scopes=tuple(scopes),
            profile=no_profile,
            client_secret=client_secret,
            token_endpoint_auth_method=token_endpoint_auth_method,
            extra_authorize_params=params,
        )
        self.issuer = issuer
        self.userinfo = userinfo
        self.metadata_url = metadata_url
        self.discovery = None
        self.pending_discovery: asyncio.Task[Discovery] | None = None
        self.discovery_waiters = 0
        self.fetching = asyncio.Lock()

    async def discover(self, http: ClientSession) -> Discovery:
        """Fetch the discovery document once. A failure is not kept, so the next call retries."""
        if self.discovery is not None:
            return self.discovery
        if self.pending_discovery is None:
            self.pending_discovery = asyncio.create_task(self.fetch_discovery(http))
        task = self.pending_discovery
        self.discovery_waiters += 1
        try:
            self.discovery = await asyncio.shield(task)
            return self.discovery
        finally:
            if self.pending_discovery is task:
                self.discovery_waiters -= 1
                if task.done():
                    self.discovery_waiters = 0
                    self.pending_discovery = None
                elif not self.discovery_waiters:
                    self.pending_discovery = None
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def fetch_discovery(self, http: ClientSession) -> Discovery:
        data = await provider_json(
            http, "GET", self.metadata_url, headers={"Accept": "application/json"}
        )
        if data.get("issuer") != self.issuer:
            raise UpstreamAuthError("The discovery document belongs to another issuer.")
        try:
            supported = data.get("id_token_signing_alg_values_supported", ["RS256"])
            # OpenID Connect Discovery 1.0 makes client_secret_basic the default method.
            methods = data.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
            if not isinstance(supported, list) or not isinstance(methods, list):
                raise TypeError("the discovery document lists must be JSON arrays")
            choices = (
                ("client_secret_basic", "client_secret_post")
                if self.auto_auth_method
                else (self.token_endpoint_auth_method,)
            )
            method = next((name for name in choices if name in methods), None)
            if self.client_secret and method is None:
                raise ValueError("the provider has no compatible client authentication method")
            endpoints = OAuthProvider(
                name=self.name,
                authorize_url=data["authorization_endpoint"],
                token_url=data["token_endpoint"],
                client_id=self.client_id,
                scopes=self.scopes,
                profile=no_profile,
                client_secret=self.client_secret,
                extra_authorize_params=self.extra_authorize_params,
                token_endpoint_auth_method=method or "client_secret_post",
            )
            jwks_uri = str(checked_url(data["jwks_uri"], query=True))
            userinfo = ""
            if self.userinfo:
                userinfo = str(checked_url(data["userinfo_endpoint"], query=True))
        except (KeyError, TypeError, ValueError) as error:
            raise UpstreamAuthError("The discovery document is incomplete or invalid.") from error
        algorithms = frozenset(name for name in supported if isinstance(name, str)) & ASYMMETRIC
        if self.id_token_signed_response_alg is not None:
            algorithms = algorithms.intersection((self.id_token_signed_response_alg,))
        if not algorithms:
            raise UpstreamAuthError("The provider has no compatible ID token algorithm.")
        return Discovery(endpoints, algorithms, jwks_uri, userinfo)

    async def authorization_url(
        self, http: ClientSession, *, redirect_uri: str, state: str, challenge: str, nonce: str
    ) -> str:
        discovery = await self.discover(http)
        target = await discovery.endpoints.authorization_url(
            http, redirect_uri=redirect_uri, state=state, challenge=challenge, nonce=nonce
        )
        return str(URL(target).update_query(nonce=nonce))

    async def exchange(
        self, http: ClientSession, *, code: str, redirect_uri: str, verifier: str
    ) -> dict[str, Any]:
        discovery = await self.discover(http)
        tokens = await discovery.endpoints.exchange(
            http, code=code, redirect_uri=redirect_uri, verifier=verifier
        )
        if not isinstance(tokens.get("id_token"), str):
            raise UpstreamAuthError("The identity provider returned no ID token.")
        return tokens

    async def identify(
        self, tokens: dict[str, Any], http: ClientSession, *, nonce: str
    ) -> Identity:
        discovery = await self.discover(http)
        claims = await self.verify_id_token(http, tokens.get("id_token"), nonce=nonce)
        data = {}
        if self.userinfo:

            async def verify_userinfo(token: str) -> dict:
                return await self.verified_claims(http, discovery, token, userinfo=True)

            data = await provider_json(
                http,
                "GET",
                discovery.userinfo_endpoint,
                verify_jwt=verify_userinfo,
                headers={
                    "Accept": "application/json, application/jwt",
                    "Authorization": f"Bearer {tokens['access_token']}",
                },
            )
            if data.get("sub") != claims["sub"]:
                raise UpstreamAuthError("The userinfo response belongs to another subject.")
        for contact in ("email", "phone_number"):
            value = claims.get(contact, data.get(contact))
            for source in (data, claims):
                if not isinstance(value, str) or not value or source.get(contact) != value:
                    source.pop(contact + "_verified", None)
        return Identity(sub=claims["sub"], provider=self.issuer, claims={**data, **claims})

    async def verify_id_token(self, http: ClientSession, token: Any, *, nonce: str) -> dict:
        """Return the claims of a valid ID token. Raise UpstreamAuthError for all failures."""
        discovery = await self.discover(http)
        if not isinstance(token, str) or not nonce:
            raise UpstreamAuthError("The identity provider returned no ID token.")
        claims = await self.verified_claims(http, discovery, token)
        audience = claims["aud"]
        if isinstance(audience, list) and any(value != self.client_id for value in audience):
            raise UpstreamAuthError("The ID token has an untrusted audience.")
        several = isinstance(audience, list) and len(audience) > 1
        if (several or "azp" in claims) and claims.get("azp") != self.client_id:
            raise UpstreamAuthError("The ID token was issued to another client.")
        received = claims.get("nonce")
        # compare_digest accepts only ASCII strings. The server nonce is ASCII.
        if (
            not isinstance(received, str)
            or not received.isascii()
            or not secrets.compare_digest(received, nonce)
        ):
            raise UpstreamAuthError("The ID token nonce does not match.")
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.isascii() or not 1 <= len(subject) <= 255:
            raise UpstreamAuthError("The ID token has no valid subject.")
        if self.max_age is not None:
            auth_time = claims.get("auth_time")
            now = int(time.time())
            if (
                not numeric_date(auth_time)
                or not now - self.max_age - LEEWAY <= auth_time <= now + LEEWAY
            ):
                raise UpstreamAuthError("The ID token has no valid authentication time.")
        return claims

    async def verified_claims(
        self,
        http: ClientSession,
        discovery: Discovery,
        token: str,
        *,
        userinfo: bool = False,
    ) -> dict:
        """Decode the token with a key from the JWKS.

        When no key matches, or the signature does not match, fetch the JWKS
        again and try once more. The provider can rotate a key under the same
        kid, or replace its only key without a kid.
        """
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as error:
            raise UpstreamAuthError("The provider JWT is malformed.") from error
        algorithm = header.get("alg")
        if not isinstance(algorithm, str) or algorithm not in discovery.algorithms:
            raise UpstreamAuthError("The provider JWT uses an algorithm that is not allowed.")
        kid = header.get("kid")
        if kid is not None and not isinstance(kid, str):
            raise UpstreamAuthError("The provider JWT has an invalid key identifier.")
        required = ["iss", "sub", "aud"]
        if not userinfo:
            required.extend(["exp", "iat"])
        for refresh in (False, True):
            jwks = await self.signing_keys(http, discovery, refresh=refresh)
            if jwks is None:
                break
            key = self.find_key(jwks, kid, algorithm)
            if key is None:
                continue
            try:
                claims = jwt.decode(
                    token,
                    key,
                    algorithms=[algorithm],
                    audience=self.client_id,
                    issuer=self.issuer,
                    leeway=LEEWAY,
                    options={"require": required},
                )
            except jwt.InvalidSignatureError:
                continue
            except (jwt.InvalidTokenError, TypeError, ValueError, OverflowError) as error:
                raise UpstreamAuthError("The provider JWT is not valid.") from error
            for name in ("exp", "iat", "nbf"):
                if name in claims and not numeric_date(claims[name]):
                    raise UpstreamAuthError("The provider JWT has an invalid time value.")
            return claims
        raise UpstreamAuthError("No provider key verifies the JWT signature.")

    async def signing_keys(
        self, http: ClientSession, discovery: Discovery, *, refresh: bool
    ) -> Mapping[str, Any] | None:
        """Return a JWKS younger than JWKS_MAX_AGE, or None when no fetch is permitted yet.

        Fetch the JWKS when it is missing or too old. With refresh, fetch it
        again also when it is still young. Start a fetch not more than once a
        minute, also after a failed fetch. A caller that waited for another
        fetch uses its result and does not fetch again.
        """
        seen = discovery.fetched_at
        async with self.fetching:
            now = time.monotonic()
            young = discovery.jwks is not None and now - discovery.fetched_at < JWKS_MAX_AGE
            if young and (not refresh or discovery.fetched_at != seen):
                return discovery.jwks
            if now - discovery.attempted_at < JWKS_REFRESH:
                return None
            discovery.attempted_at = now
            discovery.jwks = await provider_json(
                http, "GET", discovery.jwks_uri, headers={"Accept": "application/json"}
            )
            discovery.fetched_at = time.monotonic()
            return discovery.jwks

    @staticmethod
    def find_key(jwks: Mapping[str, Any], kid: str | None, algorithm: str) -> jwt.PyJWK | None:
        """Select the one signature key that matches kid and the algorithm."""
        keys = jwks.get("keys")
        if not isinstance(keys, list):
            return None
        candidates = [
            key
            for key in keys
            if isinstance(key, dict)
            and key.get("use", "sig") == "sig"
            and key.get("alg", algorithm) == algorithm
            and (kid is None or key.get("kid") == kid)
        ]
        found = []
        for candidate in candidates:
            try:
                found.append(jwt.PyJWK(candidate, algorithm))
            except (jwt.PyJWTError, KeyError, TypeError, ValueError):
                continue
        # Without kid, more than one matching key makes the choice ambiguous.
        return found[0] if len(found) == 1 or (found and kid is not None) else None


__all__ = ["OIDC"]
