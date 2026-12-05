"use client";
import { useTranslations } from "next-intl";
import type { Region, RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ActionForm, AsyncButton, Field, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { StatusTag } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { CoordinateField } from "@/features/portfolio/coordinate-field";
import { coordinateValue } from "@/features/portfolio/site-location";

type LocationRequest = components["schemas"]["LocationChangeOutput"];

export function RegionSettings({
    region,
    scope,
    forecastsStopped,
}: {
    region: Region;
    scope: RegionScope;
    forecastsStopped: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    const canManage = useCanManageWorkspace();
    const requests = (
        <LocationRequests
            region={region}
            scope={scope}
            forecastsStopped={forecastsStopped}
            canManage={canManage}
        />
    );
    return (
        <section className="panel">
            <h2>{t("plantLocation")}</h2>
            <p>
                {t("currentLocation", {
                    latitude: format.recorded(region.latitude),
                    longitude: format.recorded(region.longitude),
                })}
            </p>
            {canManage ? (
                <details>
                    <summary>{t("requestLocationChange")}</summary>
                    {requests}
                </details>
            ) : (
                requests
            )}
        </section>
    );
}

function LocationRequests({
    region,
    scope,
    forecastsStopped,
    canManage,
}: {
    region: Region;
    scope: RegionScope;
    forecastsStopped: boolean;
    canManage: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    const refresh = useRefresh();
    const requests = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/",
        { path: scope },
    );
    const latest = requests.data?.results[0];
    const place = (row: { latitude: number; longitude: number }) => ({
        latitude: format.recorded(row.latitude),
        longitude: format.recorded(row.longitude),
    });
    return (
        <>
            {canManage && <p>{t("approvalHelp")}</p>}
            <Resource resource={requests} loading={t("loadingRequests")}>
                {() => (
                    <>
                        {latest && latest.status !== "pending" && (
                            <Outcome
                                request={latest}
                                timezone={region.timezone}
                                forecastsStopped={forecastsStopped}
                            />
                        )}
                        {latest?.status === "pending" ? (
                            <PendingRequest
                                request={latest}
                                scope={scope}
                                location={t("location", place(latest))}
                            />
                        ) : (
                            canManage && (
                                <ActionForm
                                    key={region.revision}
                                    submit={t("submitLocationRequest")}
                                    onSubmit={async (data) => {
                                        await api.post(
                                            "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/",
                                            {
                                                path: scope,
                                                body: {
                                                    latitude: coordinateValue(
                                                        "latitude",
                                                        formText(
                                                            data,
                                                            "latitude",
                                                        ),
                                                    ),
                                                    longitude: coordinateValue(
                                                        "longitude",
                                                        formText(
                                                            data,
                                                            "longitude",
                                                        ),
                                                    ),
                                                    reason: formText(
                                                        data,
                                                        "reason",
                                                    ),
                                                    expected_revision:
                                                        region.revision,
                                                },
                                            },
                                        );
                                        return () =>
                                            refresh.workspace(scope.tenant_id);
                                    }}
                                >
                                    <div className="form-grid">
                                        <CoordinateField
                                            axis="latitude"
                                            label={t("latitude")}
                                            defaultValue={region.latitude}
                                        />
                                        <CoordinateField
                                            axis="longitude"
                                            label={t("longitude")}
                                            defaultValue={region.longitude}
                                        />
                                        <Field
                                            label={t("reasonOptional")}
                                            name="reason"
                                            maxLength={1000}
                                        />
                                    </div>
                                </ActionForm>
                            )
                        )}
                    </>
                )}
            </Resource>
        </>
    );
}

function Outcome({
    request,
    timezone,
    forecastsStopped,
}: {
    request: LocationRequest;
    timezone: string;
    forecastsStopped: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    const date = format.date(request.reviewed_at, timezone);
    return (
        <div role="status">
            <p>
                {request.status === "approved"
                    ? t("latestApproved", { date })
                    : request.status === "rejected"
                      ? t("latestRejected", { date })
                      : t("latestWithdrawn", { date })}
            </p>
            {request.status === "approved" && forecastsStopped && (
                <p>{t("forecastsStopped")}</p>
            )}
            {request.decision_reason && (
                <p>{t("decisionNote", { reason: request.decision_reason })}</p>
            )}
        </div>
    );
}

function PendingRequest({
    request,
    scope,
    location,
}: {
    request: LocationRequest;
    scope: RegionScope;
    location: string;
}) {
    const t = useTranslations("RegionSettings");
    const refresh = useRefresh();
    return (
        <div>
            <StatusTag group="LocationChangeStatus" value={request.status} />{" "}
            <span>{location}</span>
            <AsyncButton
                variant="secondary"
                onClick={async () => {
                    await api.post(
                        "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/{request_id}/withdraw/",
                        { path: { ...scope, request_id: request.id } },
                    );
                    await refresh.workspace(scope.tenant_id);
                }}
            >
                {t("withdraw")}
            </AsyncButton>
        </div>
    );
}
