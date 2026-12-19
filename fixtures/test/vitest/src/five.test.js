import { expect, test } from "vitest";
import { add } from "./math.js";

test("five adds", () => {
  expect(add(1, 2)).toBe(3);
});

test("five fails when asked", () => {
  // The self-test's red case sets CIWF_FIXTURE_FAIL=1; only one.test.js then fails.
  expect(process.env.CIWF_FIXTURE_FAIL === "1" && "five" === "one").toBe(false);
});
