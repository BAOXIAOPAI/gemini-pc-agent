"""OAuth 2.1 Authorization Server & Protected Resource Metadata for Gemini PC Agent.

Implements MCP Authorization for Gemini Web Custom Apps (zero external dependencies
beyond Starlette + Python stdlib):
  - RFC 9728: Protected Resource Metadata (`/.well-known/oauth-protected-resource[/mcp]`)
  - RFC 8414: Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
  - RFC 7591: Dynamic Client Registration (`POST /oauth/register`) with strict Gemini
              OAuth redirect URI allowlist (fail-closed)
  - OAuth 2.1: Authorization Code flow with mandatory PKCE S256 (`GET/POST /oauth/authorize`),
               interactive local password/admin-token + optional TOTP 2FA login & consent
  - RFC 9207: Authorization Server Issuer Identification (`iss` on redirect response)
  - RFC 8707: Resource Indicators (audience binding to canonical `/mcp` resource)
  - OAuth 2.1: Token endpoint (`POST /oauth/token`) with single-use authorization code
               replay detection and rotating refresh tokens (replay revokes grant family)
  - RFC 7009: Token Revocation (`POST /oauth/revoke`)

CLI password management (run locally so password never enters chat/shell history):
    python oauth_server.py --set-password
    python oauth_server.py --clear-password
    python oauth_server.py --status
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit, urlunsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

import config as cfg
import platform_os as pos
import security

BASE_DIR = Path(__file__).resolve().parent
OAUTH_STORE_FILE = BASE_DIR / "oauth_store.json"
OAUTH_PASSWORD_FILE = BASE_DIR / "oauth-password.txt"

AUTH_CODE_TTL_SECONDS = 60
LOGIN_NONCE_TTL_SECONDS = 600
MAX_REGISTERED_CLIENTS = 50
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SECONDS = 300
DCR_MAX_PER_HOUR = 20
PBKDF2_ITERATIONS = 310_000
CSRF_COOKIE_NAME = "gpa_oauth_csrf"
DEFAULT_SCOPE = "mcp:tools"
ALLOWED_SCOPES = ("mcp:tools",)

# Official Google Gemini Web OAuth redirect hosts (strictly HTTPS + /r/ or /a/ path)
DEFAULT_GOOGLE_REDIRECT_HOSTS = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
    }
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

_CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")
_CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")

_store_lock = threading.RLock()
_cached_store_sig: tuple[int, int] | None = None
_cached_store: dict[str, Any] | None = None

# Ephemeral in-memory state (never persisted to disk)
_auth_codes: dict[str, dict[str, Any]] = {}
_login_nonces: dict[str, dict[str, Any]] = {}
_login_fails: dict[str, list[float]] = {}
_dcr_hits: dict[str, list[float]] = {}
_refresh_grace_cache: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# Hashing & PBKDF2 password helpers
# ---------------------------------------------------------------------------


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${iterations}${salt_b64}${dk_b64}"


def verify_password_hash(password: str, encoded: str) -> bool:
    parts = encoded.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = base64.b64decode(parts[2].encode("ascii"))
        expected_dk = base64.b64decode(parts[3].encode("ascii"))
    except Exception:
        return False
    if iterations < 10_000 or not salt or not expected_dk:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(computed, expected_dk)


def has_custom_password() -> bool:
    if not OAUTH_PASSWORD_FILE.exists():
        return False
    try:
        raw = OAUTH_PASSWORD_FILE.read_text(encoding="utf-8-sig").strip()
        return raw.startswith("pbkdf2_sha256$")
    except OSError:
        return False


def set_oauth_password(password: str) -> None:
    if not password or len(password) < 8:
        raise ValueError("OAuth password must be at least 8 characters long.")
    encoded = hash_password(password)
    OAUTH_PASSWORD_FILE.write_text(encoded + "\n", encoding="utf-8")
    pos.restrict_file_permissions(OAUTH_PASSWORD_FILE)
    security.audit_log("oauth_password_set", "dedicated PBKDF2 password configured")


def clear_oauth_password() -> bool:
    if OAUTH_PASSWORD_FILE.exists():
        OAUTH_PASSWORD_FILE.unlink(missing_ok=True)
        security.audit_log("oauth_password_cleared", "reverted to admin-token.txt login")
        return True
    return False


def _load_admin_token() -> str:
    token_name = str(cfg.get("admin.token_file", "admin-token.txt"))
    token_path = BASE_DIR / token_name
    if not token_path.exists():
        return ""
    try:
        return token_path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def _verify_login_credential(secret_input: str) -> bool:
    candidate = str(secret_input or "")
    if not candidate:
        return False
    if has_custom_password():
        try:
            stored = OAUTH_PASSWORD_FILE.read_text(encoding="utf-8-sig").strip()
        except OSError:
            return False
        return verify_password_hash(candidate, stored)
    admin_tok = _load_admin_token()
    if not admin_tok:
        return False
    return hmac.compare_digest(candidate.strip(), admin_tok)


def _totp_is_active() -> bool:
    return bool(cfg.get("admin.totp", False)) and bool(security.load_totp_secret())


# ---------------------------------------------------------------------------
# Persistent store (multi-process safe via mtime+size reload)
# ---------------------------------------------------------------------------


def _empty_store() -> dict[str, Any]:
    return {
        "version": 1,
        "clients": {},
        "grants": {},
        "access_tokens": {},
        "refresh_tokens": {},
    }


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load_store(*, force: bool = False) -> dict[str, Any]:
    global _cached_store_sig, _cached_store
    with _store_lock:
        sig = _file_sig(OAUTH_STORE_FILE)
        if sig is None:
            _cached_store_sig = None
            _cached_store = _empty_store()
            return _cached_store
        if not force and _cached_store is not None and sig == _cached_store_sig:
            return _cached_store
        data = security._read_json_retry(OAUTH_STORE_FILE, None)
        if not isinstance(data, dict):
            data = _empty_store()
        for key in ("clients", "grants", "access_tokens", "refresh_tokens"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        data.setdefault("version", 1)
        _cached_store = data
        _cached_store_sig = sig
        return data


def _save_store(store: dict[str, Any]) -> None:
    global _cached_store_sig, _cached_store
    with _store_lock:
        _prune_expired_tokens_locked(store)
        security._write_json_atomic(OAUTH_STORE_FILE, store)
        pos.restrict_file_permissions(OAUTH_STORE_FILE)
        _cached_store = store
        _cached_store_sig = _file_sig(OAUTH_STORE_FILE)


def _prune_expired_tokens_locked(store: dict[str, Any]) -> None:
    now = time.time()
    # Keep recently revoked/used refresh tokens briefly for replay detection (up to 7 days)
    grace = 7 * 86400
    store["access_tokens"] = {
        h: rec
        for h, rec in store.get("access_tokens", {}).items()
        if float(rec.get("expires_at", 0)) > now - 300
    }
    store["refresh_tokens"] = {
        h: rec
        for h, rec in store.get("refresh_tokens", {}).items()
        if float(rec.get("expires_at", 0)) > now - grace
    }


def _evict_refresh_grace_for_grant_locked(grant_id: str) -> None:
    for k in [k for k, v in _refresh_grace_cache.items() if v.get("grant_id") == grant_id]:
        _refresh_grace_cache.pop(k, None)


def _revoke_grant_locked(store: dict[str, Any], grant_id: str, *, reason: str = "revoked") -> bool:
    grant = store.get("grants", {}).get(grant_id)
    if not grant:
        return False
    now_iso = datetime.now().isoformat(timespec="seconds")
    grant["revoked"] = True
    grant["revoked_at"] = now_iso
    grant["revoked_reason"] = reason
    for rec in store.get("access_tokens", {}).values():
        if rec.get("grant_id") == grant_id:
            rec["revoked"] = True
    for rec in store.get("refresh_tokens", {}).values():
        if rec.get("grant_id") == grant_id:
            rec["revoked"] = True
    _evict_refresh_grace_for_grant_locked(grant_id)
    return True


def list_grants_summary() -> dict[str, Any]:
    """Return redacted summary of registered OAuth clients & grants for Admin Dashboard."""
    with _store_lock:
        store = _load_store(force=True)
        now = time.time()
        grants_out: list[dict[str, Any]] = []
        for gid, g in store.get("grants", {}).items():
            active_at = sum(
                1
                for rec in store.get("access_tokens", {}).values()
                if rec.get("grant_id") == gid and not rec.get("revoked") and float(rec.get("expires_at", 0)) > now
            )
            active_rt = sum(
                1
                for rec in store.get("refresh_tokens", {}).values()
                if rec.get("grant_id") == gid
                and not rec.get("revoked")
                and not rec.get("used")
                and float(rec.get("expires_at", 0)) > now
            )
            grants_out.append(
                {
                    "grant_id": gid,
                    "client_id": g.get("client_id", ""),
                    "client_name": g.get("client_name", ""),
                    "scope": g.get("scope", DEFAULT_SCOPE),
                    "resource": g.get("resource", ""),
                    "created_at": g.get("created_at", ""),
                    "last_used_at": g.get("last_used_at", ""),
                    "revoked": bool(g.get("revoked", False)),
                    "revoked_at": g.get("revoked_at", ""),
                    "revoked_reason": g.get("revoked_reason", ""),
                    "active_access_tokens": active_at,
                    "active_refresh_tokens": active_rt,
                }
            )
        clients_out = [
            {
                "client_id": cid,
                "client_name": c.get("client_name", ""),
                "redirect_uris": list(c.get("redirect_uris") or []),
                "token_endpoint_auth_method": c.get("token_endpoint_auth_method", "none"),
                "created_at": c.get("created_at", ""),
            }
            for cid, c in store.get("clients", {}).items()
        ]
        return {
            "auth_mode": str(cfg.get("auth.mode", "oauth")).lower(),
            "custom_password_set": has_custom_password(),
            "totp_required": _totp_is_active(),
            "grants": sorted(grants_out, key=lambda x: x.get("created_at", ""), reverse=True),
            "clients": sorted(clients_out, key=lambda x: x.get("created_at", ""), reverse=True),
        }


def revoke_grant(grant_id: str, *, reason: str = "admin_revoked") -> bool:
    with _store_lock:
        store = _load_store(force=True)
        changed = _revoke_grant_locked(store, grant_id, reason=reason)
        if changed:
            _save_store(store)
            security.audit_log("oauth_grant_revoked", f"grant_id={grant_id} reason={reason}")
        return changed


def revoke_all_grants(*, clear_clients: bool = False, reason: str = "emergency_kill") -> int:
    with _store_lock:
        store = _load_store(force=True)
        count = 0
        for gid in list(store.get("grants", {}).keys()):
            if not store["grants"][gid].get("revoked"):
                count += 1
            _revoke_grant_locked(store, gid, reason=reason)
        store["access_tokens"] = {}
        store["refresh_tokens"] = {}
        if clear_clients:
            store["clients"] = {}
            store["grants"] = {}
        _auth_codes.clear()
        _login_nonces.clear()
        _refresh_grace_cache.clear()
        _save_store(store)
        security.audit_log("oauth_revoke_all", f"revoked={count} clear_clients={clear_clients} reason={reason}")
        return count


def reset_ephemeral_state_for_tests() -> None:
    """Clear in-memory rate limits, codes, nonces, and store cache (for isolated tests)."""
    global _cached_store_sig, _cached_store
    with _store_lock:
        _auth_codes.clear()
        _login_nonces.clear()
        _login_fails.clear()
        _dcr_hits.clear()
        _refresh_grace_cache.clear()
        _cached_store_sig = None
        _cached_store = None


# ---------------------------------------------------------------------------
# Origin, resource, and redirect URI validation
# ---------------------------------------------------------------------------


def resolve_public_base_url(request: Request | None = None, *, headers: dict[str, str] | None = None) -> str:
    configured = str(cfg.get("auth.public_base_url", "") or "").strip().rstrip("/")
    if configured and (configured.startswith("https://") or configured.startswith("http://")):
        return configured

    hdrs: dict[str, str] = {}
    scheme = "http"
    if request is not None:
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        scheme = request.url.scheme or "http"
    elif headers is not None:
        hdrs = {k.lower(): v for k, v in headers.items()}

    xf_proto = hdrs.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if xf_proto in ("http", "https"):
        scheme = xf_proto

    host = hdrs.get("x-forwarded-host", "").split(",")[0].strip() or hdrs.get("host", "").strip()
    if host:
        host_only = host.split(":")[0].lower()
        if host_only.endswith(".ts.net") or host_only.endswith(".trycloudflare.com"):
            scheme = "https"
        return f"{scheme}://{host}".rstrip("/")

    port = int(cfg.get("server.port", 8767))
    return f"http://127.0.0.1:{port}"


def _canonical_resource(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/mcp"


def _resource_matches(candidate: str | None, base_url: str) -> bool:
    if not candidate:
        return True
    clean = str(candidate).strip().rstrip("/")
    base = base_url.rstrip("/")
    return clean == f"{base}/mcp" or clean == base


def is_redirect_uri_allowed(uri: str) -> tuple[bool, str]:
    raw = str(uri or "").strip()
    if not raw or len(raw) > 2048:
        return False, "redirect_uri is empty or too long"
    try:
        parsed = urlsplit(raw)
    except Exception:
        return False, "redirect_uri is malformed"

    if parsed.fragment:
        return False, "redirect_uri must not contain a fragment"
    if parsed.username or parsed.password:
        return False, "redirect_uri must not contain userinfo"
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()
    path = parsed.path or ""

    if not host:
        return False, "redirect_uri missing host"

    # Loopback allowed for local testing / RFC 8252 native clients
    if host in LOOPBACK_HOSTS:
        if scheme not in ("http", "https"):
            return False, "loopback redirect_uri must use http or https"
        return True, ""

    # Official Google Gemini Web OAuth redirect hosts
    if host in DEFAULT_GOOGLE_REDIRECT_HOSTS:
        if scheme != "https":
            return False, "Google redirect_uri must use https"
        if not (path.startswith("/r/") or path.startswith("/a/")):
            return False, "Google redirect_uri path must start with /r/ or /a/"
        return True, ""

    # Optional user-configured extra HTTPS redirect hosts
    extra_hosts = {
        str(h).strip().lower()
        for h in (cfg.get("auth.oauth_allowed_redirect_hosts", []) or [])
        if str(h).strip()
    }
    if host in extra_hosts:
        if scheme != "https":
            return False, "configured redirect_uri host must use https"
        return True, ""

    return False, f"redirect_uri host '{host}' is not on the strict allowlist"


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client else "127.0.0.1"


def _normalize_scope(raw_scope: str | None) -> str:
    if not raw_scope or not str(raw_scope).strip():
        return DEFAULT_SCOPE
    parts = [p for p in str(raw_scope).strip().split() if p in ALLOWED_SCOPES]
    return " ".join(dict.fromkeys(parts)) if parts else DEFAULT_SCOPE


def _no_store_json(payload: dict[str, Any], *, status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    hdrs = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if headers:
        hdrs.update(headers)
    return JSONResponse(payload, status_code=status_code, headers=hdrs)


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parsed = urlsplit(url)
    existing = parse_qs(parsed.query, keep_blank_values=True)
    merged: list[tuple[str, str]] = []
    for k, vals in existing.items():
        for v in vals:
            merged.append((k, v))
    for k, v in params.items():
        if v is not None:
            merged.append((k, v))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(merged), ""))


# ---------------------------------------------------------------------------
# Token verification (called on every authenticated /mcp request)
# ---------------------------------------------------------------------------


def verify_access_token(token: str, *, expected_base_url: str) -> tuple[bool, dict[str, Any] | None, str]:
    raw = str(token or "").strip()
    if not raw or len(raw) < 16:
        return False, None, "invalid_token"

    tok_hash = _sha256_hex(raw)
    now = time.time()
    with _store_lock:
        store = _load_store(force=False)
        rec = store.get("access_tokens", {}).get(tok_hash)
        if not rec:
            # Force reload once in case another process just wrote a brand new token
            store = _load_store(force=True)
            rec = store.get("access_tokens", {}).get(tok_hash)
        if not rec:
            return False, None, "invalid_token"
        if rec.get("revoked"):
            return False, None, "invalid_token"
        if float(rec.get("expires_at", 0)) <= now:
            return False, None, "invalid_token"

        grant_id = str(rec.get("grant_id") or "")
        grant = store.get("grants", {}).get(grant_id)
        if not grant or grant.get("revoked"):
            return False, None, "invalid_token"

        tok_res = str(rec.get("resource") or "")
        if tok_res and not _resource_matches(tok_res, expected_base_url):
            return False, None, "invalid_token"

        return True, {
            "grant_id": grant_id,
            "client_id": rec.get("client_id", ""),
            "scope": rec.get("scope", DEFAULT_SCOPE),
            "resource": tok_res or _canonical_resource(expected_base_url),
        }, ""


# ---------------------------------------------------------------------------
# OAuth 2.1 HTTP route handlers
# ---------------------------------------------------------------------------


async def well_known_protected_resource(request: Request) -> JSONResponse:
    base = resolve_public_base_url(request)
    node_name = cfg.get_node_name()
    return _no_store_json(
        {
            "resource": _canonical_resource(base),
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": list(ALLOWED_SCOPES),
            "resource_name": node_name,
        }
    )


async def well_known_authorization_server(request: Request) -> JSONResponse:
    base = resolve_public_base_url(request)
    return _no_store_json(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "revocation_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": list(ALLOWED_SCOPES),
            "authorization_response_iss_parameter_supported": True,
        }
    )


async def oauth_register(request: Request) -> JSONResponse:
    """RFC 7591 Dynamic Client Registration with strict Gemini redirect URI allowlist."""
    ip = _client_ip(request)
    now = time.time()
    recent_dcr = [t for t in _dcr_hits.get(ip, []) if now - t < 3600]
    _dcr_hits[ip] = recent_dcr
    if len(recent_dcr) >= DCR_MAX_PER_HOUR:
        return _no_store_json(
            {"error": "invalid_client_metadata", "error_description": "Registration rate limit exceeded."},
            status_code=429,
        )

    try:
        body = await request.json()
        if not isinstance(body, dict):
            return _no_store_json({"error": "invalid_client_metadata", "error_description": "JSON object required."}, status_code=400)
    except Exception:
        return _no_store_json({"error": "invalid_client_metadata", "error_description": "Invalid JSON body."}, status_code=400)

    redirect_uris = body.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _no_store_json(
            {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be a non-empty list."},
            status_code=400,
        )
    if len(redirect_uris) > 10:
        return _no_store_json(
            {"error": "invalid_redirect_uri", "error_description": "Too many redirect_uris."},
            status_code=400,
        )

    clean_uris: list[str] = []
    for raw_uri in redirect_uris:
        if not isinstance(raw_uri, str):
            return _no_store_json({"error": "invalid_redirect_uri", "error_description": "redirect_uri must be a string."}, status_code=400)
        ok, reason = is_redirect_uri_allowed(raw_uri)
        if not ok:
            security.audit_log("oauth_dcr_rejected", f"ip={ip} uri={raw_uri[:120]!r} reason={reason}")
            return _no_store_json(
                {"error": "invalid_redirect_uri", "error_description": reason},
                status_code=400,
            )
        clean_uris.append(raw_uri.strip())

    auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
    if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
        return _no_store_json(
            {"error": "invalid_client_metadata", "error_description": f"Unsupported token_endpoint_auth_method: {auth_method}"},
            status_code=400,
        )

    raw_grants = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(raw_grants, list) or not set(raw_grants).issubset({"authorization_code", "refresh_token"}):
        return _no_store_json(
            {"error": "invalid_client_metadata", "error_description": "Unsupported grant_types."},
            status_code=400,
        )
    grant_types = list(dict.fromkeys(raw_grants))
    if "authorization_code" not in grant_types:
        grant_types.insert(0, "authorization_code")

    raw_resp = body.get("response_types") or ["code"]
    if not isinstance(raw_resp, list) or any(r != "code" for r in raw_resp):
        return _no_store_json(
            {"error": "invalid_client_metadata", "error_description": "Only response_type 'code' is supported."},
            status_code=400,
        )

    client_name = str(body.get("client_name") or "MCP Client").strip()[:80] or "MCP Client"
    scope = _normalize_scope(body.get("scope"))
    client_id = f"gpa_cli_{secrets.token_urlsafe(18)}"
    client_secret: str | None = None
    client_secret_hash = ""
    if auth_method in ("client_secret_post", "client_secret_basic"):
        client_secret = f"gpa_cs_{secrets.token_urlsafe(32)}"
        client_secret_hash = _sha256_hex(client_secret)

    issued_at = int(now)
    record = {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": clean_uris,
        "grant_types": grant_types,
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "client_secret_hash": client_secret_hash,
        "scope": scope,
        "client_id_issued_at": issued_at,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }

    with _store_lock:
        store = _load_store(force=True)
        clients = store.setdefault("clients", {})
        if len(clients) >= MAX_REGISTERED_CLIENTS:
            # Prune oldest client that has no active non-revoked grant
            active_cids = {
                g.get("client_id")
                for g in store.get("grants", {}).values()
                if not g.get("revoked")
            }
            ordered = sorted(clients.items(), key=lambda kv: int(kv[1].get("client_id_issued_at", 0)))
            for old_cid, _ in ordered:
                if len(clients) < MAX_REGISTERED_CLIENTS:
                    break
                if old_cid not in active_cids:
                    clients.pop(old_cid, None)
            if len(clients) >= MAX_REGISTERED_CLIENTS:
                return _no_store_json(
                    {"error": "invalid_client_metadata", "error_description": "Maximum registered clients reached."},
                    status_code=429,
                )
        clients[client_id] = record
        _save_store(store)

    _dcr_hits.setdefault(ip, []).append(now)
    security.audit_log("oauth_client_registered", f"client_id={client_id} name={client_name!r} uris={clean_uris}")

    resp_payload: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": issued_at,
        "client_name": client_name,
        "redirect_uris": clean_uris,
        "grant_types": grant_types,
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "scope": scope,
    }
    if client_secret is not None:
        resp_payload["client_secret"] = client_secret
        resp_payload["client_secret_expires_at"] = 0
    return _no_store_json(resp_payload, status_code=201)


def _render_error_page(title: str, detail: str, *, status_code: int = 400) -> HTMLResponse:
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{margin:0;background:#0f1419;color:#e6edf3;font-family:system-ui,-apple-system,Segoe UI,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}}
.card{{max-width:460px;width:100%;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:24px;box-shadow:0 12px 32px rgba(0,0,0,.4)}}
h1{{margin:0 0 10px;font-size:1.2rem;color:#ff7b72}}
p{{margin:0;color:#9da7b3;line-height:1.5;font-size:.95rem}}
</style></head><body><div class="card"><h1>{html.escape(title)}</h1><p>{html.escape(detail)}</p></div></body></html>"""
    return HTMLResponse(
        body,
        status_code=status_code,
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        },
    )


