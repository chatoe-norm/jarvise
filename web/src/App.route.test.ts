import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const source = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "App.tsx"), "utf8");

describe("partner routes", () => {
  it("redirects /admin to /partner and does not import PartnerPage", () => {
    assert.match(source, /path="\/admin"/);
    assert.match(source, /pathname: "\/partner"/);
    assert.match(source, /replace/);
    assert.match(source, /path="\/partner"/);
    assert.doesNotMatch(source, /PartnerPage/);
  });
});
