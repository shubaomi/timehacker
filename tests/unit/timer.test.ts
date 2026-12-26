import { describe, expect, it } from "vitest";
import {
  formatDuration,
  formatResultError,
  formatSignedError,
  formatStopwatch,
  measureGame,
  scaledElapsedTime,
} from "@/game/timer";

describe("timer domain", () => {
  it.each([
    [9_989, "9.98", "≈−0.01s", false],
    [9_990, "9.99", "−0.01s", true],
    [9_999, "9.99", "早 <0.01s", true],
    [10_000, "10.00", "+0.00s", true],
    [10_007, "10.00", "晚 <0.01s", true],
    [10_010, "10.01", "+0.01s", true],
    [10_011, "10.01", "≈+0.01s", false],
  ] as const)("keeps the stopwatch and the measured error distinct at %ims", (ms, time, error, success) => {
    const result = measureGame(ms);
    expect(formatStopwatch(result.durationMs)).toBe(time);
    expect(formatResultError(result.errorMs, "zh")).toBe(error);
    expect(result.success).toBe(success);
  });

  it("distinguishes early and late stops below one display tick", () => {
    expect(formatResultError(-1, "en")).toBe("<0.01s early");
    expect(formatResultError(1, "en")).toBe("<0.01s late");
  });

  it("formats milliseconds as a stable laboratory readout", () => {
    expect(formatDuration(0)).toBe("00:00.00");
    expect(formatDuration(10_023)).toBe("00:10.02");
    expect(formatDuration(61_005)).toBe("01:01.00");
  });

  it.each([
    [0, true],
    [9, true],
    [-9, true],
    [10, true],
    [-10, true],
    [11, false],
    [-11, false],
  ])("treats an error of %ims as success=%s", (errorMs, success) => {
    expect(measureGame(10_000 + errorMs).success).toBe(success);
  });

  it("keeps signed and absolute errors", () => {
    expect(measureGame(9_977)).toMatchObject({
      errorMs: -23,
      absoluteErrorMs: 23,
    });
    expect(formatSignedError(-23)).toBe("−0.02s");
    expect(formatSignedError(23)).toBe("+0.02s");
  });

  it("scales hacker time without changing pure time", () => {
    expect(scaledElapsedTime(2_000, 1)).toBe(2_000);
    expect(scaledElapsedTime(2_000, 0.25)).toBe(500);
    expect(() => scaledElapsedTime(2_000, 0)).toThrow(RangeError);
  });
});
