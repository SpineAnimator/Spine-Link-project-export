#!/usr/bin/env python3
"""Secret-free live checks for Cloudflare protected-resource metadata and MCP CORS."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

BASE = "https://symbiotyc-remoteview-oauth-staging.vladyslavchaplygin.workers.dev"
EXPECTED_RESOURCE_HOST = urlsplit(BASE).hostname
EXPECTED_ACCESS_ISSUER_HOST = "falling-mountain-3235.cloudflareaccess.com"


def extract_resource_metadata_url(headers: str) -> str:
    match = re.search(r'resource_metadata="([^"]+)"', headers, flags=re.IGNORECASE)
    if not match:
        raise ValueError("WWW-Authenticate does not advertise resource_metadata")
    value = match.group(1)
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.hostname != EXPECTED_RESOURCE_HOST:
        raise ValueError("resource_metadata URL is not HTTPS on the staging host")
    if parsed.username or parsed.password or parsed.port or parsed.query or parsed.fragment:
        raise ValueError("resource_metadata URL contains an unexpected URL component")
    if parsed.path != "/.well-known/cloudflare-access-protected-resource/mcp":
        raise ValueError("resource_metadata URL has an unexpected path")
    return value


def validate_protected_resource_metadata(metadata: object) -> tuple[str, list[str]]:
    if not isinstance(metadata, dict):
        raise ValueError("protected-resource metadata must be a JSON object")
    resource = metadata.get("resource")
    if not isinstance(resource, str):
        raise ValueError("protected-resource metadata is missing the resource URI")
    parsed_resource = urlsplit(resource)
    if parsed_resource.scheme != "https" or parsed_resource.hostname != EXPECTED_RESOURCE_HOST:
        raise ValueError("resource URI does not identify the HTTPS staging host")
    if parsed_resource.path.rstrip("/") != "/mcp" or parsed_resource.query or parsed_resource.fragment:
        raise ValueError("resource URI does not identify the staging MCP endpoint")
    servers = metadata.get("authorization_servers")
    if not isinstance(servers, list) or not servers:
        raise ValueError("authorization_servers must be a non-empty array")
    hosts = []
    for server in servers:
        if not isinstance(server, str):
            raise ValueError("authorization server URI must be a string")
        parsed_server = urlsplit(server)
        if parsed_server.scheme != "https" or parsed_server.hostname != EXPECTED_ACCESS_ISSUER_HOST:
            raise ValueError("authorization server is not the configured Cloudflare Access issuer")
        if parsed_server.username or parsed_server.password or parsed_server.query or parsed_server.fragment:
            raise ValueError("authorization server URI contains an unexpected URL component")
        hosts.append(parsed_server.hostname)
    return resource, hosts


def validate_authorization_server_metadata(metadata: object) -> tuple[str, list[str], list[str]]:
    if not isinstance(metadata, dict):
        raise ValueError("authorization-server metadata must be a JSON object")
    for field in ("issuer", "authorization_endpoint", "token_endpoint", "registration_endpoint"):
        value = metadata.get(field)
        if not isinstance(value, str) or urlsplit(value).scheme != "https":
            raise ValueError(field + " must be an HTTPS URL")
        if urlsplit(value).hostname != EXPECTED_ACCESS_ISSUER_HOST:
            raise ValueError(field + " is not on the configured Cloudflare Access issuer host")
    methods = metadata.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise ValueError("OAuth discovery must advertise PKCE S256")
    grants = metadata.get("grant_types_supported")
    if not isinstance(grants, list) or not {"authorization_code", "refresh_token"}.issubset(set(grants)):
        raise ValueError("OAuth discovery must advertise authorization_code and refresh_token grants")
    responses = metadata.get("response_types_supported")
    if not isinstance(responses, list) or "code" not in responses:
        raise ValueError("OAuth discovery must advertise the code response type")
    scopes = metadata.get("scopes_supported", [])
    if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes):
        raise ValueError("scopes_supported must be an array of strings when present")
    return metadata["issuer"], grants, scopes


class ProtectedResourceMetadataUnitTests(unittest.TestCase):
    def test_extracts_expected_metadata_url_from_oauth_challenge(self):
        headers = (
            'HTTP/2 401\r\n'
            'WWW-Authenticate: Bearer error="invalid_token", '
            'resource_metadata="https://symbiotyc-remoteview-oauth-staging.vladyslavchaplygin.workers.dev/'
            '.well-known/cloudflare-access-protected-resource/mcp"\r\n'
        )
        self.assertEqual(
            extract_resource_metadata_url(headers),
            BASE + "/.well-known/cloudflare-access-protected-resource/mcp",
        )

    def test_rejects_missing_resource_metadata_parameter(self):
        with self.assertRaisesRegex(ValueError, "does not advertise"):
            extract_resource_metadata_url("HTTP/2 401\r\nWWW-Authenticate: Bearer\r\n")

    def test_rejects_untrusted_or_non_https_metadata_url(self):
        headers = 'WWW-Authenticate: Bearer resource_metadata="http://attacker.invalid/metadata"\r\n'
        with self.assertRaisesRegex(ValueError, "not HTTPS"):
            extract_resource_metadata_url(headers)

    def test_accepts_authorization_code_refresh_token_and_pkce_metadata(self):
        metadata = {
            "issuer": "https://" + EXPECTED_ACCESS_ISSUER_HOST,
            "authorization_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/authorize",
            "token_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/token",
            "registration_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/register",
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"],
            "scopes_supported": ["openid", "email"],
        }
        issuer, grants, scopes = validate_authorization_server_metadata(metadata)
        self.assertEqual(urlsplit(issuer).hostname, EXPECTED_ACCESS_ISSUER_HOST)
        self.assertIn("refresh_token", grants)
        self.assertEqual(scopes, ["openid", "email"])

    def test_rejects_authorization_metadata_without_refresh_token_grant(self):
        metadata = {
            "issuer": "https://" + EXPECTED_ACCESS_ISSUER_HOST,
            "authorization_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/authorize",
            "token_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/token",
            "registration_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/register",
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code"],
            "response_types_supported": ["code"],
        }
        with self.assertRaisesRegex(ValueError, "refresh_token"):
            validate_authorization_server_metadata(metadata)

    def test_rejects_authorization_metadata_on_wrong_issuer_host(self):
        metadata = {
            "issuer": "https://attacker.invalid",
            "authorization_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/authorize",
            "token_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/token",
            "registration_endpoint": "https://" + EXPECTED_ACCESS_ISSUER_HOST + "/register",
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"],
        }
        with self.assertRaisesRegex(ValueError, "issuer is not on"):
            validate_authorization_server_metadata(metadata)
    def test_accepts_expected_resource_and_cloudflare_authorization_server(self):
        resource, hosts = validate_protected_resource_metadata({
            "resource": BASE + "/mcp",
            "authorization_servers": ["https://" + EXPECTED_ACCESS_ISSUER_HOST],
        })
        self.assertEqual(resource, BASE + "/mcp")
        self.assertEqual(hosts, [EXPECTED_ACCESS_ISSUER_HOST])

    def test_rejects_wrong_authorization_server(self):
        with self.assertRaisesRegex(ValueError, "not the configured"):
            validate_protected_resource_metadata({
                "resource": BASE + "/mcp",
                "authorization_servers": ["https://attacker.invalid"],
            })


def run_curl(args: list[str]) -> tuple[int, str, str]:
    result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=25)
    return result.returncode, result.stdout, result.stderr


def header_value(headers: str, name: str) -> str | None:
    match = re.search(r"^" + re.escape(name) + r":\s*(.*?)\s*$", headers, flags=re.IGNORECASE | re.MULTILINE)
    return match.group(1) if match else None


def live_smoke() -> None:
    with tempfile.TemporaryDirectory(prefix="remoteview-smoke-") as temp:
        work = Path(temp)
        discovery_headers = work / "oauth.headers"
        discovery_body = work / "oauth.json"
        code, stdout, stderr = run_curl([
            "curl", "--silent", "--show-error", "--max-time", "20",
            "--dump-header", str(discovery_headers),
            "--output", str(discovery_body),
            "--write-out", "%{http_code}",
            BASE + "/.well-known/oauth-authorization-server",
        ])
        if code != 0:
            raise RuntimeError("OAuth discovery request failed: " + stderr[:300])
        if stdout.strip() != "200":
            raise AssertionError("OAuth discovery must return 200, observed " + stdout.strip())
        issuer, grants, scopes = validate_authorization_server_metadata(json.loads(discovery_body.read_text(encoding="utf-8")))
        print("oauth_discovery_status=200")
        print("oauth_issuer_host=" + urlsplit(issuer).hostname)
        print("oauth_grants_supported=" + ",".join(grants))
        print("oauth_scopes_supported=" + (",".join(scopes) if scopes else "not_advertised"))
        print("oauth_authorization_metadata_validation=PASS")
        challenge_headers = work / "challenge.headers"
        challenge_body = work / "challenge.body"
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "remoteview-protected-resource-smoke", "version": "1.0"},
            },
        })
        code, stdout, stderr = run_curl([
            "curl", "--silent", "--show-error", "--max-time", "20",
            "--request", "POST",
            "--header", "Content-Type: application/json",
            "--header", "Accept: application/json, text/event-stream",
            "--data", payload,
            "--dump-header", str(challenge_headers),
            "--output", str(challenge_body),
            "--write-out", "%{http_code}",
            BASE + "/mcp",
        ])
        if code != 0:
            raise RuntimeError("unauthenticated MCP probe failed: " + stderr[:300])
        status = stdout.strip()
        headers = challenge_headers.read_text(encoding="utf-8", errors="replace")
        if status != "401":
            raise AssertionError("unauthenticated MCP ingress must return 401, observed " + status)
        challenge = header_value(headers, "WWW-Authenticate")
        if not challenge:
            raise AssertionError("401 response omitted WWW-Authenticate")
        cache = header_value(headers, "Cache-Control") or ""
        if "no-store" not in cache.lower():
            raise AssertionError("401 challenge response is missing Cache-Control: no-store")
        metadata_url = extract_resource_metadata_url(headers)
        print("mcp_unauthenticated_status=401")
        print("www_authenticate_present=true")
        print("challenge_no_store=true")
        print("resource_metadata_host=" + urlsplit(metadata_url).hostname)
        print("resource_metadata_path=" + urlsplit(metadata_url).path)

        metadata_headers = work / "metadata.headers"
        metadata_body = work / "metadata.json"
        code, stdout, stderr = run_curl([
            "curl", "--silent", "--show-error", "--max-time", "20", "--location",
            "--dump-header", str(metadata_headers),
            "--output", str(metadata_body),
            "--write-out", "%{http_code}",
            metadata_url,
        ])
        if code != 0:
            raise RuntimeError("protected-resource metadata request failed: " + stderr[:300])
        if stdout.strip() != "200":
            raise AssertionError("protected-resource metadata must return 200, observed " + stdout.strip())
        metadata_content_type = header_value(metadata_headers.read_text(encoding="utf-8", errors="replace"), "Content-Type") or ""
        if "json" not in metadata_content_type.lower():
            raise AssertionError("protected-resource metadata Content-Type is not JSON")
        metadata = json.loads(metadata_body.read_text(encoding="utf-8"))
        resource, authorization_hosts = validate_protected_resource_metadata(metadata)
        print("protected_resource_metadata_status=200")
        print("protected_resource_metadata_content_type_json=true")
        print("protected_resource_uri=" + resource)
        print("authorization_server_hosts=" + ",".join(authorization_hosts))
        print("protected_resource_metadata_keys=" + ",".join(sorted(metadata.keys())))

        allowed_headers = work / "cors-allowed.headers"
        code, stdout, stderr = run_curl([
            "curl", "--silent", "--show-error", "--max-time", "20",
            "--request", "OPTIONS",
            "--header", "Origin: https://chatgpt.com",
            "--header", "Access-Control-Request-Method: POST",
            "--header", "Access-Control-Request-Headers: Content-Type, Accept, MCP-Protocol-Version, Authorization",
            "--dump-header", str(allowed_headers),
            "--output", "/dev/null",
            "--write-out", "%{http_code}",
            BASE + "/mcp",
        ])
        if code != 0:
            raise RuntimeError("allowed CORS preflight failed: " + stderr[:300])
        allowed_raw = allowed_headers.read_text(encoding="utf-8", errors="replace")
        allowed_origin = header_value(allowed_raw, "Access-Control-Allow-Origin")
        methods = header_value(allowed_raw, "Access-Control-Allow-Methods") or ""
        if stdout.strip() != "204" or allowed_origin != "https://chatgpt.com" or "POST" not in methods:
            raise AssertionError("allowed ChatGPT CORS preflight did not return the expected 204 / allow-origin / POST")
        print("cors_allowed_origin_status=204")
        print("cors_allowed_origin_exact=true")

        denied_headers = work / "cors-denied.headers"
        code, stdout, stderr = run_curl([
            "curl", "--silent", "--show-error", "--max-time", "20",
            "--request", "OPTIONS",
            "--header", "Origin: https://example.invalid",
            "--header", "Access-Control-Request-Method: POST",
            "--dump-header", str(denied_headers),
            "--output", "/dev/null",
            "--write-out", "%{http_code}",
            BASE + "/mcp",
        ])
        if code != 0:
            raise RuntimeError("denied CORS preflight failed: " + stderr[:300])
        if stdout.strip() != "403":
            raise AssertionError("untrusted Origin must be rejected with 403, observed " + stdout.strip())
        print("cors_untrusted_origin_status=403")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProtectedResourceMetadataUnitTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("protected_resource_metadata_unit_tests=PASS")
    live_smoke()
    print("protected_resource_metadata_and_cors_live_smoke=PASS")
