"""Local SQLite-backed OAuth 2.1 + PKCE Authorization Server Provider for Gemini App.

All credentials, clients, authorization codes, and tokens live exclusively on the
local Windows machine inside ``data/oauth.db`` (never on the VPS).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

DEFAULT_SCOPES = ["mcp:tools"]

# Official Google / Gemini Connected Apps redirect hosts.
GOOGLE_REDIRECT_HOSTS = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
        "vertexaisearch.cloud.google.com",
        "gemini.google.com",
    }
)

STATIC_CLIENT_DEFAULT_REDIRECTS = [
    "https://oauth-redirect.googleusercontent.com/r/gemini",
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    "https://gemini.google.com/oauth/callback",
]

AUTH_CODE_TTL_SECONDS = 180
PENDING_CONSENT_TTL_SECONDS = 300
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_ACCESS_GRACE_SECONDS = 180
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
MAX_DYNAMIC_CLIENTS = 32
MAX_FAILED_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 60

OAUTH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS owner_auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    salt_hex TEXT NOT NULL,
    passcode_hash_hex TEXT NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_json TEXT NOT NULL,
    is_static INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_authorizations (
    request_id TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL,
    code_challenge TEXT NOT NULL,
    state TEXT,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL,
    code_challenge TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    subject TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS access_tokens (
    token_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    refresh_token_hash TEXT,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    subject TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS refresh_tokens (
    token_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    resource TEXT,
    subject TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at REAL NOT NULL
);
"""


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _hash_passcode(passcode: str, salt: bytes) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, 200_000)
    return digest.hex()


