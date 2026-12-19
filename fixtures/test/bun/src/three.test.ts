import { expect, test } from "bun:test";
import { add } from "./math";

test("three adds", () => {
  expect(add(1, 2)).toBe(3);
});

test("three fails when asked", () => {
  // The self-test's red case sets CIWF_FIXTURE_FAIL=1; only one.test.ts then fails.
  expect(process.env.CIWF_FIXTURE_FAIL === "1" && "three" === "one").toBe(false);
});
