"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { sectionUnavailable } from "@/lib/on-demand";
import type { PlantAddress, PlantView } from "@/lib/routes";
import {
    ProductionHistory,
    type ShownDay,
} from "@/features/production/production-history";
import { ViewNav } from "@/ui/action";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";

const ForecastPerformance = dynamic(() =>
    import("@/features/forecast/forecast-performance").then(
        (module) => module.ForecastPerformance,
        sectionUnavailable,
    ),
);
const PlanImport = dynamic(() =>
    import("@/features/production/plan-import").then(
        (module) => module.PlanImport,
        sectionUnavailable,
    ),
);

export function ProductionSection({
    scope,
    timezone,
    configurationId,
    measurementBasis,
    view,
    address,
    baseDay,
    leaving,
    show,
    replaceCurrent,
    navigationPending,
    keep,
    onSaved,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    measurementBasis: "net_export" | "ac_generation" | undefined;
    view: PlantView<"production">;
    address: PlantAddress;
    baseDay: string | undefined;
    leaving: boolean;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
    onSaved: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const plan = useTranslations("PlanImport");
    const canManage = useCanManageWorkspace();
    const [importingPlan, setImportingPlan] = useState(false);
    const planButton = useRef<HTMLButtonElement>(null);
    const day = address.date;
    const [history, setHistory] = useState<ShownDay | null>(null);
    const [shown, setShown] = useState({ configurationId, view, day });
    const [discarded, setDiscarded] = useState<string | null>(null);
    if (
        shown.configurationId !== configurationId ||
        shown.view !== view ||
        shown.day !== day
    ) {
        setShown({ configurationId, view, day });
        setDiscarded(
            shown.configurationId !== configurationId && history?.unsent
                ? history.date
                : null,
        );
    }
    return (
        <>
            <ViewNav
                label={t("productionViews")}
                views={[
                    ["actuals", t("actuals")],
                    ["comparison", t("comparison")],
                ]}
                current={view}
                onSelect={(next) => show({ view: next })}
            />
            {discarded !== null && discarded === history?.date && (
                <Notice>{t("configurationChanged")}</Notice>
            )}
            <fieldset
                disabled={leaving}
                inert={leaving}
                aria-busy={leaving || undefined}
            >
                {view === "comparison" ? (
                    <ForecastPerformance
                        key={configurationId}
                        scope={scope}
                        timezone={timezone}
                        address={address}
                        show={show}
                        replaceCurrent={replaceCurrent}
                        navigationPending={navigationPending}
                        keep={keep}
                        planAction={
                            canManage && (
                                <button
                                    ref={planButton}
                                    type="button"
                                    className="button secondary"
                                    aria-haspopup="dialog"
                                    onClick={() => setImportingPlan(true)}
                                >
                                    {plan("title")}
                                </button>
                            )
                        }
                    />
                ) : (
                    <ProductionHistory
                        key={`history-${configurationId}`}
                        scope={scope}
                        configuration={configurationId}
                        timezone={timezone}
                        day={day}
                        baseDay={baseDay}
                        onDay={(next) => show({ date: next })}
                        onKeepDay={(next) => keep({ date: next })}
                        onShown={setHistory}
                        onSaved={onSaved}
                    />
                )}
            </fieldset>
            {importingPlan && canManage && view === "comparison" && (
                <PlanImport
                    scope={scope}
                    timezone={timezone}
                    basis={measurementBasis ?? "net_export"}
                    onClose={() => {
                        setImportingPlan(false);
                        planButton.current?.focus();
                    }}
                    onSaved={onSaved}
                />
            )}
        </>
    );
}