@dataclass(frozen=True)
class OwnerBootstrapResult:
    """Credentials generated during initial setup (kept strictly local)."""

    owner_passcode: str | None
    static_client_id: str
    static_client_secret: str
    newly_initialized: bool


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class LocalOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """OAuth 2.1 + PKCE + DCR provider storing all state strictly in local SQLite."""

    def __init__(
        self,
        db_path: Path,
        issuer_url: str,
        *,
        canonical_issuer: str | None = None,
        default_resource_url: str | None = None,
        allowed_redirect_hosts: frozenset[str] | None = None,
        allow_local_redirects: bool = False,
    ) -> None:
        self.db_path = db_path
        self.issuer_url = issuer_url.rstrip("/")
        # RFC 9207: iss in redirect must match Authorization Server Metadata `issuer` byte-for-byte.
        self.canonical_issuer = canonical_issuer or self.issuer_url
        self.default_resource_url = default_resource_url or f"{self.issuer_url}/mcp"
        self.allowed_redirect_hosts = (
            set(allowed_redirect_hosts)
            if allowed_redirect_hosts is not None
            else set(GOOGLE_REDIRECT_HOSTS)
        )
        self.allow_local_redirects = allow_local_redirects
        self._init_db()

    def _init_db(self) -> None:
        with _connect(self.db_path) as conn:
            conn.executescript(OAUTH_SCHEMA_SQL)

    def validate_redirect_uri(self, uri: str) -> bool:
        """Allow only HTTPS Google/Gemini redirect domains (plus localhost when testing)."""
        parsed = urlparse(uri)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if parsed.scheme == "https" and host in self.allowed_redirect_hosts:
            return True
        if self.allow_local_redirects and host in ("localhost", "127.0.0.1"):
            return parsed.scheme in ("http", "https")
        return False

    def ensure_owner_and_static_client(
        self,
        *,
        initial_passcode: str | None = None,
    ) -> OwnerBootstrapResult:
        """Ensure an owner passcode hash and a fallback static OAuth client exist."""
        now = time.time()
        created_passcode: str | None = None
        newly_initialized = False

        with _connect(self.db_path) as conn:
            owner_row = conn.execute("SELECT id FROM owner_auth WHERE id = 1").fetchone()
            if not owner_row:
                raw_passcode = initial_passcode or secrets.token_urlsafe(18)
                salt = secrets.token_bytes(16)
                conn.execute(
                    """
                    INSERT INTO owner_auth (id, salt_hex, passcode_hash_hex, failed_attempts, locked_until, updated_at)
                    VALUES (1, ?, ?, 0, 0, ?)
                    """,
                    (salt.hex(), _hash_passcode(raw_passcode, salt), now),
                )
                created_passcode = raw_passcode
                newly_initialized = True

            static_row = conn.execute(
                "SELECT client_id, client_json FROM oauth_clients WHERE is_static = 1 LIMIT 1"
            ).fetchone()
            if static_row:
                info = OAuthClientInformationFull.model_validate_json(static_row["client_json"])
                static_id = info.client_id or static_row["client_id"]
                static_secret = info.client_secret or ""
            else:
                static_id = f"gemini-local-{secrets.token_hex(6)}"
                static_secret = secrets.token_urlsafe(32)
                redirects = list(STATIC_CLIENT_DEFAULT_REDIRECTS)
                if self.allow_local_redirects:
                    redirects.append("http://127.0.0.1/callback")
                info = OAuthClientInformationFull(
                    client_id=static_id,
                    client_secret=static_secret,
                    client_id_issued_at=int(now),
                    client_secret_expires_at=0,
                    client_name="Gemini App Static Client",
                    redirect_uris=redirects,
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                    token_endpoint_auth_method="client_secret_post",
                    scope=" ".join(DEFAULT_SCOPES),
                )
                conn.execute(
                    "INSERT INTO oauth_clients (client_id, client_json, is_static, created_at) VALUES (?, ?, 1, ?)",
                    (static_id, info.model_dump_json(), now),
                )

        return OwnerBootstrapResult(
            owner_passcode=created_passcode,
            static_client_id=static_id,
            static_client_secret=static_secret,
            newly_initialized=newly_initialized,
        )

    def rotate_owner_passcode(self, new_passcode: str | None = None) -> str:
        """Rotate the local owner approval passcode and reset lockout state."""
        raw_passcode = new_passcode or secrets.token_urlsafe(18)
        salt = secrets.token_bytes(16)
        now = time.time()
        with _connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO owner_auth (id, salt_hex, passcode_hash_hex, failed_attempts, locked_until, updated_at)
                VALUES (1, ?, ?, 0, 0, ?)
                ON CONFLICT(id) DO UPDATE SET
                    salt_hex = excluded.salt_hex,
                    passcode_hash_hex = excluded.passcode_hash_hex,
                    failed_attempts = 0,
                    locked_until = 0,
                    updated_at = excluded.updated_at
                """,
                (salt.hex(), _hash_passcode(raw_passcode, salt), now),
            )
        return raw_passcode

    def verify_owner_passcode(self, candidate: str) -> tuple[bool, str]:
        """Verify owner passcode in constant time with brute-force lockout protection."""
        now = time.time()
        with _connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM owner_auth WHERE id = 1").fetchone()
            if not row:
                return False, "Owner passcode not initialized."
            if row["locked_until"] and now < row["locked_until"]:
                remaining = int(row["locked_until"] - now) + 1
                return False, f"Too many failed attempts. Retry in {remaining}s."

            salt = bytes.fromhex(row["salt_hex"])
            expected = row["passcode_hash_hex"]
            actual = _hash_passcode(candidate.strip(), salt)
            if hmac.compare_digest(actual, expected):
                conn.execute(
                    "UPDATE owner_auth SET failed_attempts = 0, locked_until = 0 WHERE id = 1"
                )
                return True, "ok"

            attempts = int(row["failed_attempts"]) + 1
            locked_until = now + LOCKOUT_SECONDS if attempts >= MAX_FAILED_LOGIN_ATTEMPTS else 0
            conn.execute(
                "UPDATE owner_auth SET failed_attempts = ?, locked_until = ? WHERE id = 1",
                (attempts if locked_until == 0 else 0, locked_until),
            )
            if locked_until:
                return False, f"Invalid passcode. Locked for {LOCKOUT_SECONDS}s."
            return False, "Invalid owner passcode."

    def revoke_all_tokens(self) -> dict[str, int]:
        """Emergency kill switch: immediately revoke every active code and token."""
        with _connect(self.db_path) as conn:
            c1 = conn.execute("DELETE FROM access_tokens").rowcount
            c2 = conn.execute("DELETE FROM refresh_tokens").rowcount
            c3 = conn.execute("DELETE FROM auth_codes").rowcount
            c4 = conn.execute("DELETE FROM pending_authorizations").rowcount
        return {
            "revoked_access_tokens": c1,
            "revoked_refresh_tokens": c2,
            "revoked_auth_codes": c3,
            "cleared_pending_requests": c4,
        }

    def get_summary(self) -> dict[str, Any]:
        """Return non-secret OAuth status counts."""
        now = int(time.time())
        with _connect(self.db_path) as conn:
            clients = conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]
            active_access = conn.execute(
                "SELECT COUNT(*) FROM access_tokens WHERE expires_at > ?", (now,)
            ).fetchone()[0]
            active_refresh = conn.execute(
                "SELECT COUNT(*) FROM refresh_tokens WHERE expires_at > ?", (now,)
            ).fetchone()[0]
            static_row = conn.execute(
                "SELECT client_id FROM oauth_clients WHERE is_static = 1 LIMIT 1"
            ).fetchone()
        return {
            "issuer_url": self.issuer_url,
            "registered_clients": clients,
            "static_client_id": static_row["client_id"] if static_row else None,
            "active_access_tokens": active_access,
            "active_refresh_tokens": active_refresh,
            "allowed_redirect_hosts": sorted(self.allowed_redirect_hosts),
        }

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT client_json FROM oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
        if not row:
            return None
        return OAuthClientInformationFull.model_validate_json(row["client_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="At least one redirect_uri is required.",
            )
        for uri in client_info.redirect_uris:
            if not self.validate_redirect_uri(str(uri)):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=(
                        f"Redirect URI '{uri}' is not in the allowed Google/Gemini domains."
                    ),
                )

        if not client_info.client_id:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="client_id was not populated.",
            )

        now = time.time()
        with _connect(self.db_path) as conn:
            dyn_count = conn.execute(
                "SELECT COUNT(*) FROM oauth_clients WHERE is_static = 0"
            ).fetchone()[0]
            if dyn_count >= MAX_DYNAMIC_CLIENTS:
                conn.execute(
                    """
                    DELETE FROM oauth_clients
                    WHERE client_id IN (
                        SELECT client_id FROM oauth_clients
                        WHERE is_static = 0
                        ORDER BY created_at ASC
                        LIMIT ?
                    )
                    """,
                    (dyn_count - MAX_DYNAMIC_CLIENTS + 1,),
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO oauth_clients (client_id, client_json, is_static, created_at)
                VALUES (?, ?, 0, ?)
                """,
                (client_info.client_id, client_info.model_dump_json(), now),
            )

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        redirect_str = str(params.redirect_uri)
        if not self.validate_redirect_uri(redirect_str):
            raise AuthorizeError(
                error="invalid_request",
                error_description=f"Disallowed redirect_uri: {redirect_str}",
            )

        request_id = secrets.token_urlsafe(24)
        csrf_token = secrets.token_urlsafe(24)
        expires_at = time.time() + PENDING_CONSENT_TTL_SECONDS
        scopes = params.scopes or list(DEFAULT_SCOPES)

        with _connect(self.db_path) as conn:
            conn.execute("DELETE FROM pending_authorizations WHERE expires_at < ?", (time.time(),))
            conn.execute(
                """
                INSERT INTO pending_authorizations (
                    request_id, csrf_token, client_id, redirect_uri,
                    redirect_uri_provided_explicitly, code_challenge, state,
                    scopes_json, resource, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    csrf_token,
                    client.client_id,
                    redirect_str,
                    1 if params.redirect_uri_provided_explicitly else 0,
                    params.code_challenge,
                    params.state,
                    json.dumps(scopes),
                    params.resource,
                    expires_at,
                ),
            )

        return f"{self.issuer_url}/consent?req={request_id}"

    def get_pending_authorization(self, request_id: str) -> dict[str, Any] | None:
        now = time.time()
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM pending_authorizations WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if not row or row["expires_at"] < now:
                if row:
                    conn.execute(
                        "DELETE FROM pending_authorizations WHERE request_id = ?", (request_id,)
                    )
                return None
            data = dict(row)
            client_row = conn.execute(
                "SELECT client_json FROM oauth_clients WHERE client_id = ?",
                (data["client_id"],),
            ).fetchone()
        data["scopes"] = json.loads(data["scopes_json"])
        if client_row:
            c = OAuthClientInformationFull.model_validate_json(client_row["client_json"])
            data["client_name"] = c.client_name or c.client_id
        else:
            data["client_name"] = data["client_id"]
        return data

    def complete_pending_authorization(
        self,
        request_id: str,
        *,
        approved: bool,
    ) -> str:
        """Consume a pending consent request and build the final RFC 9207 redirect URL."""
        pending = self.get_pending_authorization(request_id)
        if not pending:
            raise ValueError("Authorization request expired or not found.")

        with _connect(self.db_path) as conn:
            conn.execute("DELETE FROM pending_authorizations WHERE request_id = ?", (request_id,))

            if not approved:
                return construct_redirect_uri(
                    pending["redirect_uri"],
                    error="access_denied",
                    error_description="Owner denied authorization.",
                    state=pending["state"],
                    iss=self.canonical_issuer,
                )

            raw_code = secrets.token_urlsafe(32)
            expires_at = time.time() + AUTH_CODE_TTL_SECONDS
            conn.execute(
                """
                INSERT INTO auth_codes (
                    code_hash, client_id, redirect_uri, redirect_uri_provided_explicitly,
                    code_challenge, scopes_json, resource, subject, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'local-owner', ?)
                """,
                (
                    _sha256_hex(raw_code),
                    pending["client_id"],
                    pending["redirect_uri"],
                    pending["redirect_uri_provided_explicitly"],
                    pending["code_challenge"],
                    pending["scopes_json"],
                    pending["resource"],
                    expires_at,
                ),
            )

        return construct_redirect_uri(
            pending["redirect_uri"],
            code=raw_code,
            state=pending["state"],
            iss=self.canonical_issuer,
        )

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        code_hash = _sha256_hex(authorization_code)
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM auth_codes WHERE code_hash = ? AND client_id = ?",
                (code_hash, client.client_id),
            ).fetchone()
        if not row:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes_json"]),
            expires_at=float(row["expires_at"]),
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["redirect_uri_provided_explicitly"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        code_hash = _sha256_hex(authorization_code.code)
        now = time.time()
        access_raw = secrets.token_urlsafe(36)
        refresh_raw = secrets.token_urlsafe(42)
        access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
        refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS
        scopes = authorization_code.scopes or list(DEFAULT_SCOPES)
        effective_resource = authorization_code.resource or self.default_resource_url

        with _connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM auth_codes WHERE code_hash = ? AND client_id = ?",
                (code_hash, client.client_id),
            )
            if cur.rowcount == 0:
                raise TokenError(error="invalid_grant", error_description="Authorization code already used.")

            refresh_hash = _sha256_hex(refresh_raw)
            conn.execute(
                """
                INSERT INTO refresh_tokens (token_hash, client_id, scopes_json, resource, subject, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    refresh_hash,
                    client.client_id,
                    json.dumps(scopes),
                    effective_resource,
                    authorization_code.subject or "local-owner",
                    refresh_exp,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO access_tokens (token_hash, client_id, refresh_token_hash, scopes_json, resource, subject, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _sha256_hex(access_raw),
                    client.client_id,
                    refresh_hash,
                    json.dumps(scopes),
                    effective_resource,
                    authorization_code.subject or "local-owner",
                    access_exp,
                    now,
                ),
            )

        return OAuthToken(
            access_token=access_raw,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scopes),
            refresh_token=refresh_raw,
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        token_hash = _sha256_hex(refresh_token)
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM refresh_tokens WHERE token_hash = ? AND client_id = ?",
                (token_hash, client.client_id),
            ).fetchone()
        if not row or row["expires_at"] < int(time.time()):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        old_hash = _sha256_hex(refresh_token.token)
        now = time.time()
        new_access = secrets.token_urlsafe(36)
        new_refresh = secrets.token_urlsafe(42)
        new_refresh_hash = _sha256_hex(new_refresh)
        access_exp = int(now) + ACCESS_TOKEN_TTL_SECONDS
        grace_exp = int(now) + max(0, int(REFRESH_ACCESS_GRACE_SECONDS))
        refresh_exp = int(now) + REFRESH_TOKEN_TTL_SECONDS
        effective_scopes = scopes or refresh_token.scopes or list(DEFAULT_SCOPES)
        effective_resource = refresh_token.resource or self.default_resource_url

        with _connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM refresh_tokens WHERE token_hash = ? AND client_id = ?",
                (old_hash, client.client_id),
            )
            if cur.rowcount == 0:
                raise TokenError(error="invalid_grant", error_description="Refresh token invalid or already rotated.")
            # Purge already-expired tokens and give still-valid access tokens from this
            # chain a short grace window so in-flight MCP tool calls don't 401 mid-turn
            # when OpenAuth pre-refreshes before the 1-hour expiry.
            conn.execute("DELETE FROM access_tokens WHERE expires_at <= ?", (int(now),))
            conn.execute(
                """
                UPDATE access_tokens
                SET expires_at = MIN(expires_at, ?), refresh_token_hash = ?
                WHERE refresh_token_hash = ?
                """,
                (grace_exp, new_refresh_hash, old_hash),
            )
            conn.execute(
                """
                INSERT INTO refresh_tokens (token_hash, client_id, scopes_json, resource, subject, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_refresh_hash,
                    client.client_id,
                    json.dumps(effective_scopes),
                    effective_resource,
                    refresh_token.subject or "local-owner",
                    refresh_exp,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO access_tokens (token_hash, client_id, refresh_token_hash, scopes_json, resource, subject, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _sha256_hex(new_access),
                    client.client_id,
                    new_refresh_hash,
                    json.dumps(effective_scopes),
                    effective_resource,
                    refresh_token.subject or "local-owner",
                    access_exp,
                    now,
                ),
            )

        return OAuthToken(
            access_token=new_access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(effective_scopes),
            refresh_token=new_refresh,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = _sha256_hex(token)
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM access_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) <= int(time.time()):
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = _sha256_hex(token.token)
        with _connect(self.db_path) as conn:
            if isinstance(token, AccessToken):
                row = conn.execute(
                    "SELECT refresh_token_hash FROM access_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                conn.execute("DELETE FROM access_tokens WHERE token_hash = ?", (token_hash,))
                if row and row["refresh_token_hash"]:
                    conn.execute(
                        "DELETE FROM refresh_tokens WHERE token_hash = ?",
                        (row["refresh_token_hash"],),
                    )
            else:
                conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (token_hash,))
                conn.execute(
                    "DELETE FROM access_tokens WHERE refresh_token_hash = ?",
                    (token_hash,),
                )
