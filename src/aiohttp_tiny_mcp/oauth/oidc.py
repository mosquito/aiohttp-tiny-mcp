"""OpenID Connect sign-in. Install aiohttp-tiny-mcp[jwt] to use this module."""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

try:
    import jwt
except ImportError as error:
    raise ImportError("OpenID Connect requires aiohttp-tiny-mcp[jwt]") from error

from aiohttp import ClientSession
from yarl import URL

from .provider import Identity, OAuthProvider, UpstreamAuthError, checked_url, provider_json

LEEWAY = 60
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
        extra_authorize_params: Mapping[str, str] | None = None,
    ) -> None:
        if checked_url(issuer).query_string:
            raise ValueError("the OpenID Connect issuer must not contain a query")
        if "openid" not in scopes:
            raise ValueError("OpenID Connect scopes must contain openid")
        if "nonce" in (extra_authorize_params or {}):
            raise ValueError("the provider sets the nonce for each sign-in")
        metadata_url = metadata_url or issuer.rstrip("/") + "/.well-known/openid-configuration"
        checked_url(metadata_url)
        # The issuer is a placeholder until discovery supplies the real endpoints.
        super().__init__(
            name=name,
            authorize_url=issuer,
            token_url=issuer,
            client_id=client_id,
            scopes=tuple(scopes),
            profile=no_profile,
            client_secret=client_secret,
            extra_authorize_params=dict(extra_authorize_params or {}),
        )
        self.issuer = issuer
        self.userinfo = userinfo
        self.metadata_url = metadata_url
        self.discovery = None

    async def discover(self, http: ClientSession) -> Discovery:
        """Fetch the discovery document once. A failure is not kept, so the next call retries."""
        if self.discovery is not None:
            return self.discovery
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
            method = next(
                (name for name in ("client_secret_basic", "client_secret_post") if name in methods),
                None,
            )
            if self.client_secret and method is None:
                raise ValueError("the provider supports no client secret method")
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
        algorithms = frozenset(supported) & ASYMMETRIC
        if not algorithms:
            raise UpstreamAuthError("The provider supports no asymmetric ID token algorithm.")
        self.discovery = Discovery(endpoints, algorithms, jwks_uri, userinfo)
        return self.discovery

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
        if self.userinfo:
            data = await provider_json(
                http,
                "GET",
                discovery.userinfo_endpoint,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {tokens['access_token']}",
                },
            )
            if data.get("sub") != claims["sub"]:
                raise UpstreamAuthError("The userinfo response belongs to another subject.")
            # Signed ID token claims take precedence over userinfo claims.
            claims = {**data, **claims}
        return Identity(sub=claims["sub"], provider=self.issuer, claims=claims)

    async def verify_id_token(self, http: ClientSession, token: Any, *, nonce: str) -> dict:
        """Return the claims of a valid ID token. Raise UpstreamAuthError for all failures."""
        discovery = await self.discover(http)
        if not isinstance(token, str) or not nonce:
            raise UpstreamAuthError("The identity provider returned no ID token.")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as error:
            raise UpstreamAuthError("The ID token is malformed.") from error
        algorithm = header.get("alg")
        if algorithm not in discovery.algorithms:
            raise UpstreamAuthError("The ID token uses an algorithm that is not allowed.")
        kid = header.get("kid")
        key = await self.signing_key(
            http, discovery, kid if isinstance(kid, str) else None, algorithm
        )
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[algorithm],
                audience=self.client_id,
                issuer=self.issuer,
                leeway=LEEWAY,
                options={"require": ["iss", "sub", "aud", "exp", "iat"]},
            )
        except jwt.InvalidTokenError as error:
            raise UpstreamAuthError("The ID token is not valid.") from error
        audience = claims["aud"]
        several = isinstance(audience, list) and len(audience) > 1
        if (several or "azp" in claims) and claims.get("azp") != self.client_id:
            raise UpstreamAuthError("The ID token was issued to another client.")
        received = claims.get("nonce")
        if not isinstance(received, str) or not secrets.compare_digest(received, nonce):
            raise UpstreamAuthError("The ID token nonce does not match.")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise UpstreamAuthError("The ID token has no subject.")
        return claims

    async def signing_key(
        self, http: ClientSession, discovery: Discovery, kid: str | None, algorithm: str
    ) -> jwt.PyJWK:
        """Find the key in the JWKS.

        Fetch the JWKS again for an unknown key, but not more than once a minute.
        """
        for refresh in (False, True):
            if discovery.jwks is None or refresh:
                if refresh and time.monotonic() - discovery.fetched_at < JWKS_REFRESH:
                    break
                discovery.jwks = await provider_json(
                    http, "GET", discovery.jwks_uri, headers={"Accept": "application/json"}
                )
                discovery.fetched_at = time.monotonic()
            found = self.find_key(discovery.jwks, kid, algorithm)
            if found is not None:
                return found
        raise UpstreamAuthError("The ID token signing key is unknown.")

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
