import { expect, test } from "vitest";
import { add } from "./math.js";

test("three adds", () => {
  expect(add(1, 2)).toBe(3);
});

test("three fails when asked", () => {
  // The self-test's red case sets CIWF_FIXTURE_FAIL=1; only one.test.js then fails.
  expect(process.env.CIWF_FIXTURE_FAIL === "1" && "three" === "one").toBe(false);
});
