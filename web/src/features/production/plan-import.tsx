"use client";

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { useWriteErrorMessage } from "@/ui/form";
import { planTemplate, readPlanFile } from "./plan-file";
import styles from "./plan-import.module.css";

type Basis = "net_export" | "ac_generation";
type FileState =
    | { status: "empty" | "reading" }
    | { status: "invalid"; message: string }
    | {
          status: "ready";
          plans: ReturnType<typeof readPlanFile>;
          hours: number;
      };

export function PlanImport({
    scope,
    timezone,
    basis,
    onClose,
    onSaved,
}: {
    scope: PlantScope;
    timezone: string;
    basis: Basis;
    onClose: () => void;
    onSaved: () => Promise<unknown>;
}) {
    const t = useTranslations("PlanImport");
    const locale = useLocale();
    const writeError = useWriteErrorMessage();
    const dialog = useRef<HTMLDialogElement>(null);
    const sequence = useRef(0);
    const title = useId();
    const [selection, setSelection] = useState<FileState>({ status: "empty" });
    const [meter, setMeter] = useState(basis);
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState("");
    const [receipt, setReceipt] = useState("");
    useEffect(() => {
        dialog.current?.showModal();
    }, []);

    async function read(file: File | undefined) {
        const id = ++sequence.current;
        setError("");
        setSelection({ status: file ? "reading" : "empty" });
        if (!file) return;
        try {
            if (file.size > 2 * 1024 * 1024) throw new DisplayError(t("size"));
            const plans = readPlanFile(
                await file.text(),
                timezone,
                (reason, row) => new DisplayError(t(reason, { row })),
            );
            const hours = plans.reduce(
                (count, plan) => count + plan.hours.length,
                0,
            );
            if (hours > 2000) throw new DisplayError(t("limit"));
            if (id === sequence.current)
                setSelection({ status: "ready", plans, hours });
        } catch (cause) {
            if (id === sequence.current)
                setSelection({ status: "invalid", message: writeError(cause) });
        }
    }
    async function save() {
        if (selection.status !== "ready" || saving || receipt) return;
        setSaving(true);
        setError("");
        try {
            const result = await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production-plan/",
                {
                    path: scope,
                    body: {
                        plans: selection.plans.map((plan) => ({
                            ...plan,
                            measurement_basis: meter,
                        })),
                    },
                },
            );
            setReceipt(
                result.plans_recorded || result.plans_enriched
                    ? t("saved")
                    : t("unchanged"),
            );
            await onSaved();
        } catch (cause) {
            const first =
                cause instanceof ApiError
                    ? Object.values(cause.fields)[0]
                    : undefined;
            setError(first || writeError(cause));
        } finally {
            setSaving(false);
        }
    }
    const template = planTemplate(locale);
    return (
        <dialog
            ref={dialog}
            className={styles.dialog}
            aria-labelledby={title}
            onCancel={(event) => {
                if (saving) event.preventDefault();
            }}
            onClose={onClose}
        >
            <h2 id={title}>{t("title")}</h2>
            {receipt ? (
                <p role="status">{receipt}</p>
            ) : (
                <fieldset disabled={saving} className={styles.fields}>
                    <p>{t("instructions")}</p>
                    <a
                        download="pyracast-plan.csv"
                        href={`data:text/csv;charset=utf-8,${encodeURIComponent(template)}`}
                    >
                        {t("template")}
                    </a>
                    <label>
                        {t("file")}
                        <input
                            type="file"
                            accept=".csv,.tsv,text/csv,text/tab-separated-values"
                            onChange={(event) =>
                                void read(event.target.files?.[0])
                            }
                        />
                    </label>
                    <label>
                        {t("basis")}
                        <select
                            value={meter}
                            onChange={(event) =>
                                setMeter(
                                    event.target.value === "ac_generation"
                                        ? "ac_generation"
                                        : "net_export",
                                )
                            }
                        >
                            <option value="net_export">{t("net")}</option>
                            <option value="ac_generation">{t("ac")}</option>
                        </select>
                    </label>
                    <details>
                        <summary>{t("fileHelp")}</summary>
                        <p>{t("format", { zone: timezone })}</p>
                        <p>{t("pricing")}</p>
                    </details>
                    {selection.status === "ready" && (
                        <p role="status">
                            {t("preview", {
                                days: new Set(
                                    selection.plans.map(
                                        (plan) => plan.target_date,
                                    ),
                                ).size,
                                hours: selection.hours,
                            })}
                        </p>
                    )}
                    {selection.status === "invalid" && (
                        <p role="alert" className="notice error">
                            {selection.message}
                        </p>
                    )}
                </fieldset>
            )}
            {error && (
                <p role="alert" className="notice error">
                    {error}
                </p>
            )}
            <div className={styles.actions}>
                <button
                    type="button"
                    className="button secondary"
                    disabled={saving}
                    onClick={() => dialog.current?.close()}
                >
                    {t("close")}
                </button>
                {!receipt && (
                    <button
                        type="button"
                        className="button primary"
                        disabled={selection.status !== "ready" || saving}
                        onClick={() => void save()}
                    >
                        {saving ? t("saving") : t("save")}
                    </button>
                )}
            </div>
        </dialog>
    );
}
