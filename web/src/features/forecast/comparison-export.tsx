import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { displayMessage } from "@/lib/api/errors";
import { sendDownload } from "@/lib/api/lane";
import { hourlyPerformanceExport, performanceExport } from "@/lib/exports";
import type { components } from "@/lib/schema";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";

const XLSX =
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const exportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/export/";
const filenamePattern =
    /(?:^|;)\s*filename=("?)([a-z0-9_-]+\.xlsx)\1(?=\s*(?:;|$))/i;

export function ComparisonExport({
    scope,
    data,
    unavailable,
}: {
    scope: PlantScope;
    data: components["schemas"]["PerformanceOutput"];
    unavailable: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const choice = useTranslations("DataSource");
    const language = useLocale();
    const plant = useExportPlant();
    const [state, setState] = useState<
        | { status: "idle" | "preparing" | "started" }
        | { status: "failed"; message: string }
    >({ status: "idle" });
    const error = state.status === "failed" ? state.message : undefined;
    const running = useRef(false);
    const id = useId();
    const trigger = useRef<HTMLButtonElement>(null);
    const panel = useRef<HTMLDivElement>(null);
    const mode = {
        mode: choice("automatic"),
        time: data.forecast_time ?? undefined,
    };

    function close() {
        const menu = panel.current;
        if (!menu?.matches(":popover-open")) return;
        const hadFocus = menu.contains(document.activeElement);
        menu.hidePopover();
        if (hadFocus) trigger.current?.focus();
    }

    useEffect(() => {
        if (unavailable) close();
    }, [unavailable]);

    async function download() {
        if (running.current || unavailable) return;
        running.current = true;
        setState({ status: "preparing" });
        try {
            const url = apiUrl(exportPath, {
                path: scope,
                query: {
                    start_date: data.start_date,
                    end_date: data.end_date,
                    forecast_time: mode.time,
                },
            });
            const { blob, disposition } = await sendDownload(
                url,
                XLSX,
                language,
            );
            const object = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = object;
            link.download =
                filenamePattern.exec(disposition ?? "")?.[2] ??
                `pyracast-${data.start_date}-${data.end_date}-${t("file")}.xlsx`;
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(object), 1000);
            setState({ status: "started" });
            close();
        } catch (error) {
            setState({
                status: "failed",
                message: displayMessage(error, t("excel_failed")),
            });
        } finally {
            running.current = false;
        }
    }

    return (
        <>
            <div className="comparison-export">
                <button
                    ref={trigger}
                    type="button"
                    className="button secondary comparison-export-trigger"
                    id={`${id}-trigger`}
                    popoverTarget={id}
                    aria-disabled={unavailable}
                    onClick={(event) => {
                        if (unavailable) event.preventDefault();
                    }}
                >
                    {t("download")}
                </button>
                <div
                    ref={panel}
                    className="comparison-export-popover"
                    id={id}
                    popover="auto"
                    role="group"
                    aria-labelledby={`${id}-trigger`}
                >
                    <button
                        type="button"
                        className="button secondary"
                        onClick={() => void download()}
                        aria-busy={state.status === "preparing"}
                        aria-disabled={
                            unavailable || state.status === "preparing"
                        }
                    >
                        {t("download_excel")}
                    </button>
                    <CsvDownload
                        label={t("download_daily")}
                        pending={unavailable}
                        onDownload={close}
                        build={() =>
                            performanceExport(plant, data, t("file"), mode)
                        }
                    />
                    {data.days.some((day) => day.hours.length > 0) && (
                        <CsvDownload
                            label={t("download_hourly")}
                            pending={unavailable}
                            onDownload={close}
                            build={() =>
                                hourlyPerformanceExport(
                                    plant,
                                    data,
                                    t("hourly_file"),
                                    mode,
                                )
                            }
                        />
                    )}
                    <p
                        className="fine comparison-export-progress"
                        role="status"
                    >
                        {state.status === "preparing" && t("excel_preparing")}
                    </p>
                    {error && <p className="fine comparison-error">{error}</p>}
                </div>
                <p className="sr-only" role="status">
                    {state.status === "started" && t("excel_started")}
                </p>
                <p className="sr-only" role="alert">
                    {error}
                </p>
            </div>
            {error && (
                <p
                    className="fine comparison-error comparison-export-error"
                    aria-hidden="true"
                >
                    {error}
                </p>
            )}
        </>
    );
}
