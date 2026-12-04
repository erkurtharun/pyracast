import { useLocale, useTranslations } from "next-intl";
import { useId, useState, type Ref } from "react";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { Select } from "@/ui/form";
import { ScrollRegion } from "@/ui/scroll-region";

type Performance = components["schemas"]["PerformanceOutput"];
type PlanDay = NonNullable<Performance["days"][number]["plan_comparison"]>;
type DatedPlan = { date: string; plan: PlanDay };
type Scenario = Performance["plan_comparison"]["financial_scenario"];

export function PlantPlanComparison({
    data,
    onPlanMode,
    modeRef,
}: {
    data: Performance;
    onPlanMode: (mode: PlantAddress["planMode"]) => void;
    modeRef: Ref<HTMLSelectElement>;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const id = useId();
    const summary = data.plan_comparison;
    const official = summary.source === "epias_first_kgup";
    const delta = summary.absolute_error_reduction_mwh;
    const historical = summary.mode === "historical";
    const days = data.days
        .flatMap((day) =>
            day.plan_comparison
                ? [{ date: day.date, plan: day.plan_comparison }]
                : [],
        )
        .toReversed();
    const basisUnverified =
        official && summary.incompatible_plan_days === days.length;

    const size = Math.abs(delta ?? 0);
    const amount =
        size > 0 && size < 0.01
            ? `<${format.rounded(0.01, "MWh")}`
            : format.rounded(size, "MWh");
    return (
        <article className="plan-comparison" aria-labelledby={id}>
            <div className="plan-heading">
                <h3 id={id}>{t("plan_comparison")}</h3>
                {(summary.historical_forecast_days > 0 || historical) && (
                    <Select
                        ref={modeRef}
                        label={t("plan_forecast_basis")}
                        value={summary.mode}
                        onChange={(event) =>
                            onPlanMode(
                                event.target.value === "historical"
                                    ? "historical"
                                    : undefined,
                            )
                        }
                    >
                        <option value="live">{t("plan_live")}</option>
                        <option value="historical">
                            {t("plan_historical")}
                        </option>
                    </Select>
                )}
            </div>
            {!basisUnverified && (
                <p className="plan-verdict">
                    {delta == null
                        ? t(
                              historical
                                  ? "plan_no_historical_match"
                                  : official
                                    ? "official_plan_no_live_match"
                                    : "plan_no_live_match",
                          )
                        : t("plan_verdict", {
                              direction:
                                  delta > 0
                                      ? "lower"
                                      : delta < 0
                                        ? "higher"
                                        : "equal",
                              amount,
                          })}
                </p>
            )}
            {official && (
                <p className="fine">{t("official_plan_cutoff_help")}</p>
            )}
            <p className="fine">
                {t("plan_coverage", {
                    matched: summary.matched_hours,
                    planned: summary.planned_hours,
                })}
                {days.length < data.requested_days &&
                    ` · ${t("plan_days", { covered: days.length, total: data.requested_days })}`}
                {summary.provisional_hours > 0 &&
                    ` · ${t("plan_provisional", { count: summary.provisional_hours })}`}
            </p>
            {summary.incompatible_plan_days > 0 && (
                <p className="fine">
                    {t(
                        official
                            ? "official_plan_meter_mismatch"
                            : "plan_meter_mismatch",
                        {
                            count: summary.incompatible_plan_days,
                        },
                    )}
                </p>
            )}
            {delta != null && (
                <>
                    {!official && (
                        <PlanCosts scenario={summary.financial_scenario} />
                    )}
                    <dl className="plan-errors">
                        <div>
                            <dt>
                                {t(
                                    official
                                        ? "official_plan_deviation"
                                        : "plan_deviation",
                                )}
                            </dt>
                            <dd>
                                {format.rounded(
                                    summary.plan_absolute_error_mwh,
                                    "MWh",
                                )}
                                &nbsp;MWh
                            </dd>
                        </div>
                        <div>
                            <dt>{t("pyracast_deviation")}</dt>
                            <dd>
                                {format.rounded(
                                    summary.forecast_absolute_error_mwh,
                                    "MWh",
                                )}
                                &nbsp;MWh
                            </dd>
                        </div>
                    </dl>
                </>
            )}
            <PlanHours
                options={days}
                timezone={official ? "Europe/Istanbul" : data.timezone}
                historical={historical}
                assumedDays={summary.historical_assumed_days}
            />
        </article>
    );
}

function PlanCosts({ scenario }: { scenario: Scenario }) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    if (scenario.reason === "out_of_range")
        return <p className="fine">{t("plan_cost_out_of_range")}</p>;
    if (scenario.reason === "unsupported_basis")
        return <p className="fine">{t("plan_cost_basis")}</p>;
    if (
        scenario.status !== "available" ||
        scenario.savings == null ||
        !scenario.currency
    ) {
        return (
            <p className="fine">
                {scenario.reason === "mixed_currencies"
                    ? t("plan_cost_currencies")
                    : t("plan_cost_missing", {
                          priced: scenario.priced_hours,
                          matched: scenario.matched_hours,
                      })}
            </p>
        );
    }
    const savings = scenario.savings;
    const zero = !/[1-9]/.test(savings.split(/[eE]/)[0] ?? "");
    const direction = zero
        ? "equal"
        : savings.startsWith("-")
          ? "higher"
          : "lower";
    const money = new Intl.NumberFormat(locale, {
        style: "currency",
        currency: scenario.currency,
    });
    const magnitude = savings.replace(/^-/, "") as `${number}`;
    const rounded = money.format(magnitude);
    const digits = money.resolvedOptions().maximumFractionDigits ?? 2;
    const amount =
        !zero && rounded === money.format(0)
            ? `<${money.format(10 ** -digits)}`
            : rounded;
    return <p>{t("plan_cost_verdict", { amount, direction })}</p>;
}

