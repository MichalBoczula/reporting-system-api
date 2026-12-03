"""Single-tenant Entra v2 access tokens for the board API."""

from uuid import UUID

import jwt
from fastapi import HTTPException
from jwt.exceptions import PyJWKClientConnectionError


class Access:
    def __init__(self, tenant, audience, scope="access_as_user"):
        self.tenant, self.audience = str(UUID(tenant)), str(UUID(audience))
        self.issuer = f"https://login.microsoftonline.com/{self.tenant}/v2.0"
        self.keys = jwt.PyJWKClient(f"https://login.microsoftonline.com/{self.tenant}/discovery/v2.0/keys", timeout=5)
        self.scope = scope

    def authorize(self, authorization, role):
        scheme, _, token = (authorization or "").partition(" ")
        try:
            if scheme.lower() != "bearer" or not token or len(token) > 16384:
                raise jwt.InvalidTokenError()
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "nbf", "tid", "iss", "aud", "ver", "oid"]},
            )
            if (
                claims["tid"] != self.tenant
                or claims["ver"] != "2.0"
                or not isinstance(claims["oid"], str)
                or not claims["oid"]
            ):
                raise jwt.InvalidTokenError()
            scopes = claims.get("scp")
            app = claims.get("idtyp") == "app" and scopes is None
            if (claims.get("idtyp") == "app" and scopes is not None) or (not app and not isinstance(scopes, str)):
                raise jwt.InvalidTokenError()
        except PyJWKClientConnectionError as exc:
            raise HTTPException(503, "Signing keys unavailable") from exc
        except jwt.PyJWTError as exc:
            raise HTTPException(401, "Invalid or missing access token", headers={"WWW-Authenticate": "Bearer"}) from exc
        if not app and self.scope not in scopes.split():
            raise HTTPException(403, "Missing delegated API permission")
        roles = claims.get("roles")
        if not isinstance(roles, list) or role not in roles:
            raise HTTPException(403, "Missing reporting role")
        return claims["oid"]
