"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { ApiError, displayMessage, readFailure } from "@/lib/api/errors";
import { send } from "@/lib/api/lane";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { unsavedWork } from "@/lib/leave-guard";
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
const END = "/api/session/support/end/";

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

function endVisit(keepalive = false) {
    return send({ method: "POST", url: END, body: {}, keepalive });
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
    editing,
    stepUp,
    setMessage,
}: {
    editing: boolean;
    stepUp: StepUp;
    setMessage: (message: string | undefined) => void;
}) {
    const t = useTranslations("Support");
    const errors = useTranslations("Errors");
    const { supportRefusal } = useSessionState();
    const [busy, setBusy] = useState(false);
    const toggle = useRef<HTMLButtonElement>(null);
    const asked = useRef(false);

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
            else {
                const failure = displayMessage(error, errors("network"));
                // An answer can be lost after the switch was made; the session tells which holds.
                const read = await loadSession().catch(() => undefined);
                setMessage(
                    read?.support?.editing === next ? undefined : failure,
                );
            }
        } finally {
            setBusy(false);
        }
    }

    return (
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
    const leavingAsked = useRef(false);
    const consoleUrl = `/admin/workspaces/${visit.tenant_id}/`;
    const { session, supportEnd: end, supportRefusal } = useSessionState();
    const editing =
        session?.support?.visit_id === visit.visit_id &&
        session.support.editing;
    const shown = editing ? message : (message ?? supportRefusal?.message);
    const ended = end === "ended";
    const hidden = phase.status === "hidden";

    useEffect(() => {
        function hide() {
            // Leave with unsaved input let the browser ask; the operator chose to go.
            if (leavingAsked.current) void endVisit(true).catch(() => {});
            flushSync(() => setPhase({ status: "hidden" }));
            client.clear();
        }
        window.addEventListener("pagehide", hide);
        return () => window.removeEventListener("pagehide", hide);
    }, [client]);

    function leaveAfterQuestion() {
        leavingAsked.current = true;
        // Any further input means the operator stayed when the browser asked.
        const stay = () => {
            leavingAsked.current = false;
        };
        for (const kind of ["pointerdown", "keydown"])
            document.addEventListener(kind, stay, {
                once: true,
                capture: true,
            });
        window.location.assign(consoleUrl);
    }

    async function leave() {
        if (unsavedWork()) {
            leaveAfterQuestion();
            return;
        }
        flushSync(() => {
            setPhase({ status: "leaving" });
            leaveSupportVisit();
        });
        try {
            await endVisit();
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
                <section
                    className="support-strip"
                    data-editing={editing}
                    aria-label={t("label")}
                >
                    <span>{t("label")}</span>
                    <span>
                        {t("ends", {
                            time: format.clock(visit.ends_at, deviceZone()),
                        })}
                    </span>
                    <EditingSwitch
                        editing={editing}
                        stepUp={stepUp}
                        setMessage={setMessage}
                    />
                    <button
                        type="button"
                        disabled={phase.status === "leaving"}
                        onClick={() => void leave()}
                    >
                        {t("leave")}
                    </button>
                    {shown && (
                        <p className="support-strip-message" role="alert">
                            {shown}
                        </p>
                    )}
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
