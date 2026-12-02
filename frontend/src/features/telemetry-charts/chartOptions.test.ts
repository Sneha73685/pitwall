import { describe, expect, it } from "vitest";
import type { TelemetrySample } from "../../api/client";
import { buildChartOption } from "./chartOptions";

function sample(overrides: Partial<TelemetrySample> = {}): TelemetrySample {
  return {
    distance_m: 0,
    time_seconds: 0,
    speed_kph: 200,
    throttle_pct: 100,
    brake_active: false,
    rpm: 10000,
    gear: 5,
    drs_active: false,
    x: 0,
    y: 0,
    z: 0,
    ...overrides,
  };
}

describe("buildChartOption", () => {
  it("builds one grid-aligned series per channel, in PRD order", () => {
    const option = buildChartOption([sample()]);

    expect(option.series).toHaveLength(6);
    expect((option.series as { name: string }[]).map((series) => series.name)).toEqual([
      "Speed",
      "Throttle",
      "Brake",
      "RPM",
      "Gear",
      "DRS",
    ]);
  });

  it("shows distance labels only on the bottom axis, hiding any that would collide", () => {
    const option = buildChartOption([sample()]);
    const xAxes = option.xAxis as { axisLabel: { show: boolean; hideOverlap?: boolean } }[];

    expect(xAxes.map((axis) => axis.axisLabel.show)).toEqual([
      false,
      false,
      false,
      false,
      false,
      true,
    ]);
    expect(xAxes.at(-1)?.axisLabel.hideOverlap).toBe(true);
  });

  it("pairs every channel value with its sample's distance", () => {
    const samples = [
      sample({ distance_m: 0, speed_kph: 100 }),
      sample({ distance_m: 50, speed_kph: 150 }),
    ];

    const option = buildChartOption(samples);
    const speedSeries = (option.series as { name: string; data: [number, number][] }[]).find(
      (series) => series.name === "Speed",
    )!;

    expect(speedSeries.data).toEqual([
      [0, 100],
      [50, 150],
    ]);
  });

  it("maps boolean channels (brake, DRS) to 0/1", () => {
    const samples = [
      sample({ distance_m: 0, brake_active: true, drs_active: false }),
      sample({ distance_m: 10, brake_active: false, drs_active: true }),
    ];

    const option = buildChartOption(samples);
    const series = option.series as { name: string; data: [number, number][] }[];
    const brake = series.find((entry) => entry.name === "Brake")!;
    const drs = series.find((entry) => entry.name === "DRS")!;

    expect(brake.data).toEqual([
      [0, 1],
      [10, 0],
    ]);
    expect(drs.data).toEqual([
      [0, 0],
      [10, 1],
    ]);
  });

  it("uses a step interpolation for discrete channels and a smooth line for continuous ones", () => {
    const option = buildChartOption([sample()]);
    const series = option.series as { name: string; step?: string }[];

    expect(series.find((entry) => entry.name === "Speed")!.step).toBeUndefined();
    expect(series.find((entry) => entry.name === "Brake")!.step).toBe("end");
    expect(series.find((entry) => entry.name === "Gear")!.step).toBe("end");
    expect(series.find((entry) => entry.name === "DRS")!.step).toBe("end");
  });

  it("produces empty series data (not an error) for an empty sample list", () => {
    const option = buildChartOption([]);
    const series = option.series as { data: unknown[] }[];

    expect(series).toHaveLength(6);
    series.forEach((entry) => expect(entry.data).toEqual([]));
  });

  describe("with a second lap (M6 comparison)", () => {
    it("builds two series per channel, suffixed (A)/(B)", () => {
      const option = buildChartOption([sample()], [sample()]);

      expect(option.series).toHaveLength(12);
      const names = (option.series as { name: string }[]).map((series) => series.name);
      expect(names).toContain("Speed (A)");
      expect(names).toContain("Speed (B)");
      expect(names).not.toContain("Speed");
    });

    it("keeps each series' own channel data independent per lap", () => {
      const samplesA = [sample({ distance_m: 0, speed_kph: 100 })];
      const samplesB = [sample({ distance_m: 0, speed_kph: 200 })];

      const option = buildChartOption(samplesA, samplesB);
      const series = option.series as { name: string; data: [number, number][] }[];

      expect(series.find((entry) => entry.name === "Speed (A)")!.data).toEqual([[0, 100]]);
      expect(series.find((entry) => entry.name === "Speed (B)")!.data).toEqual([[0, 200]]);
    });

    it("assigns each lap a fixed, distinct color", () => {
      const option = buildChartOption([sample()], [sample()]);
      const series = option.series as { name: string; color?: string }[];

      const colorA = series.find((entry) => entry.name === "Speed (A)")!.color;
      const colorB = series.find((entry) => entry.name === "Speed (B)")!.color;
      expect(colorA).toBeTruthy();
      expect(colorB).toBeTruthy();
      expect(colorA).not.toBe(colorB);
      // Same lap gets the same color across every channel.
      expect(series.find((entry) => entry.name === "Brake (A)")!.color).toBe(colorA);
      expect(series.find((entry) => entry.name === "Brake (B)")!.color).toBe(colorB);
    });

    it("still applies the correct step/line interpolation per channel to both series", () => {
      const option = buildChartOption([sample()], [sample()]);
      const series = option.series as { name: string; step?: string }[];

      expect(series.find((entry) => entry.name === "Speed (A)")!.step).toBeUndefined();
      expect(series.find((entry) => entry.name === "Speed (B)")!.step).toBeUndefined();
      expect(series.find((entry) => entry.name === "Brake (A)")!.step).toBe("end");
      expect(series.find((entry) => entry.name === "Brake (B)")!.step).toBe("end");
    });
  });

  describe("with a channels filter (M6 Phase 7)", () => {
    it("only builds grids/series for the requested channels, in CHANNELS order", () => {
      const option = buildChartOption([sample()], [sample()], ["brake_active", "speed_kph"]);
      const series = option.series as { name: string }[];

      expect(option.grid).toHaveLength(2);
      expect(option.xAxis).toHaveLength(2);
      expect(option.yAxis).toHaveLength(2);
      expect(series.map((entry) => entry.name)).toEqual([
        "Speed (A)",
        "Speed (B)",
        "Brake (A)",
        "Brake (B)",
      ]);
    });

    it("produces no grids/series when no channels are requested", () => {
      const option = buildChartOption([sample()], [sample()], []);

      expect(option.grid).toHaveLength(0);
      expect(option.series).toHaveLength(0);
    });

    it("defaults to every channel when the filter is omitted", () => {
      const filtered = buildChartOption([sample()]);
      const unfiltered = buildChartOption([sample()], undefined, undefined);

      expect(filtered).toEqual(unfiltered);
      expect((filtered.series as unknown[]).length).toBe(6);
    });
  });

  describe("with corners (M22, docs/m22-design-review.md §8)", () => {
    it("adds a markArea with the exact corner distances to every channel's series", () => {
      const corners = [
        { start_distance_m: 10, end_distance_m: 40 },
        { start_distance_m: 100, end_distance_m: 130 },
      ];
      const option = buildChartOption([sample()], undefined, undefined, corners);
      const series = option.series as { name: string; markArea?: { data: unknown[] } }[];

      for (const entry of series) {
        expect(entry.markArea?.data).toEqual([
          [{ xAxis: 10 }, { xAxis: 40 }],
          [{ xAxis: 100 }, { xAxis: 130 }],
        ]);
      }
    });

    it("marks corner regions as silent (non-interactive, no tooltip)", () => {
      const option = buildChartOption([sample()], undefined, undefined, [
        { start_distance_m: 10, end_distance_m: 40 },
      ]);
      const series = option.series as { markArea?: { silent?: boolean } }[];

      expect(series[0].markArea?.silent).toBe(true);
    });

    it("produces byte-identical output to omitting corners entirely when the list is empty", () => {
      const withEmptyCorners = buildChartOption([sample()], undefined, undefined, []);
      const withoutCorners = buildChartOption([sample()], undefined, undefined);

      expect(withEmptyCorners).toEqual(withoutCorners);
    });

    it("adds no markArea key to any series when corners is omitted", () => {
      const option = buildChartOption([sample()]);
      const series = option.series as { markArea?: unknown }[];

      for (const entry of series) {
        expect(entry.markArea).toBeUndefined();
      }
    });
  });
});
