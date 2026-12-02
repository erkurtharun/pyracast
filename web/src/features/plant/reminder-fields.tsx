"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Region } from "@/lib/api";
import { isLanguage, type Language } from "@/i18n/language";
import { AppLink } from "@/ui/app-link";
import { CheckboxField, Select } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { sentUpdate, type SentUpdate } from "./email-update";
import type { Answer } from "./reminder-draft";
import { useRowFocus } from "./row-focus";

export type Row = { id: number; text: string };
export const rowsOf = (values: string[]): Row[] =>
    (values.length ? values : [""]).map((text, id) => ({ id, text }));

type Fields = { enabled: boolean; times: Row[]; language: Language };
export type Change = {
    enabled: (enabled: boolean) => void;
    times: (apply: (rows: Row[]) => Row[]) => void;
    language: (language: Language) => void;
};

const CLOCK = /^(?:[01]\d|2[0-3]):[0-5]\d$/;

export type UpdateTimesLink = { href: string; open: () => void };

function UpdateLine({
    id,
    update,
    updateTimes,
}: {
    id: string;
    update: SentUpdate;
    updateTimes: UpdateTimesLink | undefined;
}) {
    const t = useTranslations("Reminders");
    const text =
        update.day === "none"
            ? t("noUpdatesScheduled")
            : t(
                  update.day === "same"
                      ? "forecastFromUpdate"
                      : "forecastFromPreviousDayUpdate",
                  { time: update.clock },
              );
    return (
        <>
            <p className="field-hint reminder-update-line" id={id}>
                {text}
            </p>
            {updateTimes && (
                <AppLink
                    href={updateTimes.href}
                    className="reminder-update-link"
                    onNavigate={updateTimes.open}
                >
                    {t("editUpdateTimes")}
                </AppLink>
            )}
        </>
    );
}

function DeliveryTimes({
    rows,
    limit,
    change,
    forecastUpdates,
    updateTimes,
}: {
    rows: Row[];
    limit: number;
    change: Change["times"];
    forecastUpdates: Answer["forecast_updates"];
    updateTimes: UpdateTimesLink | undefined;
}) {
    const t = useTranslations("Reminders");
    const { prefix, focusRow } = useRowFocus(rows);
    const updates = rows.map(({ text }) =>
        forecastUpdates && CLOCK.test(text)
            ? sentUpdate(text, forecastUpdates.times)
            : null,
    );
    const firstGap =
        updateTimes && forecastUpdates?.editable
            ? updates.findIndex(
                  (update) => update !== null && update.day !== "same",
              )
            : -1;
    return (
        <fieldset className="reminder-recipients">
            <legend>{t("deliveryTimes")}</legend>
            {rows.map((row, index) => {
                const id = `${prefix}-${row.id}`;
                const lineId = `${id}-update`;
                const update = updates[index];
                return (
                    <div className="reminder-send-time" key={row.id}>
                        <div className="recipient-row">
                            <label className="field" htmlFor={id}>
                                {t("deliveryTime", { index: index + 1 })}
                                <input
                                    id={id}
                                    aria-describedby={
                                        update ? lineId : undefined
                                    }
                                    type="time"
                                    name="times"
                                    value={row.text}
                                    onChange={(event) => {
                                        const text = event.target.value;
                                        change((now) =>
                                            now.map((item) =>
                                                item.id === row.id
                                                    ? { ...item, text }
                                                    : item,
                                            ),
                                        );
                                    }}
                                />
                            </label>
                            {rows.length > 1 && (
                                <button
                                    type="button"
                                    className="button secondary"
                                    aria-label={t("removeDeliveryTime", {
                                        index: index + 1,
                                    })}
                                    onClick={() => {
                                        const neighbour =
                                            rows[index + 1] ?? rows[index - 1];
                                        if (neighbour) focusRow(neighbour.id);
                                        change((now) =>
                                            now.filter(
                                                (item) => item.id !== row.id,
                                            ),
                                        );
                                    }}
                                >
                                    <span aria-hidden="true">&times;</span>
                                </button>
                            )}
                        </div>
                        {update && (
                            <UpdateLine
                                id={lineId}
                                update={update}
                                updateTimes={
                                    index === firstGap ? updateTimes : undefined
                                }
                            />
                        )}
                    </div>
                );
            })}
            <button
                type="button"
                className="button secondary"
                disabled={rows.length >= limit}
                onClick={() => {
                    const id = Math.max(-1, ...rows.map((row) => row.id)) + 1;
                    focusRow(id);
                    change((now) => [...now, { id, text: "" }]);
                }}
            >
                {t("addTime")}
            </button>
            <span className="fine"> {t("dailyLimit", { limit })}</span>
        </fieldset>
    );
}

export function ReminderFields({
    answer,
    region,
    fields,
    change,
    updateTimes,
    children,
}: {
    answer: Answer;
    region: Region;
    fields: Fields;
    change: Change;
    updateTimes?: UpdateTimesLink;
    children: ReactNode;
}) {
    const t = useTranslations("Reminders");
    return (
        <>
            <CheckboxField
                label={t("enableForecastEmailsForThisPlant")}
                name="enabled"
                checked={fields.enabled}
                onChange={change.enabled}
            />
            {region.status !== "approved" && (
                <Notice>{t("approvalRequired")}</Notice>
            )}
            <DeliveryTimes
                rows={fields.times}
                limit={answer.daily_reminder_limit}
                change={change.times}
                forecastUpdates={
                    fields.enabled ? answer.forecast_updates : null
                }
                updateTimes={updateTimes}
            />
            {children}
            <Select
                label={t("emailLanguage")}
                name="language"
                value={fields.language}
                onChange={(event) => {
                    if (isLanguage(event.target.value))
                        change.language(event.target.value);
                }}
                required
            >
                <option value="en">English</option>
                <option value="tr">Türkçe</option>
            </Select>
        </>
    );
}
