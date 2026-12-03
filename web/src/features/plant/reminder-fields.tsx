"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Region } from "@/lib/api";
import { isLanguage, type Language } from "@/i18n/language";
import { CheckboxField, Select } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { sendsPreviousDay } from "./email-update";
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

function DeliveryTimes({
    rows,
    limit,
    morning,
    change,
}: {
    rows: Row[];
    limit: number;
    morning: string | null;
    change: Change["times"];
}) {
    const t = useTranslations("Reminders");
    const { prefix, focusRow } = useRowFocus(rows);
    return (
        <fieldset className="reminder-recipients">
            <legend>{t("deliveryTimes")}</legend>
            {rows.map((row, index) => {
                const id = `${prefix}-${row.id}`;
                const hint =
                    morning &&
                    /^\d{2}:\d{2}$/.test(row.text) &&
                    sendsPreviousDay(row.text, morning)
                        ? `${id}-hint`
                        : undefined;
                return (
                    <div className="reminder-send-time" key={row.id}>
                        <div className="recipient-row">
                            <label className="field" htmlFor={id}>
                                {t("deliveryTime", { index: index + 1 })}
                                <input
                                    id={id}
                                    type="time"
                                    name="times"
                                    value={row.text}
                                    aria-describedby={hint}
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
                        {hint && (
                            <p
                                className="field-hint reminder-update-line"
                                id={hint}
                            >
                                {t("sendsForecastMadeYesterday")}
                            </p>
                        )}
                    </div>
                );
            })}
            {rows.length < limit && (
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => {
                        const id =
                            Math.max(-1, ...rows.map((row) => row.id)) + 1;
                        focusRow(id);
                        change((now) => [...now, { id, text: "" }]);
                    }}
                >
                    {t("addTime")}
                </button>
            )}
            <span className="fine"> {t("dailyLimit", { limit })}</span>
        </fieldset>
    );
}

export function ReminderFields({
    answer,
    region,
    fields,
    change,
    children,
}: {
    answer: Answer;
    region: Region;
    fields: Fields;
    change: Change;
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
                morning={fields.enabled ? answer.morning_update : null}
                change={change.times}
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
