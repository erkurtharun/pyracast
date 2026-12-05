"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { usePathname, useSearchParams } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { displayMessage, readFailure } from "@/lib/api/errors";
import { onSupportEnd, send } from "@/lib/api/lane";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { plantAddress, routes, screenOf } from "@/lib/routes";
import type { SupportVisit } from "@/lib/session-client";
import { Notice } from "@/ui/ui";
import { Replace } from "./redirect";

type Phase =
    | { status: "looking" | "leaving" | "ended" | "hidden" }
    | { status: "leaveFailed"; message: string };

function visitRedirect(tenant: number, path: string, search: URLSearchParams) {
    const screen = screenOf(path);
    if (screen === "portfolio" && path === routes.portfolio(tenant)) return;
    const plant = path.match(/^\/app\/w\/(\d+)\/plants\/(\d+)\/(\w+)\/$/);
    if (!plant || Number(plant[1]) !== tenant) return routes.portfolio(tenant);
    const site = Number(plant[2]);
    const section = plant[3];
    if (section === "forecast") return;
    if (section === "production") {
        const address = plantAddress("production", search);
        if (address.view === "comparison") return;
        return routes.plant(tenant, site, "production", {
            ...address,
            view: "comparison",
        });
    }
    if (section === "settings") {
        const view = search.get("view");
        if (view === null || view === "location" || view === "configuration")
            return;
        return routes.plant(tenant, site, "settings");
    }
    return routes.plant(tenant, site, "forecast");
}

export function SupportWorkspace({
    visit,
    current,
    children,
}: {
    visit: SupportVisit;
    current: number | undefined;
    children: ReactNode;
}) {
    const t = useTranslations("Support");
    const dashboard = useTranslations("Dashboard");
    const errors = useTranslations("Errors");
    const format = useFormat();
    const client = useQueryClient();
    const [phase, setPhase] = useState<Phase>({ status: "looking" });
    const path = usePathname();
    const search = useSearchParams();
    const consoleUrl = `/admin/workspaces/${visit.tenant_id}/`;
    const replaced = current !== visit.visit_id;
    const ended = replaced || phase.status === "ended";
    const hidden = phase.status === "hidden";
    const redirect = visitRedirect(visit.tenant_id, path, search);
    const endsAt = Date.parse(visit.ends_at);

    useEffect(() => {
        if (!replaced) return;
        client.clear();
    }, [client, replaced]);

    useEffect(() => {
        function end() {
            setPhase({ status: "ended" });
            client.clear();
        }
        function hide() {
            flushSync(() => setPhase({ status: "hidden" }));
            client.clear();
        }
        const unsubscribe = onSupportEnd(end);
        const timer = window.setTimeout(end, Math.max(0, endsAt - Date.now()));
        window.addEventListener("pagehide", hide);
        return () => {
            unsubscribe();
            window.clearTimeout(timer);
            window.removeEventListener("pagehide", hide);
        };
    }, [client, endsAt]);

    async function leave() {
        flushSync(() => setPhase({ status: "leaving" }));
        client.clear();
        try {
            await send({
                method: "POST",
                url: "/api/session/support/end/",
                body: {},
            });
            window.location.assign(consoleUrl);
        } catch (error) {
            setPhase((previous) =>
                previous.status === "leaving"
                    ? {
                          status: "leaveFailed",
                          message: displayMessage(
                              readFailure(error),
                              errors("network"),
                          ),
                      }
                    : previous,
            );
        }
    }

    return (
        <div className="support-shell">
            <a className="skip-link" href="#main">
                {dashboard("skipContent")}
            </a>
            {!ended && !hidden && (
                <>
                    <section className="support-strip" aria-label={t("label")}>
                        <span>{t("viewOnly")}</span>
                        <span aria-hidden="true">·</span>
                        <span>
                            {t("ends", {
                                time: format.clock(visit.ends_at, deviceZone()),
                            })}
                        </span>
                        <span aria-hidden="true">·</span>
                        <button
                            type="button"
                            disabled={phase.status === "leaving"}
                            onClick={() => void leave()}
                        >
                            {t("leave")}
                        </button>
                    </section>
                    <header className="topbar">
                        <span className="topbar-label">{visit.workspace}</span>
                    </header>
                </>
            )}
            <main id="main" tabIndex={-1}>
                {hidden ? null : ended ? (
                    <>
                        <Notice>{t("ended")}</Notice>
                        <a className="text-button" href={consoleUrl}>
                            {t("console")}
                        </a>
                    </>
                ) : phase.status === "leaveFailed" ? (
                    <Notice error>{phase.message}</Notice>
                ) : phase.status === "looking" ? (
                    redirect ? (
                        <Replace href={redirect} />
                    ) : (
                        children
                    )
                ) : null}
            </main>
        </div>
    );
}