def _render_consent_page(
    *,
    client_name: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    csrf_token: str,
    error_message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    node_name = cfg.get_node_name()
    access_scope = security.get_access_scope()
    projects = ", ".join(access_scope.get("allowed_projects") or []) or "(none configured)"
    redirect_host = urlsplit(redirect_uri).netloc
    cred_label = "OAuth Password" if has_custom_password() else "Admin Token (from admin-token.txt)"
    totp_req = _totp_is_active()
    err_html = (
        f'<div class="err">{html.escape(error_message)}</div>' if error_message else ""
    )
    totp_html = (
        """<label for="totp_code">Authenticator 6-Digit Code (TOTP 2FA)</label>
        <input id="totp_code" name="totp_code" type="text" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" autocomplete="one-time-code" required placeholder="123456">"""
        if totp_req
        else ""
    )
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize {html.escape(node_name)}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:#0d1117;color:#e6edf3;font-family:system-ui,-apple-system,Segoe UI,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}}
.card{{max-width:460px;width:100%;background:#161b22;border:1px solid #30363d;border-radius:14px;padding:26px;box-shadow:0 16px 40px rgba(0,0,0,.45)}}
.badge{{display:inline-block;padding:3px 10px;border-radius:999px;background:#1f6feb26;color:#79c0ff;font-size:.78rem;font-weight:600;margin-bottom:10px}}
h1{{margin:0 0 6px;font-size:1.3rem}}
.sub{{margin:0 0 18px;color:#8b949e;font-size:.9rem;line-height:1.45}}
.meta{{background:#0d1117;border:1px solid #21262d;border-radius:10px;padding:12px 14px;margin-bottom:18px;font-size:.85rem}}
.row{{display:flex;justify-content:space-between;gap:12px;padding:4px 0;border-bottom:1px solid #21262d}}
.row:last-child{{border-bottom:none}}
.k{{color:#8b949e}}.v{{color:#e6edf3;font-family:ui-monospace,Consolas,monospace;text-align:right;word-break:break-all}}
label{{display:block;font-size:.86rem;font-weight:600;margin:12px 0 6px;color:#c9d1d9}}
input[type=password],input[type=text]{{width:100%;padding:10px 12px;border-radius:8px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;font-size:.95rem}}
input:focus{{outline:2px solid #1f6feb;border-color:#1f6feb}}
.err{{background:#da363326;border:1px solid #f85149;color:#ffa198;border-radius:8px;padding:10px 12px;font-size:.88rem;margin-bottom:14px}}
.actions{{display:flex;gap:10px;margin-top:20px}}
button{{flex:1;padding:10px 14px;border-radius:8px;border:1px solid transparent;font-weight:600;font-size:.93rem;cursor:pointer}}
.approve{{background:#238636;color:#fff}}.approve:hover{{background:#2ea043}}
.deny{{background:#21262d;color:#c9d1d9;border-color:#30363d}}.deny:hover{{background:#30363d}}
</style></head><body>
<div class="card">
  <div class="badge">OAuth 2.1 + PKCE S256</div>
  <h1>Authorize {html.escape(node_name)}</h1>
  <p class="sub">Sign in to grant remote MCP access to this workstation.</p>
  {err_html}
  <div class="meta">
    <div class="row"><span class="k">Client</span><span class="v">{html.escape(client_name)}</span></div>
    <div class="row"><span class="k">Client ID</span><span class="v">{html.escape(client_id)}</span></div>
    <div class="row"><span class="k">Redirect Host</span><span class="v">{html.escape(redirect_host)}</span></div>
    <div class="row"><span class="k">Scope</span><span class="v">{html.escape(scope)}</span></div>
    <div class="row"><span class="k">Access Scope</span><span class="v">{html.escape(access_scope['mode'])}: {html.escape(projects)}</span></div>
  </div>
  <form method="post" action="/oauth/authorize">
    <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
    <label for="password">{html.escape(cred_label)}</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    {totp_html}
    <div class="actions">
      <button class="deny" type="submit" name="decision" value="deny" formnovalidate>Deny</button>
      <button class="approve" type="submit" name="decision" value="approve">Approve &amp; Connect</button>
    </div>
  </form>
</div>
</body></html>"""
    return HTMLResponse(
        body,
        status_code=status_code,
        headers={
            "X-Frame-Options": "DENY",
            # Omit form-action: Chromium enforces form-action across post-submit 302 redirect chains
            # (breaking OAuth redirects like oauth-redirect.googleusercontent.com -> gemini.google.com).
            # Zero-JS + base-uri 'none' + frame-ancestors 'none' protects the static consent form.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        },
    )


def _prune_ephemeral_locked() -> None:
    now = time.time()
    for k in [k for k, v in _login_nonces.items() if float(v.get("expires_at", 0)) <= now]:
        _login_nonces.pop(k, None)
    for k in [k for k, v in _auth_codes.items() if float(v.get("expires_at", 0)) <= now - 300]:
        _auth_codes.pop(k, None)
    for k in [k for k, v in _refresh_grace_cache.items() if float(v.get("expires_at", 0)) <= now]:
        _refresh_grace_cache.pop(k, None)


def _issue_login_nonce(ctx: dict[str, Any]) -> str:
    nonce = secrets.token_urlsafe(24)
    with _store_lock:
        _prune_ephemeral_locked()
        _login_nonces[nonce] = {
            **ctx,
            "expires_at": time.time() + LOGIN_NONCE_TTL_SECONDS,
        }
    return nonce


def _validate_authorize_params(request: Request) -> tuple[bool, dict[str, Any] | None, Response | None]:
    qp = request.query_params
    client_id = str(qp.get("client_id", "")).strip()
    redirect_uri = str(qp.get("redirect_uri", "")).strip()
    response_type = str(qp.get("response_type", "")).strip()
    code_challenge = str(qp.get("code_challenge", "")).strip()
    code_challenge_method = str(qp.get("code_challenge_method", "")).strip()
    state = str(qp.get("state", ""))
    scope = _normalize_scope(qp.get("scope"))
    resource = str(qp.get("resource", "")).strip()
    base = resolve_public_base_url(request)

    with _store_lock:
        store = _load_store(force=True)
        client = store.get("clients", {}).get(client_id)

    # Never redirect when client_id or redirect_uri cannot be verified
    if not client:
        return False, None, _render_error_page("Unknown OAuth Client", "The requested client_id is not registered.")
    if not redirect_uri or redirect_uri not in (client.get("redirect_uris") or []):
        return False, None, _render_error_page("Invalid Redirect URI", "redirect_uri does not match the registered client.")
    ok_uri, uri_reason = is_redirect_uri_allowed(redirect_uri)
    if not ok_uri:
        return False, None, _render_error_page("Blocked Redirect URI", uri_reason)

    # Safe to redirect OAuth errors to verified redirect_uri from here on
    def _err_redirect(err_code: str, desc: str) -> RedirectResponse:
        params = {"error": err_code, "error_description": desc, "iss": base}
        if state:
            params["state"] = state
        return RedirectResponse(_append_query_params(redirect_uri, params), status_code=302)

    if response_type != "code":
        return False, None, _err_redirect("unsupported_response_type", "Only response_type=code is supported.")
    if code_challenge_method != "S256" or not _CODE_CHALLENGE_RE.match(code_challenge):
        return False, None, _err_redirect("invalid_request", "PKCE S256 code_challenge is mandatory.")
    if resource and not _resource_matches(resource, base):
        return False, None, _err_redirect("invalid_target", "Requested resource does not match this MCP server.")

    return True, {
        "client_id": client_id,
        "client_name": str(client.get("client_name") or client_id),
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": scope,
        "resource": _canonical_resource(base),
        "issuer": base,
    }, None


async def oauth_authorize_get(request: Request) -> Response:
    ok, ctx, err_resp = _validate_authorize_params(request)
    if not ok or ctx is None:
        return err_resp or _render_error_page("Invalid Request", "Authorization request could not be validated.")

    nonce = _issue_login_nonce(ctx)
    resp = _render_consent_page(
        client_name=ctx["client_name"],
        client_id=ctx["client_id"],
        redirect_uri=ctx["redirect_uri"],
        scope=ctx["scope"],
        csrf_token=nonce,
    )
    resp.set_cookie(
        CSRF_COOKIE_NAME,
        nonce,
        httponly=True,
        samesite="lax",
        secure=ctx["issuer"].startswith("https://"),
        max_age=LOGIN_NONCE_TTL_SECONDS,
        path="/oauth/authorize",
    )
    return resp


async def oauth_authorize_post(request: Request) -> Response:
    form = await request.form()
    supplied_csrf = str(form.get("csrf_token", "")).strip()
    cookie_csrf = str(request.cookies.get(CSRF_COOKIE_NAME, "")).strip()
    decision = str(form.get("decision", "approve")).strip().lower()
    password = str(form.get("password", ""))
    totp_code = str(form.get("totp_code", "")).strip()

    if not supplied_csrf or not cookie_csrf or not hmac.compare_digest(supplied_csrf, cookie_csrf):
        return _render_error_page("Invalid Session", "CSRF token mismatch or expired consent page. Please restart login.", status_code=403)

    with _store_lock:
        _prune_ephemeral_locked()
        ctx = _login_nonces.pop(supplied_csrf, None)

    if not ctx:
        return _render_error_page("Expired Consent Session", "This authorization request expired. Please start again.", status_code=400)

    redirect_uri = ctx["redirect_uri"]
    state = ctx["state"]
    issuer = ctx["issuer"]

    if decision == "deny":
        params = {"error": "access_denied", "error_description": "User denied authorization.", "iss": issuer}
        if state:
            params["state"] = state
        resp = RedirectResponse(_append_query_params(redirect_uri, params), status_code=302)
        resp.delete_cookie(CSRF_COOKIE_NAME, path="/oauth/authorize")
        security.audit_log("oauth_authorize_denied", f"client_id={ctx['client_id']}")
        return resp

    ip = _client_ip(request)
    now = time.time()
    recent = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
    _login_fails[ip] = recent
    if len(recent) >= LOGIN_MAX_FAILS:
        security.audit_log("oauth_login_rate_limited", f"ip={ip} client_id={ctx['client_id']}")
        return _render_error_page("Too Many Failed Attempts", "Login is temporarily rate-limited. Wait 5 minutes and try again.", status_code=429)

    def _retry_page(msg: str) -> HTMLResponse:
        next_nonce = _issue_login_nonce(ctx)
        r = _render_consent_page(
            client_name=ctx["client_name"],
            client_id=ctx["client_id"],
            redirect_uri=redirect_uri,
            scope=ctx["scope"],
            csrf_token=next_nonce,
            error_message=msg,
            status_code=401,
        )
        r.set_cookie(
            CSRF_COOKIE_NAME,
            next_nonce,
            httponly=True,
            samesite="lax",
            secure=issuer.startswith("https://"),
            max_age=LOGIN_NONCE_TTL_SECONDS,
            path="/oauth/authorize",
        )
        return r

    if not _verify_login_credential(password):
        _login_fails.setdefault(ip, []).append(now)
        security.audit_log("oauth_login_failed", f"ip={ip} client_id={ctx['client_id']} reason=bad_credential")
        return _retry_page("Invalid password or admin token.")

    if _totp_is_active():
        if not security.totp_verify(security.load_totp_secret(), totp_code):
            _login_fails.setdefault(ip, []).append(now)
            security.audit_log("oauth_login_failed", f"ip={ip} client_id={ctx['client_id']} reason=bad_totp")
            return _retry_page("Invalid 6-digit TOTP authenticator code.")

    _login_fails.pop(ip, None)

    code = secrets.token_urlsafe(32)
    with _store_lock:
        _prune_ephemeral_locked()
        _auth_codes[code] = {
            "client_id": ctx["client_id"],
            "client_name": ctx["client_name"],
            "redirect_uri": redirect_uri,
            "code_challenge": ctx["code_challenge"],
            "scope": ctx["scope"],
            "resource": ctx["resource"],
            "expires_at": now + AUTH_CODE_TTL_SECONDS,
            "used": False,
            "grant_id": None,
        }

    security.audit_log("oauth_code_issued", f"client_id={ctx['client_id']} ip={ip}")
    params = {"code": code, "iss": issuer}
    if state:
        params["state"] = state
    resp = RedirectResponse(_append_query_params(redirect_uri, params), status_code=302)
    resp.delete_cookie(CSRF_COOKIE_NAME, path="/oauth/authorize")
    return resp


async def _parse_token_params(request: Request) -> dict[str, str]:
    ctype = request.headers.get("content-type", "").lower()
    if "application/json" in ctype:
        try:
            body = await request.json()
            if isinstance(body, dict):
                return {str(k): str(v) for k, v in body.items() if v is not None}
        except Exception:
            return {}
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw_body, keep_blank_values=True)
    return {k: vals[0] for k, vals in parsed.items() if vals}


def _extract_client_auth(request: Request, params: dict[str, str]) -> tuple[str, str | None, bool]:
    """Return (client_id, client_secret, used_basic_auth)."""
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
            cid, csec = decoded.split(":", 1)
            return unquote_plus(cid), unquote_plus(csec), True
        except Exception:
            return "", None, True
    return str(params.get("client_id", "")).strip(), params.get("client_secret"), False


def _authenticate_client(
    store: dict[str, Any],
    request: Request,
    params: dict[str, str],
) -> tuple[bool, dict[str, Any] | None, str]:
    client_id, client_secret, used_basic = _extract_client_auth(request, params)
    if not client_id:
        return False, None, "Missing client_id."
    client = store.get("clients", {}).get(client_id)
    if not client:
        return False, None, "Unknown client_id."
    method = str(client.get("token_endpoint_auth_method") or "none")
    expected_hash = str(client.get("client_secret_hash") or "")
    if method == "none":
        return True, client, ""
    if method == "client_secret_basic" and not used_basic:
        return False, None, "Client requires HTTP Basic authentication."
    if not client_secret or not expected_hash:
        return False, None, "Missing client_secret."
    if not hmac.compare_digest(_sha256_hex(client_secret), expected_hash):
        return False, None, "Invalid client_secret."
    return True, client, ""


def _issue_token_pair_locked(
    store: dict[str, Any],
    *,
    grant_id: str,
    client_id: str,
    scope: str,
    resource: str,
    reuse_refresh_token: str | None = None,
) -> dict[str, Any]:
    now = time.time()
    access_ttl = max(300, min(86400, int(cfg.get("auth.oauth_access_ttl_seconds", 3600) or 3600)))
    refresh_ttl = max(3600, min(365 * 86400, int(cfg.get("auth.oauth_refresh_ttl_seconds", 2592000) or 2592000)))

    access_token = f"gpa_at_{secrets.token_urlsafe(32)}"
    at_hash = _sha256_hex(access_token)

    store.setdefault("access_tokens", {})[at_hash] = {
        "grant_id": grant_id,
        "client_id": client_id,
        "scope": scope,
        "resource": resource,
        "issued_at": now,
        "expires_at": now + access_ttl,
        "revoked": False,
    }
    if reuse_refresh_token:
        refresh_token = reuse_refresh_token
        rt_hash = _sha256_hex(refresh_token)
    else:
        refresh_token = f"gpa_rt_{secrets.token_urlsafe(36)}"
        rt_hash = _sha256_hex(refresh_token)
        store.setdefault("refresh_tokens", {})[rt_hash] = {
            "grant_id": grant_id,
            "client_id": client_id,
            "scope": scope,
            "resource": resource,
            "issued_at": now,
            "expires_at": now + refresh_ttl,
            "used": False,
            "revoked": False,
        }
    grant = store["grants"][grant_id]
    grant["last_used_at"] = datetime.now().isoformat(timespec="seconds")
    grant["active_refresh_hash"] = rt_hash

    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": access_ttl,
        "refresh_token": refresh_token,
        "scope": scope,
    }


async def oauth_token(request: Request) -> JSONResponse:
    params = await _parse_token_params(request)
    grant_type = str(params.get("grant_type", "")).strip()
    base = resolve_public_base_url(request)

    with _store_lock:
        store = _load_store(force=True)
        ok_cli, client, cli_err = _authenticate_client(store, request, params)
        if not ok_cli or client is None:
            return _no_store_json({"error": "invalid_client", "error_description": cli_err}, status_code=401)
        client_id = client["client_id"]

        if grant_type == "authorization_code":
            code = str(params.get("code", "")).strip()
            redirect_uri = str(params.get("redirect_uri", "")).strip()
            code_verifier = str(params.get("code_verifier", "")).strip()
            resource = str(params.get("resource", "")).strip()

            if not code or not redirect_uri or not code_verifier:
                return _no_store_json(
                    {"error": "invalid_request", "error_description": "code, redirect_uri, and code_verifier are required."},
                    status_code=400,
                )

            rec = _auth_codes.get(code)
            if not rec:
                return _no_store_json({"error": "invalid_grant", "error_description": "Invalid or expired authorization code."}, status_code=400)

            # Single-use replay detection: revoke grant issued from replayed code
            if rec.get("used"):
                leaked_gid = rec.get("grant_id")
                if leaked_gid:
                    _revoke_grant_locked(store, leaked_gid, reason="auth_code_replay")
                    _save_store(store)
                security.audit_log("oauth_code_replay", f"client_id={client_id} grant_id={leaked_gid}")
                return _no_store_json({"error": "invalid_grant", "error_description": "Authorization code has already been used."}, status_code=400)

            if float(rec.get("expires_at", 0)) <= time.time():
                _auth_codes.pop(code, None)
                return _no_store_json({"error": "invalid_grant", "error_description": "Authorization code expired."}, status_code=400)

            if rec["client_id"] != client_id or rec["redirect_uri"] != redirect_uri:
                return _no_store_json({"error": "invalid_grant", "error_description": "Client or redirect_uri mismatch."}, status_code=400)

            if resource and not _resource_matches(resource, base):
                return _no_store_json({"error": "invalid_target", "error_description": "Resource indicator mismatch."}, status_code=400)

            if not _CODE_VERIFIER_RE.match(code_verifier) or not hmac.compare_digest(_pkce_s256(code_verifier), rec["code_challenge"]):
                security.audit_log("oauth_pkce_failed", f"client_id={client_id}")
                return _no_store_json({"error": "invalid_grant", "error_description": "PKCE S256 verification failed."}, status_code=400)

            grant_id = f"grant_{secrets.token_hex(8)}"
            now_iso = datetime.now().isoformat(timespec="seconds")
            store.setdefault("grants", {})[grant_id] = {
                "grant_id": grant_id,
                "client_id": client_id,
                "client_name": rec.get("client_name") or client.get("client_name", ""),
                "scope": rec["scope"],
                "resource": rec["resource"],
                "created_at": now_iso,
                "last_used_at": now_iso,
                "revoked": False,
            }
            rec["used"] = True
            rec["grant_id"] = grant_id
            payload = _issue_token_pair_locked(
                store,
                grant_id=grant_id,
                client_id=client_id,
                scope=rec["scope"],
                resource=rec["resource"],
            )
            _save_store(store)
            security.audit_log("oauth_token_issued", f"client_id={client_id} grant_id={grant_id}")
            return _no_store_json(payload, status_code=200)

        if grant_type == "refresh_token":
            refresh_token = str(params.get("refresh_token", "")).strip()
            if not refresh_token:
                return _no_store_json({"error": "invalid_request", "error_description": "refresh_token is required."}, status_code=400)

            rt_hash = _sha256_hex(refresh_token)
            rt_rec = store.get("refresh_tokens", {}).get(rt_hash)
            if not rt_rec:
                return _no_store_json({"error": "invalid_grant", "error_description": "Unknown refresh_token."}, status_code=400)

            grant_id = str(rt_rec.get("grant_id") or "")
            grant = store.get("grants", {}).get(grant_id)
            now = time.time()

            if rt_rec.get("client_id") != client_id:
                if rt_rec.get("used") and grant_id:
                    _revoke_grant_locked(store, grant_id, reason="refresh_token_replay")
                    _save_store(store)
                    security.audit_log("oauth_refresh_replay", f"client_id={client_id} grant_id={grant_id} reason=client_mismatch")
                return _no_store_json({"error": "invalid_grant", "error_description": "Client mismatch for refresh_token."}, status_code=400)

            if rt_rec.get("revoked") or not grant or grant.get("revoked"):
                if grant_id and grant and not grant.get("revoked"):
                    _revoke_grant_locked(store, grant_id, reason="refresh_token_replay")
                    _save_store(store)
                security.audit_log("oauth_refresh_replay", f"client_id={client_id} grant_id={grant_id}")
                return _no_store_json({"error": "invalid_grant", "error_description": "Refresh token revoked or already used."}, status_code=400)

            if float(rt_rec.get("expires_at", 0)) <= now:
                rt_rec["revoked"] = True
                _save_store(store)
                return _no_store_json({"error": "invalid_grant", "error_description": "Refresh token expired."}, status_code=400)

            # Idempotent rotation grace window: concurrent cloud workers (e.g., parallel MCP calls)
            # may present the previous refresh_token seconds after the first worker rotated it.
            if rt_rec.get("used"):
                _prune_ephemeral_locked()
                grace_entry = _refresh_grace_cache.get(rt_hash)
                if (
                    grace_entry
                    and float(grace_entry.get("expires_at", 0)) > now
                    and grace_entry.get("client_id") == client_id
                    and grace_entry.get("grant_id") == grant_id
                    and grant.get("active_refresh_hash") == grace_entry.get("next_refresh_hash")
                ):
                    cached_payload = dict(grace_entry["payload"])
                    at_exp = float(grace_entry.get("access_expires_at", 0))
                    if at_exp > now:
                        cached_payload["expires_in"] = max(1, int(at_exp - now))
                    security.audit_log("oauth_refresh_grace_hit", f"client_id={client_id} grant_id={grant_id}")
                    return _no_store_json(cached_payload, status_code=200)

                if grant_id:
                    _revoke_grant_locked(store, grant_id, reason="refresh_token_replay")
                    _save_store(store)
                security.audit_log("oauth_refresh_replay", f"client_id={client_id} grant_id={grant_id}")
                return _no_store_json({"error": "invalid_grant", "error_description": "Refresh token revoked or already used."}, status_code=400)

            rotate = bool(cfg.get("auth.oauth_rotate_refresh_tokens", True))
            if rotate:
                rt_rec["used"] = True
                rt_rec["used_at"] = now
                payload = _issue_token_pair_locked(
                    store,
                    grant_id=grant_id,
                    client_id=client_id,
                    scope=str(rt_rec.get("scope") or DEFAULT_SCOPE),
                    resource=str(rt_rec.get("resource") or _canonical_resource(base)),
                )
                raw_grace = cfg.get("auth.oauth_refresh_grace_seconds", 60)
                grace_s = max(0, min(300, 60 if raw_grace is None else int(raw_grace)))
                if grace_s > 0:
                    _prune_ephemeral_locked()
                    _refresh_grace_cache[rt_hash] = {
                        "grant_id": grant_id,
                        "client_id": client_id,
                        "next_refresh_hash": _sha256_hex(payload["refresh_token"]),
                        "access_expires_at": now + int(payload["expires_in"]),
                        "expires_at": now + grace_s,
                        "payload": dict(payload),
                    }
            else:
                payload = _issue_token_pair_locked(
                    store,
                    grant_id=grant_id,
                    client_id=client_id,
                    scope=str(rt_rec.get("scope") or DEFAULT_SCOPE),
                    resource=str(rt_rec.get("resource") or _canonical_resource(base)),
                    reuse_refresh_token=refresh_token,
                )
            _save_store(store)
            security.audit_log("oauth_token_refreshed", f"client_id={client_id} grant_id={grant_id}")
            return _no_store_json(payload, status_code=200)

        return _no_store_json({"error": "unsupported_grant_type", "error_description": f"Unsupported grant_type: {grant_type}"}, status_code=400)


async def oauth_revoke(request: Request) -> JSONResponse:
    """RFC 7009 Token Revocation."""
    params = await _parse_token_params(request)
    token = str(params.get("token", "")).strip()
    if not token:
        return _no_store_json({"ok": True}, status_code=200)

    tok_hash = _sha256_hex(token)
    caller_cid, _, _ = _extract_client_auth(request, params)

    with _store_lock:
        store = _load_store(force=True)
        rec = store.get("access_tokens", {}).get(tok_hash) or store.get("refresh_tokens", {}).get(tok_hash)
        if rec:
            if not caller_cid or rec.get("client_id") == caller_cid:
                grant_id = str(rec.get("grant_id") or "")
                if grant_id:
                    _revoke_grant_locked(store, grant_id, reason="client_revoked")
                    _save_store(store)
                    security.audit_log("oauth_token_revoked", f"grant_id={grant_id} client_id={rec.get('client_id')}")

    return _no_store_json({"ok": True}, status_code=200)


def get_oauth_routes() -> list[Route]:
    return [
        Route("/.well-known/oauth-protected-resource", well_known_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", well_known_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", well_known_authorization_server, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server/mcp", well_known_authorization_server, methods=["GET"]),
        Route("/.well-known/openid-configuration", well_known_authorization_server, methods=["GET"]),
        Route("/oauth/register", oauth_register, methods=["POST"]),
        Route("/oauth/authorize", oauth_authorize_get, methods=["GET"]),
        Route("/oauth/authorize", oauth_authorize_post, methods=["POST"]),
        Route("/oauth/token", oauth_token, methods=["POST"]),
        Route("/oauth/revoke", oauth_revoke, methods=["POST"]),
    ]


# ---------------------------------------------------------------------------
# ASGI Bearer Middleware for OAuth 2.1 Mode
# ---------------------------------------------------------------------------

OAUTH_PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-authorization-server/mcp",
        "/.well-known/openid-configuration",
        "/oauth/register",
        "/oauth/authorize",
        "/oauth/token",
        "/oauth/revoke",
    }
)


class OAuthBearerMiddleware:
    """Strict OAuth 2.1 Bearer gate for MCP endpoints.

    When active (`auth.mode == "oauth"`):
      - Static URL-path tokens (`/<token>/mcp`), `?token=`, `?access_token=`,
        `X-API-Key`, and `secret-token.txt` are REJECTED.
      - Only valid, non-revoked, non-expired OAuth `Authorization: Bearer` tokens
        bound to this server's `/mcp` resource are accepted.
      - Unauthenticated requests receive 401 with RFC 9728 `WWW-Authenticate`
        pointing to `/.well-known/oauth-protected-resource/mcp`.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", "")).rstrip("/") or "/"
        if path in OAUTH_PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        base = resolve_public_base_url(headers=headers)
        meta_url = f"{base}/.well-known/oauth-protected-resource/mcp"

        auth = headers.get("authorization", "").strip()
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()

        if token:
            ok, claims, _err = verify_access_token(token, expected_base_url=base)
            if ok and claims is not None:
                scope["oauth_claims"] = claims
                await self.app(scope, receive, send)
                return

        www_auth = f'Bearer realm="GeminiPCAgent", resource_metadata="{meta_url}", scope="{DEFAULT_SCOPE}"'
        if token:
            www_auth += ', error="invalid_token"'
        response = JSONResponse(
            {
                "error": "unauthorized",
                "error_description": "OAuth 2.1 Bearer access token required.",
                "resource_metadata": meta_url,
            },
            status_code=401,
            headers={
                "WWW-Authenticate": www_auth,
                "Cache-Control": "no-store",
            },
        )
        await response(scope, receive, send)


# ---------------------------------------------------------------------------
# Local CLI for managing dedicated OAuth password
# ---------------------------------------------------------------------------


def _cli(argv: list[str]) -> int:
    if "--set-password" in argv:
        pw1 = getpass.getpass("New OAuth login password (min 8 chars): ")
        pw2 = getpass.getpass("Confirm OAuth login password: ")
        if pw1 != pw2:
            print("ERROR: Passwords do not match.", file=sys.stderr)
            return 1
        try:
            set_oauth_password(pw1)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Saved PBKDF2-SHA256 OAuth password hash to {OAUTH_PASSWORD_FILE} (user-only ACL).")
        return 0
    if "--clear-password" in argv:
        removed = clear_oauth_password()
        print("Cleared oauth-password.txt (login now uses admin-token.txt)." if removed else "No custom oauth-password.txt found.")
        return 0
    if "--status" in argv:
        print(json.dumps(list_grants_summary(), indent=2))
        return 0
    print("Usage: python oauth_server.py [--set-password | --clear-password | --status]")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
