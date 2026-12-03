import { describe, expect, it } from "vitest";
import { isMidTurnInputOff, restoreSteerInput } from "@/lib/steer";
import { V1Error } from "@/lib/v1";

describe("steer helpers", () => {
  it("recognizes 409 mid_turn_input_off errors only", () => {
    expect(isMidTurnInputOff(new V1Error(409, "mid_turn_input_off", "off"))).toBe(true);
    expect(isMidTurnInputOff(new V1Error(409, "conflict", "other"))).toBe(false);
    expect(isMidTurnInputOff(new Error("mid_turn_input_off"))).toBe(false);
  });

  it("restores staged and draft separately while still replying", () => {
    expect(restoreSteerInput({ staged: ["a", "b"], draft: "c" }, [], "", true)).toEqual({
      staged: ["a", "b"],
      draft: "c",
    });
    expect(restoreSteerInput({ staged: ["a"], draft: "b" }, ["newer"], "typing", true)).toEqual({
      staged: ["a", "newer"],
      draft: "b\n\ntyping",
    });
    expect(restoreSteerInput({ staged: ["a"], draft: "" }, [], "typing", true)).toEqual({
      staged: ["a"],
      draft: "typing",
    });
  });

  it("flattens staged and draft back into draft once idle", () => {
    expect(restoreSteerInput({ staged: ["a", "b"], draft: "c" }, ["d"], "e", false)).toEqual({
      staged: [],
      draft: "a\n\nb\n\nc\n\nd\n\ne",
    });
    expect(restoreSteerInput({ staged: [], draft: "only" }, [], "", false)).toEqual({
      staged: [],
      draft: "only",
    });
  });
});
