// Regression harness for the verifier copied from the deployed staging Worker.
// This tests the deployed-source snapshot with a deterministic test JWKS.
// It does NOT prove Cloudflare Access issued a live assertion or that the deployed
// Worker forwarded an authenticated MCP request to its upstream.
import test from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";

globalThis.crypto = webcrypto;

const TEAM = "falling-mountain-3235.cloudflareaccess.com";
const ISSUER = "https://" + TEAM;
const AUDIENCE = "test-access-audience";
let jwksCache = null;
let jwksUntil = 0;
let publicJwk;
let privateKey;

function b64u(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  return Uint8Array.from(atob(s), c => c.charCodeAt(0));
}
function decode(s) {
  return JSON.parse(new TextDecoder().decode(b64u(s)));
}
async function keys() {
  if (jwksCache && Date.now() < jwksUntil) return jwksCache;
  const r = await fetch(ISSUER + "/cdn-cgi/access/certs");
  if (!r.ok) throw new Error("JWKS unavailable");
  const j = await r.json();
  if (!Array.isArray(j.keys)) throw new Error("Invalid JWKS");
  jwksCache = j.keys;
  jwksUntil = Date.now() + 300000;
  return jwksCache;
}

// Keep this verifier in sync with verifyAssertion() in the deployed worker.js.
async function verifyAssertion(token, aud) {
  const p = token.split(".");
  if (p.length !== 3) throw new Error("Malformed assertion");
  const h = decode(p[0]), c = decode(p[1]), now = Math.floor(Date.now() / 1000);
  if (h.alg !== "RS256" || !h.kid) throw new Error("Unsupported assertion algorithm");
  if (c.iss !== ISSUER || !(Array.isArray(c.aud) ? c.aud.includes(aud) : c.aud === aud)) throw new Error("Invalid issuer or audience");
  if (typeof c.exp !== "number" || c.exp <= now || typeof c.nbf === "number" && c.nbf > now + 60) throw new Error("Expired or not-yet-valid assertion");
  const jwk = (await keys()).find(k => k.kid === h.kid && k.kty === "RSA");
  if (!jwk) throw new Error("Signing key not found");
  const key = await crypto.subtle.importKey("jwk", jwk, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
  if (!await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, b64u(p[2]), new TextEncoder().encode(p[0] + "." + p[1]))) throw new Error("Invalid assertion signature");
  return c;
}

function encode(value) {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}
async function token({ header = {}, claims = {}, signingKey = privateKey, corruptSignature = false } = {}) {
  const h = { alg: "RS256", kid: "test-key-1", ...header };
  const now = Math.floor(Date.now() / 1000);
  const c = { iss: ISSUER, aud: AUDIENCE, exp: now + 300, nbf: now - 1, ...claims };
  const input = encode(h) + "." + encode(c);
  const signature = new Uint8Array(await crypto.subtle.sign("RSASSA-PKCS1-v1_5", signingKey, new TextEncoder().encode(input)));
  if (corruptSignature) signature[0] ^= 0xff;
  return input + "." + Buffer.from(signature).toString("base64url");
}
async function rejects(promise, message) {
  await assert.rejects(promise, error => error.message === message);
}

test.before(async () => {
  const pair = await crypto.subtle.generateKey({ name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" }, true, ["sign", "verify"]);
  privateKey = pair.privateKey;
  publicJwk = await crypto.subtle.exportKey("jwk", pair.publicKey);
  publicJwk.kid = "test-key-1";
  publicJwk.alg = "RS256";
  publicJwk.use = "sig";
  globalThis.fetch = async () => new Response(JSON.stringify({ keys: [publicJwk] }), { status: 200, headers: { "content-type": "application/json" } });
});

test.beforeEach(() => { jwksCache = null; jwksUntil = 0; });

test("rejects malformed compact JWT", async () => rejects(verifyAssertion("one.two", AUDIENCE), "Malformed assertion"));
test("rejects non-RS256 algorithm", async () => rejects(verifyAssertion(await token({ header: { alg: "HS256" } }), AUDIENCE), "Unsupported assertion algorithm"));
test("rejects missing key id", async () => rejects(verifyAssertion(await token({ header: { kid: "" } }), AUDIENCE), "Unsupported assertion algorithm"));
test("rejects wrong issuer", async () => rejects(verifyAssertion(await token({ claims: { iss: "https://attacker.invalid" } }), AUDIENCE), "Invalid issuer or audience"));
test("rejects wrong scalar audience", async () => rejects(verifyAssertion(await token({ claims: { aud: "wrong-audience" } }), AUDIENCE), "Invalid issuer or audience"));
test("rejects audience array without the configured audience", async () => rejects(verifyAssertion(await token({ claims: { aud: ["other"] } }), AUDIENCE), "Invalid issuer or audience"));
test("accepts audience array containing configured audience", async () => assert.equal((await verifyAssertion(await token({ claims: { aud: ["other", AUDIENCE] } }), AUDIENCE)).iss, ISSUER));
test("rejects missing expiration", async () => {
  const now = Math.floor(Date.now() / 1000);
  await rejects(verifyAssertion(await token({ claims: { exp: undefined } }), AUDIENCE), "Expired or not-yet-valid assertion");
});
test("rejects expired assertion", async () => rejects(verifyAssertion(await token({ claims: { exp: Math.floor(Date.now() / 1000) - 1 } }), AUDIENCE), "Expired or not-yet-valid assertion"));
test("rejects assertion with future not-before", async () => rejects(verifyAssertion(await token({ claims: { nbf: Math.floor(Date.now() / 1000) + 120 } }), AUDIENCE), "Expired or not-yet-valid assertion"));
test("rejects unknown signing key id", async () => rejects(verifyAssertion(await token({ header: { kid: "unknown-key" } }), AUDIENCE), "Signing key not found"));
test("rejects invalid RSA signature", async () => rejects(verifyAssertion(await token({ corruptSignature: true }), AUDIENCE), "Invalid assertion signature"));
test("accepts valid RS256 assertion and returns claims", async () => {
  const claims = await verifyAssertion(await token(), AUDIENCE);
  assert.equal(claims.iss, ISSUER);
  assert.equal(claims.aud, AUDIENCE);
});
test("rejects unavailable JWKS endpoint", async () => {
  globalThis.fetch = async () => new Response("unavailable", { status: 503 });
  await rejects(verifyAssertion(await token(), AUDIENCE), "JWKS unavailable");
  globalThis.fetch = async () => new Response(JSON.stringify({ keys: [publicJwk] }), { status: 200 });
});
