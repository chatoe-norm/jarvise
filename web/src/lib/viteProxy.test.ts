import assert from "node:assert/strict";
import path from "node:path";
import { describe, it } from "node:test";
import { loadConfigFromFile, type ProxyOptions } from "vite";

const PATHS = ["/api", "/approvals", "/kill-switch", "/paper", "/healthz"] as const;
const TARGET = "http://127.0.0.1:8080";

describe("vite dev proxy", () => {
  it("forwards the browser Host on every CSRF-protected path", async () => {
    const loaded = await loadConfigFromFile(
      { command: "serve", mode: "development" },
      path.resolve(import.meta.dirname, "../../vite.config.ts"),
      undefined,
      "silent",
    );
    assert.ok(loaded);
    const proxy = loaded.config.server?.proxy;
    assert.ok(proxy && !Array.isArray(proxy));

    assert.deepEqual(Object.keys(proxy).sort(), [...PATHS].sort());
    for (const route of PATHS) {
      const entry: string | ProxyOptions | undefined = proxy[route];
      assert.ok(entry && typeof entry === "object");
      assert.equal(entry.changeOrigin, false);
      assert.equal(entry.target, TARGET);
    }
  });
});