function PlanHours({
    options,
    timezone,
    historical,
    assumedDays,
}: {
    options: DatedPlan[];
    timezone: string;
    historical: boolean;
    assumedDays: number;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const [date, setDate] = useState<string>();
    const selected = options.find((day) => day.date === date) ?? options[0];
    if (!selected) return null;
    const plan = selected.plan;
    const moment = historical ? plan.forecast_slot_at : plan.forecast_issued_at;
    return (
        <details>
            <summary>{t("plan_hours")}</summary>
            {historical && options.length > 1 && assumedDays > 0 && (
                <p className="fine">
                    {t("plan_assumed_days", { count: assumedDays })}
                </p>
            )}
            {options.length > 1 && (
                <div className="forecast-time">
                    <Select
                        label={t("day")}
                        value={selected.date}
                        onChange={(e) => setDate(e.target.value)}
                    >
                        {options.map((day) => (
                            <option key={day.date} value={day.date}>
                                {format.day(day.date)}
                            </option>
                        ))}
                    </Select>
                </div>
            )}
            <p className="fine">
                {plan.source === "epias_first_kgup"
                    ? t("official_plan_cutoff", {
                          time: format.time(
                              plan.comparison_cutoff_at,
                              timezone,
                          ),
                      })
                    : plan.decision_at &&
                      t("plan_decision", {
                          time: format.time(plan.decision_at, timezone),
                      })}
                {moment &&
                    ` · ${t(historical ? "plan_reference" : "plan_issued", { time: format.time(moment, timezone) })}`}
                {historical &&
                    plan.forecast_calculated_at &&
                    ` · ${t("plan_calculated", { time: format.time(plan.forecast_calculated_at, timezone) })}`}
                {plan.retrieved_at &&
                    ` · ${t("official_plan_retrieved", { time: format.time(plan.retrieved_at, timezone) })}`}
            </p>
            {historical && plan.forecast_configuration_assumed && (
                <p className="fine">{t("plan_assumed_day")}</p>
            )}
            <PlanHourTable
                date={selected.date}
                plan={plan}
                timezone={timezone}
            />
        </details>
    );
}

function PlanHourTable({
    date,
    plan,
    timezone,
}: {
    date: string;
    plan: PlanDay;
    timezone: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const clock = format.intervals(
        timezone,
        plan.hours.map((hour) => [hour.start, hour.end]),
    );
    const caption = `${format.day(date)} · MWh`;
    const cell = (value: number | null | undefined) => (
        <td
            aria-label={
                value == null ? interval("data_unavailable") : undefined
            }
        >
            {format.rounded(value, "MWh")}
        </td>
    );
    return (
        <ScrollRegion label={caption}>
            <table className="comparison-values">
                <caption>{caption}</caption>
                <thead>
                    <tr>
                        <th scope="col">{interval("time_interval")}</th>
                        <th scope="col">{t("plan_actual")}</th>
                        <th scope="col">
                            {t(
                                plan.source === "epias_first_kgup"
                                    ? "official_plan"
                                    : "plan_column",
                            )}
                        </th>
                        <th scope="col">Pyracast</th>
                    </tr>
                </thead>
                <tbody>
                    {plan.hours.map((hour) => (
                        <tr key={hour.start}>
                            <th scope="row">
                                <time dateTime={hour.start}>
                                    {clock(hour.start)}
                                </time>
                                –<wbr />
                                <time dateTime={hour.end}>
                                    {clock(hour.end)}
                                </time>
                            </th>
                            <td
                                aria-label={
                                    hour.actual_energy_mwh == null
                                        ? interval("data_unavailable")
                                        : undefined
                                }
                            >
                                {format.rounded(hour.actual_energy_mwh, "MWh")}
                                {hour.provisional_production && (
                                    <small className="fine">
                                        {t("provisional_production")}
                                    </small>
                                )}
                            </td>
                            {cell(hour.planned_energy_mwh)}
                            {cell(hour.forecast_energy_mwh)}
                        </tr>
                    ))}
                </tbody>
                {(plan.source === "company" || plan.matched_hours > 0) && (
                    <tfoot>
                        <tr>
                            <th scope="row">
                                {t("plan_matched_total", {
                                    count: plan.matched_hours,
                                })}
                            </th>
                            {cell(plan.matched_actual_energy_mwh)}
                            {cell(plan.matched_planned_energy_mwh)}
                            {cell(plan.matched_forecast_energy_mwh)}
                        </tr>
                    </tfoot>
                )}
            </table>
        </ScrollRegion>
    );
}
