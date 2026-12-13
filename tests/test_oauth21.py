r"""Isolated OAuth 2.1 + PKCE S256 + Password/TOTP test suite (zero live server calls).

Run:
    .\.venv\Scripts\python.exe -u tests/test_oauth21.py
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import admin
import config as cfg
import oauth_server
import security
import server as mcp_server
from tests._isolated_harness import (
    ROOT as HARNESS_ROOT,
    isolated_agent_sandbox,
    snapshot_production_state,
    verify_zero_production_delta,
)

GEMINI_REDIRECT_HOST = "oauth-redirect.googleusercontent.com"
GEMINI_REDIRECT_URI = f"https://{GEMINI_REDIRECT_HOST}/r/gemini-custom-app-01"
PUBLIC_HOST = "my-pc.example-tailnet.ts.net"
PUBLIC_BASE = f"https://{PUBLIC_HOST}"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _extract_csrf(html_body: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_body)
    return m.group(1) if m else ""


def _mcp_init_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "oauth21-test", "version": "1.0.0"},
        },
    }


def _complete_auth_code_flow(
    client: TestClient,
    *,
    client_id: str,
    redirect_uri: str,
    password: str,
    totp_code: str = "",
    state: str = "st_xyz_123",
    resource: str = f"{PUBLIC_BASE}/mcp",
) -> tuple[str, str, str]:
    verifier, challenge = _pkce_pair()
    r_get = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": "mcp:tools",
            "resource": resource,
        },
        follow_redirects=False,
    )
    assert r_get.status_code == 200, f"expected 200 consent page, got {r_get.status_code}"
    csrf = _extract_csrf(r_get.text)
    assert csrf, "missing CSRF token in consent HTML"

    form = {"csrf_token": csrf, "password": password, "decision": "approve"}
    if totp_code:
        form["totp_code"] = totp_code
    r_post = client.post("/oauth/authorize", data=form, follow_redirects=False)
    assert r_post.status_code == 302, f"expected 302 redirect, got {r_post.status_code}: {r_post.text[:200]}"
    loc = r_post.headers.get("location", "")
    parsed = urlsplit(loc)
    qs = parse_qs(parsed.query)
    code = (qs.get("code") or [""])[0]
    iss = (qs.get("iss") or [""])[0]
    assert code, f"missing auth code in redirect: {loc}"
    assert (qs.get("state") or [""])[0] == state, f"state mismatch in redirect: {loc}"
    assert iss == PUBLIC_BASE, f"RFC 9207 iss mismatch: {iss!r} != {PUBLIC_BASE!r}"
    return code, verifier, iss


def run_tests() -> int:
    prod_before = snapshot_production_state(HARNESS_ROOT)
    failures = 0
    checks = 0

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal failures, checks
        checks += 1
        if not cond:
            failures += 1
        print(f"  {'PASS' if cond else 'FAIL'}  {label:46s} {detail}")

    print("=== OAUTH 2.1 ISOLATED SUMMARY ===")

    with isolated_agent_sandbox(prefix=".gpa_oauth21_iso_") as env:
        # 0. OAuth 2.1 is the default mode; static token is the secondary fallback
        check(
            "default auth.mode is oauth",
            cfg.DEFAULT_CONFIG["auth"]["mode"] == "oauth" and cfg.get("auth.mode") == "oauth",
            f"default={cfg.DEFAULT_CONFIG['auth']['mode']} loaded={cfg.get('auth.mode')}",
        )
        cfg.set_value("auth.mode", "token")
        check("secondary auth.mode=token accepted", cfg.get("auth.mode") == "token", str(cfg.get("auth.mode")))
        cfg.set_value("auth.mode", "invalid_mode")
        check("invalid auth.mode falls back to oauth", cfg.get("auth.mode") == "oauth", str(cfg.get("auth.mode")))

        cfg.set_value("auth.public_base_url", PUBLIC_BASE)

        app = mcp_server.build_app()
        adm_app = admin.build_app()
        adm_hdr = {"Authorization": f"Bearer {env['fake_admin_token']}"}
        static_tok = env["fake_mcp_token"]

        with TestClient(app, base_url=PUBLIC_BASE) as client, TestClient(adm_app) as adm_client:
            # 1. Health & Discovery Metadata (RFC 9728 + RFC 8414)
            r_health = client.get("/health")
            check("health reports oauth2.1", r_health.status_code == 200 and r_health.json().get("auth") == "oauth2.1", str(r_health.json().get("auth")))

            r_prm = client.get("/.well-known/oauth-protected-resource/mcp")
            prm = r_prm.json()
            check(
                "RFC 9728 protected resource metadata",
                r_prm.status_code == 200
                and prm.get("resource") == f"{PUBLIC_BASE}/mcp"
                and prm.get("authorization_servers") == [PUBLIC_BASE]
                and prm.get("bearer_methods_supported") == ["header"],
                f"resource={prm.get('resource')}",
            )

            r_asm = client.get("/.well-known/oauth-authorization-server")
            asm = r_asm.json()
            check(
                "RFC 8414 authorization server metadata",
                r_asm.status_code == 200
                and asm.get("issuer") == PUBLIC_BASE
                and asm.get("code_challenge_methods_supported") == ["S256"]
                and asm.get("authorization_response_iss_parameter_supported") is True
                and asm.get("registration_endpoint") == f"{PUBLIC_BASE}/oauth/register",
                f"issuer={asm.get('issuer')}",
            )

            # 2. Unauthenticated /mcp returns 401 with RFC 9728 WWW-Authenticate
            r_unauth = client.post("/mcp", json=_mcp_init_payload())
            www_auth = r_unauth.headers.get("www-authenticate", "")
            check(
                "unauth /mcp returns 401 + resource_metadata",
                r_unauth.status_code == 401
                and f'resource_metadata="{PUBLIC_BASE}/.well-known/oauth-protected-resource/mcp"' in www_auth,
                f"status={r_unauth.status_code}",
            )

            # 3. Static tokens are strictly rejected in OAuth mode
            r_path_tok = client.post(f"/{static_tok}/mcp", json=_mcp_init_payload())
            r_qs_tok = client.post(f"/mcp?token={static_tok}", json=_mcp_init_payload())
            r_xapi_tok = client.post("/mcp", headers={"X-API-Key": static_tok}, json=_mcp_init_payload())
            r_bearer_static = client.post("/mcp", headers={"Authorization": f"Bearer {static_tok}"}, json=_mcp_init_payload())
            check(
                "rejects static path/query/X-API-Key/bearer",
                all(r.status_code == 401 for r in (r_path_tok, r_qs_tok, r_xapi_tok, r_bearer_static)),
                f"statuses={[r.status_code for r in (r_path_tok, r_qs_tok, r_xapi_tok, r_bearer_static)]}",
            )

            # 4. RFC 7591 Dynamic Client Registration allowlist (fail-closed)
            bad_uris = [
                "https://evil.example.com/callback",
                f"http://{GEMINI_REDIRECT_HOST}/r/insecure",
                f"https://{GEMINI_REDIRECT_HOST}/not-allowed-path",
                f"https://{GEMINI_REDIRECT_HOST}/r/frag#boom",
            ]
            bad_dcr_statuses = [
                client.post("/oauth/register", json={"client_name": "Evil", "redirect_uris": [u]}).status_code
                for u in bad_uris
            ]
            check("DCR rejects disallowed redirect URIs", all(s == 400 for s in bad_dcr_statuses), str(bad_dcr_statuses))

            r_dcr = client.post(
                "/oauth/register",
                json={
                    "client_name": "Gemini Web",
                    "redirect_uris": [GEMINI_REDIRECT_URI],
                    "token_endpoint_auth_method": "none",
                },
            )
            dcr_data = r_dcr.json()
            client_id = str(dcr_data.get("client_id") or "")
            check(
                "DCR accepts official Gemini redirect URI",
                r_dcr.status_code == 201 and client_id.startswith("gpa_cli_"),
                f"client_id={client_id[:16]}...",
            )

            # Custom allowlisted HTTPS redirect host via config
            custom_host = "auth.custom-client.example"
            cfg.set_value("auth.oauth_allowed_redirect_hosts", [custom_host])
            r_dcr_custom = client.post(
                "/oauth/register",
                json={
                    "client_name": "Custom Client",
                    "redirect_uris": [f"https://{custom_host}/cb"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            check("DCR honors auth.oauth_allowed_redirect_hosts", r_dcr_custom.status_code == 201 and bool(r_dcr_custom.json().get("client_secret")))

            # 5. Authorize endpoint protections
            r_unk = client.get(
                "/oauth/authorize",
                params={"response_type": "code", "client_id": "unknown", "redirect_uri": GEMINI_REDIRECT_URI},
                follow_redirects=False,
            )
            check("authorize blocks unknown client_id (no redirect)", r_unk.status_code == 400)

            r_no_pkce = client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_challenge": "plain-not-allowed",
                    "code_challenge_method": "plain",
                    "state": "st_nopkce",
                },
                follow_redirects=False,
            )
            check(
                "authorize enforces PKCE S256 (rejects plain)",
                r_no_pkce.status_code == 302 and "error=invalid_request" in r_no_pkce.headers.get("location", ""),
            )

            _, c_tmp = _pkce_pair()
            r_page = client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_challenge": c_tmp,
                    "code_challenge_method": "S256",
                    "state": "st_hdr",
                },
                follow_redirects=False,
            )
            check(
                "consent page sets DENY/CSP/no-store headers",
                r_page.status_code == 200
                and r_page.headers.get("x-frame-options") == "DENY"
                and "default-src 'none'" in r_page.headers.get("content-security-policy", "")
                and "no-store" in r_page.headers.get("cache-control", ""),
            )

            r_bad_csrf = client.post(
                "/oauth/authorize",
                data={"csrf_token": "wrong-csrf", "password": env["fake_admin_token"], "decision": "approve"},
                follow_redirects=False,
            )
            check("authorize rejects CSRF mismatch (403)", r_bad_csrf.status_code == 403)

            csrf_1 = _extract_csrf(r_page.text)
            r_bad_pw = client.post(
                "/oauth/authorize",
                data={"csrf_token": csrf_1, "password": "wrong-password-123", "decision": "approve"},
                follow_redirects=False,
            )
            check("authorize rejects wrong admin token (401)", r_bad_pw.status_code == 401)

            csrf_2 = _extract_csrf(r_bad_pw.text)
            r_deny = client.post(
                "/oauth/authorize",
                data={"csrf_token": csrf_2, "password": "", "decision": "deny"},
                follow_redirects=False,
            )
            check(
                "authorize deny redirects with access_denied",
                r_deny.status_code == 302
                and "error=access_denied" in r_deny.headers.get("location", "")
                and "state=st_hdr" in r_deny.headers.get("location", ""),
            )

            # 6. Dedicated PBKDF2 OAuth password + TOTP 2FA enforcement
            r_set_pw = adm_client.post(
                "/api/oauth/password",
                headers=adm_hdr,
                json={"action": "set", "password": "MyUltraSecretOAuthPass!2026"},
            )
            check("admin API sets PBKDF2 OAuth password", r_set_pw.status_code == 200 and oauth_server.has_custom_password())

            totp_secret = security.totp_generate_secret()
            security.save_totp_secret(totp_secret)
            cfg.set_value("admin.totp", True)

            _, c_totp = _pkce_pair()
            r_p1 = client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_challenge": c_totp,
                    "code_challenge_method": "S256",
                    "state": "st_totp",
                },
                follow_redirects=False,
            )
            r_old_adm = client.post(
                "/oauth/authorize",
                data={
                    "csrf_token": _extract_csrf(r_p1.text),
                    "password": env["fake_admin_token"],
                    "totp_code": security.totp_code(totp_secret),
                    "decision": "approve",
                },
                follow_redirects=False,
            )
            check("custom password disables admin-token fallback", r_old_adm.status_code == 401)

            live_totp = security.totp_code(totp_secret)
            wrong_totp = "000000" if live_totp != "000000" else "999999"
            r_bad_totp = client.post(
                "/oauth/authorize",
                data={
                    "csrf_token": _extract_csrf(r_old_adm.text),
                    "password": "MyUltraSecretOAuthPass!2026",
                    "totp_code": wrong_totp,
                    "decision": "approve",
                },
                follow_redirects=False,
            )
            check("authorize enforces TOTP 2FA (rejects bad code)", r_bad_totp.status_code == 401)

            code_1, verifier_1, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_1",
            )

            # 7. Token exchange: wrong PKCE verifier & wrong resource fail
            r_bad_pkce = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_1,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": "x" * 50,
                },
            )
            check("token rejects wrong PKCE verifier", r_bad_pkce.status_code == 400 and r_bad_pkce.json().get("error") == "invalid_grant")

            r_bad_res = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_1,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_1,
                    "resource": "https://other-host.example/mcp",
                },
            )
            check("token rejects mismatched RFC 8707 resource", r_bad_res.status_code == 400 and r_bad_res.json().get("error") == "invalid_target")

            r_tok1 = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_1,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_1,
                    "resource": f"{PUBLIC_BASE}/mcp",
                },
            )
            tok1 = r_tok1.json()
            at1 = str(tok1.get("access_token") or "")
            rt1 = str(tok1.get("refresh_token") or "")
            check(
                "token exchange issues Bearer access + refresh",
                r_tok1.status_code == 200
                and at1.startswith("gpa_at_")
                and rt1.startswith("gpa_rt_")
                and "no-store" in r_tok1.headers.get("cache-control", ""),
            )

            r_mcp_ok = client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {at1}",
                    "Accept": "application/json, text/event-stream",
                },
                json=_mcp_init_payload(),
            )
            check(
                "OAuth Bearer token unlocks /mcp initialize",
                r_mcp_ok.status_code == 200 and "protocolVersion" in r_mcp_ok.text,
                f"status={r_mcp_ok.status_code}",
            )

            # 8. Auth code replay detection revokes the previously issued grant
            r_replay_code = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_1,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_1,
                },
            )
            r_after_code_replay = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at1}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check(
                "auth code replay revokes issued grant",
                r_replay_code.status_code == 400 and r_after_code_replay.status_code == 401,
            )

            # 9. Refresh token rotation, concurrent grace window & post-grace replay revocation
            code_2, verifier_2, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_2",
            )
            r_tok2 = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_2,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_2,
                },
            )
            rt2 = r_tok2.json()["refresh_token"]

            r_ref = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2},
            )
            at2_new = r_ref.json().get("access_token", "")
            rt2_new = r_ref.json().get("refresh_token", "")
            r_mcp_ref = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at2_new}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check(
                "refresh rotation issues working new tokens",
                r_ref.status_code == 200 and rt2_new != rt2 and r_mcp_ref.status_code == 200,
            )

            # 9a. Concurrent duplicate refresh by same client within grace window is idempotent
            r_rt_grace = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2},
            )
            r_mcp_after_grace = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at2_new}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check(
                "concurrent refresh within grace returns same tokens",
                r_rt_grace.status_code == 200
                and r_rt_grace.json().get("access_token") == at2_new
                and r_rt_grace.json().get("refresh_token") == rt2_new
                and r_mcp_after_grace.status_code == 200,
            )

            # 9b. Replay AFTER grace window expires revokes entire grant family
            rt2_hash = oauth_server._sha256_hex(rt2)
            if rt2_hash in oauth_server._refresh_grace_cache:
                oauth_server._refresh_grace_cache[rt2_hash]["expires_at"] = 0.0
            r_rt_replay = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2},
            )
            r_at2_dead = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at2_new}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            r_rt2_new_dead = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2_new},
            )
            check(
                "post-grace refresh replay revokes grant family",
                r_rt_replay.status_code == 400 and r_at2_dead.status_code == 401 and r_rt2_new_dead.status_code == 400,
            )

            # 9c. Different client_id presenting used refresh token during grace still revokes
            r_dcr_other = client.post(
                "/oauth/register",
                json={
                    "client_name": "Other Client",
                    "redirect_uris": [GEMINI_REDIRECT_URI],
                    "token_endpoint_auth_method": "none",
                },
            )
            other_cid = str(r_dcr_other.json().get("client_id") or "")
            code_2b, verifier_2b, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_2b",
            )
            rt2b = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_2b,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_2b,
                },
            ).json()["refresh_token"]
            r_ref2b = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2b},
            )
            at2b_new = r_ref2b.json()["access_token"]
            r_cross_cli = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": other_cid, "refresh_token": rt2b},
            )
            r_at2b_dead = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at2b_new}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check(
                "cross-client replay during grace revokes grant",
                r_cross_cli.status_code == 400 and r_at2b_dead.status_code == 401,
            )

            # 9d. Non-rotating mode (auth.oauth_rotate_refresh_tokens=False) reuses refresh token
            cfg.set_value("auth.oauth_rotate_refresh_tokens", False)
            code_2c, verifier_2c, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_2c",
            )
            rt2c = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_2c,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_2c,
                },
            ).json()["refresh_token"]
            r_ref2c_1 = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2c},
            )
            r_ref2c_2 = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt2c},
            )
            check(
                "non-rotating refresh mode keeps refresh token",
                r_ref2c_1.status_code == 200
                and r_ref2c_2.status_code == 200
                and r_ref2c_1.json().get("refresh_token") == rt2c
                and r_ref2c_2.json().get("refresh_token") == rt2c
                and r_ref2c_1.json().get("access_token") != r_ref2c_2.json().get("access_token"),
            )
            client.post("/oauth/revoke", data={"token": rt2c, "client_id": client_id})
            cfg.set_value("auth.oauth_rotate_refresh_tokens", True)

            # 10. RFC 7009 revocation & Admin Dashboard OAuth API
            code_3, verifier_3, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_3",
            )
            at3 = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_3,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_3,
                },
            ).json()["access_token"]

            r_rev = client.post("/oauth/revoke", data={"token": at3, "client_id": client_id})
            r_at3_dead = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at3}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check("RFC 7009 /oauth/revoke invalidates token", r_rev.status_code == 200 and r_at3_dead.status_code == 401)

            code_4, verifier_4, _ = _complete_auth_code_flow(
                client,
                client_id=client_id,
                redirect_uri=GEMINI_REDIRECT_URI,
                password="MyUltraSecretOAuthPass!2026",
                totp_code=security.totp_code(totp_secret),
                state="st_full_4",
            )
            at4 = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code_4,
                    "redirect_uri": GEMINI_REDIRECT_URI,
                    "code_verifier": verifier_4,
                },
            ).json()["access_token"]

            r_grants = adm_client.get("/api/oauth/grants", headers=adm_hdr)
            grants_list = r_grants.json().get("grants", [])
            active_grants = [g for g in grants_list if not g.get("revoked")]
            check(
                "admin GET /api/oauth/grants lists active grant",
                r_grants.status_code == 200 and len(active_grants) == 1,
                f"total={len(grants_list)} active={len(active_grants)}",
            )

            gid = active_grants[0]["grant_id"]
            r_del = adm_client.delete(f"/api/oauth/grants/{gid}", headers=adm_hdr)
            r_at4_dead = client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {at4}", "Accept": "application/json, text/event-stream"},
                json=_mcp_init_payload(),
            )
            check("admin DELETE /api/oauth/grants/{id} revokes", r_del.status_code == 200 and r_at4_dead.status_code == 401)

            r_rev_all = adm_client.post("/api/oauth/revoke-all", headers=adm_hdr, json={"clear_clients": True})
            r_clr_pw = adm_client.post("/api/oauth/password", headers=adm_hdr, json={"action": "clear"})
            check(
                "admin revoke-all & password clear succeed",
                r_rev_all.status_code == 200 and r_clr_pw.status_code == 200 and not oauth_server.has_custom_password(),
            )

            # 11. Hard-protected OAuth files blocked from MCP file tools
            ok_store, _ = security.check_path_access(str(env["runtime"] / "oauth_store.json"), tool_name="read_file")
            ok_pw, _ = security.check_path_access(str(env["runtime"] / "oauth-password.txt"), tool_name="read_file")
            check("oauth_store.json & oauth-password.txt blocked", (not ok_store) and (not ok_pw))

            # 12. Consent page CSP must not block cross-origin OAuth 302 redirect chains in Chromium
            sample_page = oauth_server._render_consent_page(
                client_name="Google",
                client_id="gpa_cli_test",
                redirect_uri=GEMINI_REDIRECT_URI,
                scope="mcp:tools",
                csrf_token="csrf_test",
            )
            csp = sample_page.headers.get("content-security-policy", "")
            check(
                "consent CSP allows OAuth redirect chain (no form-action)",
                ("form-action" not in csp) and ("frame-ancestors 'none'" in csp) and ("base-uri 'none'" in csp),
                csp,
            )

    ok_delta, diffs = verify_zero_production_delta(HARNESS_ROOT, prod_before)
    check("zero production delta", ok_delta, f"diffs={diffs}")
    print(f"Checks: {checks}  Failures: {failures}")
    print("=============")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(run_tests())
