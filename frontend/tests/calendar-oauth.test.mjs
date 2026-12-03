import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import { CALENDAR_READ_SCOPE, validateConnection, validateOAuthStart } from "../js/calendar-model.js";

const challenge = createHash("sha256").update("fixture-verifier").digest("base64url");

function consent(proof) {
  const params = new URLSearchParams({
    client_id: "fixture", redirect_uri: "http://localhost/callback",
    response_type: "code", scope: CALENDAR_READ_SCOPE, state: "fixture-state", ...proof,
  });
  return {
    authorization_url: `https://accounts.google.com/o/oauth2/v2/auth?${params}`,
    expires_in_seconds: 600,
  };
}

test("accepts a read-only consent URL with its S256 challenge", () => {
  const response = consent({ code_challenge: challenge, code_challenge_method: "S256" });
  assert.equal(validateOAuthStart(response), response);
});

for (const [name, proof] of Object.entries({
  "missing both fields": {},
  "missing challenge": { code_challenge_method: "S256" },
  "missing method": { code_challenge: challenge },
  "incorrect method": { code_challenge: challenge, code_challenge_method: "plain" },
  "invalid digest": { code_challenge: "not-a-digest", code_challenge_method: "S256" },
  "extra parameter": { code_challenge: challenge, code_challenge_method: "S256", extra: "fixture" },
})) {
  test(`declines an incomplete or unrecognized consent response (${name})`, () => {
    assert.throws(() => validateOAuthStart(consent(proof)));
  });
}

const noConnection = { connected: false, scope: null, token_expires_at: null };
const needsConsent = { ...noConnection, reauthorization_required: true };

test("recognizes reconsent separately from a missing or verified connection", () => {
  for (const value of [
    noConnection, needsConsent, { connected: true, scope: CALENDAR_READ_SCOPE, token_expires_at: "2026-12-02T00:00:00Z" },
  ]) {
    assert.equal(validateConnection(value), value);
  }
});

test("rejects contradictory or ambiguous reauthorization status", () => {
  for (const value of [
    { ...needsConsent, connected: true }, { ...needsConsent, scope: CALENDAR_READ_SCOPE },
    { ...needsConsent, token_expires_at: "2026-12-02T00:00:00Z" }, { ...needsConsent, reauthorization_required: "true" },
  ]) {
    assert.throws(() => validateConnection(value));
  }
});
