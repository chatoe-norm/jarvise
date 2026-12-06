// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import { cooldownRefreshDelay } from "./usernameCooldown.ts";

const waiting = {
  can_set: false,
  remaining: 1,
  cooldown_until_ms: 1_000_000,
};

test("asks for one refresh when the countdown reaches zero", () => {
  assert.equal(cooldownRefreshDelay(waiting, 1_000_000), 0);
  assert.equal(cooldownRefreshDelay(waiting, 1_000_001), 0);
});

test("waits while the server cooldown is still ahead", () => {
  assert.equal(cooldownRefreshDelay(waiting, 999_000), 1_000);
});

test("does not refresh when the server already allows a set or nothing remains", () => {
  assert.equal(cooldownRefreshDelay({ ...waiting, can_set: true }, 2_000_000), null);
  assert.equal(cooldownRefreshDelay({ ...waiting, remaining: 0 }, 2_000_000), null);
  assert.equal(cooldownRefreshDelay({ ...waiting, cooldown_until_ms: null }, 2_000_000), null);
  assert.equal(cooldownRefreshDelay(undefined, 2_000_000), null);
});
