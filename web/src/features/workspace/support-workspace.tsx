"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { displayMessage, readFailure } from "@/lib/api/errors";
import { send } from "@/lib/api/lane";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { routes, screenOf } from "@/lib/routes";
import {
    leaveSupportVisit,
    useSessionState,
    type SupportVisit,
} from "@/lib/session-client";
import { Notice } from "@/ui/ui";

type Phase =
    | { status: "looking" | "leaving" | "hidden" }
    | { status: "leaveFailed"; message: string };

export function SupportWorkspace({
    visit,
    children,
}: {
    visit: SupportVisit;
    children: ReactNode;
}) {
    const t = useTranslations("Support");
    const dashboard = useTranslations("Dashboard");
    const errors = useTranslations("Errors");
    const format = useFormat();
    const client = useQueryClient();
    const [phase, setPhase] = useState<Phase>({ status: "looking" });
    const screen = screenOf(usePathname());
    const navigate = useNavigate();
    const entries = [
        [
            dashboard("overview"),
            routes.portfolio(visit.tenant_id),
            screen !== "members" && screen !== "inbox",
        ],
        [
            dashboard("members"),
            routes.members(visit.tenant_id),
            screen === "members",
        ],
        [dashboard("inbox"), routes.inbox(visit.tenant_id), screen === "inbox"],
    ] as const;
    const consoleUrl = `/admin/workspaces/${visit.tenant_id}/`;
    const end = useSessionState().supportEnd;
    const ended = end === "ended";
    const hidden = phase.status === "hidden";

    useEffect(() => {
        function hide() {
            flushSync(() => setPhase({ status: "hidden" }));
            client.clear();
        }
        window.addEventListener("pagehide", hide);
        return () => window.removeEventListener("pagehide", hide);
    }, [client]);

    async function leave() {
        flushSync(() => {
            setPhase({ status: "leaving" });
            leaveSupportVisit();
        });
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
                    <nav
                        className="support-navigation"
                        aria-label={dashboard("navigation")}
                    >
                        {entries.map(([label, href, active]) => (
                            <button
                                key={href}
                                type="button"
                                aria-current={active ? "page" : undefined}
                                onClick={() => navigate(href)}
                            >
                                {label}
                            </button>
                        ))}
                    </nav>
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
                ) : end === undefined && phase.status === "looking" ? (
                    children
                ) : null}
            </main>
        </div>
    );
}
