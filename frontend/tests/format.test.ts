import assert from "node:assert/strict";
import test from "node:test";
import { formatBytes } from "../src/lib/format.ts";

test("formatBytes promotes rounded values at unit boundaries", () => {
  assert.equal(formatBytes(1_048_575), "1.0 MB");
  assert.equal(formatBytes(1_048_576), "1.0 MB");
  assert.equal(formatBytes(1_048_063), "1023 KB");
  assert.equal(formatBytes(1024 ** 3 - 1), "1.0 GB");
  assert.equal(formatBytes(1024 ** 4 - 1), "1.0 TB");
  assert.equal(formatBytes(524_288), "512 KB");
  assert.equal(formatBytes(1024), "1 KB");
  assert.equal(formatBytes(1), "1 B");
});
