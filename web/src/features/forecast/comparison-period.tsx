import { useTranslations } from "next-intl";
import { useId, useRef, useState, type SubmitEvent } from "react";
import { ControlField } from "@/ui/form";
import { shiftDay } from "./date-bounds";

type Period = { start: string; end: string };
const presets = [
    { label: "yesterday", days: 1 },
    { label: "last_week", days: 7 },
    { label: "last_month", days: 30 },
] as const;

type Problem = {
    field: keyof Period;
    message:
        | "enter_start"
        | "enter_end"
        | "past_date"
        | "end_before_start"
        | "over_one_year";
};

function rangeProblem(
    { start, end }: Period,
    latest: string,
): Problem | undefined {
    if (start.length !== 10) return { field: "start", message: "enter_start" };
    if (end.length !== 10) return { field: "end", message: "enter_end" };
    if (start > latest) return { field: "start", message: "past_date" };
    if (end > latest) return { field: "end", message: "past_date" };
    if (end < start) return { field: "end", message: "end_before_start" };
    const anniversary = new Date(`${start}T00:00:00Z`);
    anniversary.setUTCFullYear(anniversary.getUTCFullYear() + 1);
    if (end >= anniversary.toISOString().slice(0, 10))
        return { field: "end", message: "over_one_year" };
}

export function ComparisonPeriod({
    period,
    latest,
    onChoose,
}: {
    period: Period;
    latest: string;
    onChoose: (period: Period) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const fieldsId = useId();
    const startInput = useRef<HTMLInputElement>(null);
    const endInput = useRef<HTMLInputElement>(null);
    const presetsRef = useRef<HTMLDivElement>(null);
    const active = presets.find(
        ({ days }) =>
            period.end === latest &&
            period.start === shiftDay(latest, 1 - days),
    )?.label;
    const key = `${period.start}/${period.end}`;
    const [draft, setDraft] = useState<{
        key: string;
        open: boolean;
        period: Period;
        problem?: Problem;
    }>();
    const editing = draft?.key === key ? draft : undefined;
    const open = editing?.open ?? active === undefined;
    const values = editing?.period ?? period;
    const problem = editing?.problem;

    function apply(event: SubmitEvent) {
        event.preventDefault();
        const problem = rangeProblem(values, latest);
        if (problem) {
            setDraft({ key, open: true, period: values, problem });
            (problem.field === "start"
                ? startInput
                : endInput
            ).current?.focus();
            return;
        }
        if (
            values.end === latest &&
            (values.start !== period.start || values.end !== period.end)
        ) {
            const preset = presets.find(
                ({ days }) => values.start === shiftDay(latest, 1 - days),
            );
            if (preset)
                presetsRef.current
                    ?.querySelector<HTMLButtonElement>(
                        `[data-period="${preset.label}"]`,
                    )
                    ?.focus();
        }
        onChoose(values);
    }

    return (
        <div className="comparison-period">
            <div
                aria-label={t("period")}
                className="button-group comparison-presets"
                ref={presetsRef}
                role="group"
            >
                {presets.map(({ label, days }) => (
                    <button
                        key={label}
                        type="button"
                        data-period={label}
                        className="button secondary"
                        aria-pressed={active === label}
                        onClick={() => {
                            setDraft(undefined);
                            onChoose({
                                start: shiftDay(latest, 1 - days),
                                end: latest,
                            });
                        }}
                    >
                        {t(label)}
                    </button>
                ))}
                <button
                    type="button"
                    className="button secondary"
                    aria-expanded={open}
                    aria-controls={fieldsId}
                    onClick={() =>
                        setDraft({ key, open: !open, period: values })
                    }
                >
                    {t("custom_range")}
                </button>
            </div>
            <div id={fieldsId} hidden={!open}>
                {open && (
                    <form
                        className="forecast-controls comparison-custom"
                        onSubmit={apply}
                        noValidate
                    >
                        {(["start", "end"] as const).map((field) => (
                            <ControlField
                                key={field}
                                label={t(
                                    field === "start"
                                        ? "start_date"
                                        : "end_date",
                                )}
                            >
                                <input
                                    type="date"
                                    ref={
                                        field === "start"
                                            ? startInput
                                            : endInput
                                    }
                                    required
                                    value={values[field]}
                                    max={latest}
                                    aria-invalid={
                                        problem?.field === field || undefined
                                    }
                                    aria-describedby={
                                        problem?.field === field
                                            ? `${fieldsId}-error`
                                            : `${fieldsId}-limit`
                                    }
                                    onChange={(event) =>
                                        setDraft({
                                            key,
                                            open: true,
                                            period: {
                                                ...values,
                                                [field]: event.target.value,
                                            },
                                        })
                                    }
                                />
                            </ControlField>
                        ))}
                        <button className="button" type="submit">
                            {t("load_performance")}
                        </button>
                        <p className="fine" id={`${fieldsId}-limit`}>
                            {t("range_limit")}
                        </p>
                        {problem && (
                            <p
                                className="fine comparison-error"
                                id={`${fieldsId}-error`}
                                role="alert"
                            >
                                {t(problem.message)}
                            </p>
                        )}
                    </form>
                )}
            </div>
        </div>
    );
}
