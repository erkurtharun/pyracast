"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { ApiError, displayMessage, readFailure } from "@/lib/api/errors";
import { send } from "@/lib/api/lane";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    adoptSession,
    forgetSupportRefusal,
    leaveSupportVisit,
    loadSession,
    useSessionState,
    type Session,
    type SupportVisit,
} from "@/lib/session-client";
import { Notice } from "@/ui/ui";
import {
    StepUpPrompt,
    useStepUp,
    type StepUp,
} from "@/features/account/step-up";

type Phase =
    | { status: "looking" | "leaving" | "hidden" }
    | { status: "leaveFailed"; message: string };

const EDITING = "/api/session/support/editing/";

async function switchEditing(editing: boolean) {
    const sentAt = Date.now();
    const session = await send<Session>({
        method: "POST",
        url: EDITING,
        body: { editing },
    });
    if ((await adoptSession(session, sentAt)) === "superseded")
        await loadSession();
    forgetSupportRefusal();
}

// The switch answers allauth's step-up refusal when no passkey confirmed the operator lately.
function asksForPasskey(error: unknown) {
    return (
        error instanceof ApiError &&
        error.status === 401 &&
        typeof error.body === "object" &&
        error.body !== null &&
        "flows" in ((error.body as { data?: object }).data ?? {})
    );
}

function EditingSwitch({
    visit,
    stepUp,
    message,
    setMessage,
}: {
    visit: SupportVisit;
    stepUp: StepUp;
    message: string | undefined;
    setMessage: (message: string | undefined) => void;
}) {
    const t = useTranslations("Support");
    const errors = useTranslations("Errors");
    const { session, supportRefusal } = useSessionState();
    const [busy, setBusy] = useState(false);
    const toggle = useRef<HTMLButtonElement>(null);
    const asked = useRef(false);
    const editing =
        session?.support?.visit_id === visit.visit_id &&
        session.support.editing;
    const shown = editing ? message : (message ?? supportRefusal?.message);

    useEffect(() => {
        if (supportRefusal) toggle.current?.focus();
    }, [supportRefusal]);

    useEffect(() => {
        if (stepUp.pending) asked.current = true;
        else if (asked.current) {
            asked.current = false;
            toggle.current?.focus();
        }
    }, [stepUp.pending]);

    async function flip() {
        const next = !editing;
        setBusy(true);
        setMessage(undefined);
        try {
            await switchEditing(next);
        } catch (error) {
            // Only a passkey turns editing on, so the prompt offers the passkey alone.
            if (next && asksForPasskey(error))
                stepUp.ask("passkey", () => switchEditing(next));
            else setMessage(displayMessage(error, errors("network")));
        } finally {
            setBusy(false);
        }
    }

    return (
        <>
            <button
                ref={toggle}
                type="button"
                role="switch"
                className="support-switch"
                aria-checked={editing}
                disabled={busy}
                onClick={() => void flip()}
            >
                {t("editing")}
            </button>
            {shown && (
                <p className="support-strip-message" role="alert">
                    {shown}
                </p>
            )}
        </>
    );
}

export function SupportWorkspace({
    visit,
    children,
}: {
    visit: SupportVisit;
    children: ReactNode;
}) {
    const t = useTranslations("Support");
    const errors = useTranslations("Errors");
    const format = useFormat();
    const client = useQueryClient();
    const stepUp = useStepUp();
    const [message, setMessage] = useState<string>();
    const [phase, setPhase] = useState<Phase>({ status: "looking" });
    const consoleUrl = `/admin/workspaces/${visit.tenant_id}/`;
    const { session, supportEnd: end } = useSessionState();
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
            {!ended && !hidden && (
                <section className="support-strip" aria-label={t("label")}>
                    <span>{t("label")}</span>
                    <span aria-hidden="true">·</span>
                    <span>
                        {t("ends", {
                            time: format.clock(visit.ends_at, deviceZone()),
                        })}
                    </span>
                    <span aria-hidden="true">·</span>
                    <EditingSwitch
                        visit={visit}
                        stepUp={stepUp}
                        message={message}
                        setMessage={setMessage}
                    />
                    <span aria-hidden="true">·</span>
                    <button
                        type="button"
                        disabled={phase.status === "leaving"}
                        onClick={() => void leave()}
                    >
                        {t("leave")}
                    </button>
                </section>
            )}
            {!ended && !hidden && stepUp.pending && (
                <section className="support-confirmation">
                    <StepUpPrompt
                        stepUp={stepUp}
                        email={session?.user?.email ?? ""}
                        onError={setMessage}
                    />
                </section>
            )}
            {hidden ? null : ended ? (
                <main id="main" tabIndex={-1}>
                    <Notice>{t("ended")}</Notice>
                    <a className="text-button" href={consoleUrl}>
                        {t("console")}
                    </a>
                </main>
            ) : phase.status === "leaveFailed" ? (
                <main id="main" tabIndex={-1}>
                    <Notice error>{phase.message}</Notice>
                </main>
            ) : end === undefined && phase.status === "looking" ? (
                children
            ) : null}
        </div>
    );
}
