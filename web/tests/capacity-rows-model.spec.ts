import type { components } from "../src/lib/schema";
import { expect, test } from "./support/test";

type Row = components["schemas"]["CapacityRowOutput"];

test("dated capacity determines the previous period, values and effects of deleting a row", async () => {
    const { capacityEnd, capacityOn, canDeleteCapacity, capacityDeleteResult } =
        await import("../src/features/plant/workspace/capacity-rows");
    const past: Row = {
        entry: 1,
        first_day: "2025-10-23",
        export_limit_mw: 93.01,
        dc_capacity_mw: 121.08,
        state: "past",
    };
    const current: Row = {
        entry: 2,
        first_day: "2026-03-08",
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        state: "current",
    };
    const planned: Row = {
        ...past,
        entry: 3,
        first_day: "2026-12-11",
        state: "planned",
    };
    const rows = [current, past];
    expect(capacityEnd(rows, past)).toBe("2026-03-07");
    expect(capacityOn(rows, "2025-11-01")).toEqual(past);
    expect(capacityOn(rows, "2025-10-01")).toBeUndefined();
    expect(canDeleteCapacity([current], current)).toBe(false);
    expect(canDeleteCapacity([planned, current], current)).toBe(false);
    expect(canDeleteCapacity(rows, current)).toBe(true);
    expect(canDeleteCapacity([planned, current], planned)).toBe(true);
    expect(capacityDeleteResult(rows, current)).toEqual({
        kind: "continues",
        firstDay: "2026-03-08",
        exportLimit: 93.01,
        panelCapacity: 121.08,
    });
    expect(capacityDeleteResult(rows, past)).toEqual({
        kind: "gap",
        firstDay: "2025-10-23",
        lastDay: "2026-03-07",
    });
    expect(
        capacityDeleteResult([planned, current, past], current),
    ).toMatchObject({
        kind: "continues",
        mergedDay: "2026-12-11",
    });
});
