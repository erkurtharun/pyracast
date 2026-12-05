import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];

export type Closer =
    { kind: "equal" } | { kind: "forecast" | "plan"; margin: number };

export function closer(
    forecast: number | null,
    plan: number | null,
): Closer | null {
    if (forecast == null || plan == null) return null;
    const first = Math.abs(forecast);
    const second = Math.abs(plan);
    if (first === second) return { kind: "equal" };
    return {
        kind: first < second ? "forecast" : "plan",
        margin: difference(Math.max(first, second), Math.min(first, second)),
    };
}

function difference(value: number, actual: number) {
    if (Math.max(Math.abs(value), Math.abs(actual)) >= 1e13)
        return value - actual;
    return (Math.round(value * 100) - Math.round(actual * 100)) / 100;
}

export function fromActual(value: number | null, actual: number | null) {
    return value == null || actual == null ? null : difference(value, actual);
}

export function headToHead(day: ComparisonDayData) {
    return (
        !!day.plan_comparison?.measurement_basis_matches &&
        day.plan_comparison.forecast_slot_at != null
    );
}

export function hourlyScores(day: ComparisonDayData) {
    const plan = day.plan_comparison;
    if (headToHead(day) && plan?.forecast_hourly_mae_mwh != null) {
        return {
            forecast: plan.forecast_hourly_mae_mwh,
            plan: plan.plan_hourly_mae_mwh,
            hours: plan.matched_hours,
        };
    }
    return {
        forecast: day.hourly_mae_mwh,
        plan: null,
        hours: day.matched_hours,
    };
}

export function hasComparisonValues(day: ComparisonDayData) {
    return (
        day.measured_energy_mwh != null ||
        day.predicted_energy_mwh != null ||
        day.plan_comparison?.planned_energy_mwh != null ||
        day.hours.some(
            (hour) =>
                hour.measured_energy_mwh != null ||
                hour.predicted_energy_mwh != null,
        ) ||
        !!day.plan_comparison?.hours.length
    );
}
