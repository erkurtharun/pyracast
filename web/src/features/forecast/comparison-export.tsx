import { useLocale, useTranslations } from "next-intl";
import { useRef, useState } from "react";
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
    const running = useRef(false);
    const mode = {
        mode: choice("automatic"),
        time: data.forecast_time ?? undefined,
    };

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
        <div className="comparison-export">
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => void download()}
                    aria-busy={state.status === "preparing"}
                    aria-disabled={unavailable || state.status === "preparing"}
                >
                    {t("download_excel")}
                </button>
                <details className="comparison-csv">
                    <summary>{t("csv_options")}</summary>
                    <div className="button-group">
                        <CsvDownload
                            label={t("download_daily")}
                            pending={unavailable}
                            build={() =>
                                performanceExport(plant, data, t("file"), mode)
                            }
                        />
                        {data.days.some((day) => day.hours.length > 0) && (
                            <CsvDownload
                                label={t("download_hourly")}
                                pending={unavailable}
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
                    </div>
                </details>
            </div>
            <p className="fine" role="status">
                {state.status === "preparing" && t("excel_preparing")}
                {state.status === "started" && t("excel_started")}
            </p>
            {state.status === "failed" && (
                <p className="fine comparison-error" role="alert">
                    {state.message}
                </p>
            )}
        </div>
    );
}
