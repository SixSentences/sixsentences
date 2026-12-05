import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

const read = (path) => readFileSync(join(process.cwd(), path), "utf8");
const api = read("src/lib/api.ts");
const auth = read("src/lib/auth.tsx");
const login = read("src/app/(auth)/login/page.tsx");
const setup = read("src/app/(auth)/setup/page.tsx");
const hook = read("src/lib/first-run-setup.ts");

test("first-run setup talks to the unauthenticated setup endpoints", () => {
  assert.match(api, /firstRunSetupStatus: \(\) =>\s*request<FirstRunSetupStatus>\("\/auth\/setup", \{ auth: false \}\)/);
  assert.match(api, /request<FirstRunSetupResponse>\("\/auth\/setup", \{\s*method: "POST",\s*body,\s*auth: false,/);
  assert.match(hook, /queryFn: \(\) => api\.firstRunSetupStatus\(\)/);
});

test("the sign-in page hands a deployment without accounts to setup", () => {
  assert.match(login, /useFirstRunSetup\(\)/);
  assert.match(login, /else if \(setup\.data\?\.required\) router\.replace\("\/setup"\)/);
});

test("setup signs the new owner in and never offers a form where the browser may not create one", () => {
  assert.match(setup, /api\.completeFirstRunSetup\(/);
  assert.match(setup, /await signIn\(result\.token\)/);
  assert.match(setup, /if \(setup\.isError \|\| !setup\.data\?\.available\)/);
  assert.match(setup, /autoComplete="new-password"/);
  assert.doesNotMatch(setup, /console\.log/);
});

test("signing out revokes the server session before the browser forgets the token", () => {
  const start = auth.indexOf("const signOut = useCallback");
  const end = auth.indexOf("const setLanguage", start);
  const signOut = auth.slice(start, end);
  const revoke = signOut.indexOf("api.logout()");
  const forget = signOut.indexOf("clearToken();");
  assert.ok(revoke > 0, "signOut must call api.logout()");
  assert.ok(forget > revoke, "the logout request must be issued before the token is cleared");
  assert.match(api, /logout: \(\) => request<\{ logged_out: boolean \}>\("\/auth\/logout", \{ method: "POST" \}\)/);
});
