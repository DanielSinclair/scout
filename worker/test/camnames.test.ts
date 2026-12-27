// Camera display names: the same cases as tests/test_camnames.py (Python/Worker parity).
import { expect, it } from "vitest";
import { cleanName } from "../src/camnames";
import cases from "./fixtures/camnames.json";

it("cleans provider camera names exactly like service/camnames.py", () => {
  for (const [raw, want] of cases as [string | null, string][]) {
    expect(cleanName(raw), String(raw)).toBe(want);
    expect(cleanName(want), want).toBe(want); // idempotent
  }
  expect(cleanName("I-80 TV986 -- I-80 : AT AT LINCOLN HWY IC")).toBe("I-80 at Lincoln Hwy Interchange");
  expect(cleanName("I-580 TV518 -- I-580 : AT BAYVIEW AV")).toBe("I-580 at Bayview Ave");
  expect(cleanName("I-80 TV176 -- I-80 : AT LEISURE TOWN RD")).toBe("I-80 at Leisure Town Rd");
});
