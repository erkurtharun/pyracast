"use client";
import { useTranslations } from "next-intl";
import type { Region, RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useApiQuery, useRefresh, type Loaded } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ActionForm, AsyncButton, Field, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { StatusTag } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { CoordinateField } from "@/features/portfolio/coordinate-field";
import { coordinateValue } from "@/features/portfolio/site-location";
import { TimezoneField } from "@/features/portfolio/timezone-field";

type LocationRequest = components["schemas"]["LocationChangeOutput"];
type LocationRequestList =
    components["schemas"]["PaginatedLocationChangeOutputList"];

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
    const { manage, propose } = useWorkspaceCapabilities();
    const requests = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/",
        { path: scope },
    );
    return (
        <section className="panel">
            <h2>{t("plantLocation")}</h2>
            <p>
                {t("currentLocation", {
                    latitude: format.recorded(region.latitude),
                    longitude: format.recorded(region.longitude),
                    timezone: region.timezone,
                })}
            </p>
            {manage || propose ? (
                <details>
                    <summary>{t("requestLocationChange")}</summary>
                    <LocationRequestForm
                        region={region}
                        scope={scope}
                        forecastsStopped={forecastsStopped}
                        requests={requests}
                    />
                </details>
            ) : (
                <Resource resource={requests} loading={t("loadingRequests")}>
                    {({ results: [latest] }) => (
                        <LatestLocationRequest
                            request={latest}
                            scope={scope}
                            timezone={region.timezone}
                            forecastsStopped={forecastsStopped}
                        />
                    )}
                </Resource>
            )}
        </section>
    );
}

function LatestLocationRequest({
    request,
    scope,
    timezone,
    forecastsStopped,
}: {
    request: LocationRequest | undefined;
    scope: RegionScope;
    timezone: string;
    forecastsStopped: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    if (!request) return null;
    return request.status === "pending" ? (
        <PendingRequest
            request={request}
            scope={scope}
            location={t("location", {
                latitude: format.recorded(request.latitude),
                longitude: format.recorded(request.longitude),
                timezone: request.timezone,
            })}
        />
    ) : (
        <Outcome
            request={request}
            timezone={timezone}
            forecastsStopped={forecastsStopped}
        />
    );
}

function LocationRequestForm({
    region,
    scope,
    forecastsStopped,
    requests,
}: {
    region: Region;
    scope: RegionScope;
    forecastsStopped: boolean;
    requests: Loaded<LocationRequestList>;
}) {
    const t = useTranslations("RegionSettings");
    const refresh = useRefresh();

    async function submitRequest(data: FormData) {
        await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/",
            {
                path: scope,
                body: {
                    latitude: coordinateValue(
                        "latitude",
                        formText(data, "latitude"),
                    ),
                    longitude: coordinateValue(
                        "longitude",
                        formText(data, "longitude"),
                    ),
                    timezone: formText(data, "timezone"),
                    reason: formText(data, "reason"),
                    expected_revision: region.revision,
                },
            },
        );
        return () => refresh.workspace(scope.tenant_id);
    }

    return (
        <>
            <p>{t("approvalHelp")}</p>
            <Resource resource={requests} loading={t("loadingRequests")}>
                {({ results: [latest] }) => (
                    <>
                        <LatestLocationRequest
                            request={latest}
                            scope={scope}
                            timezone={region.timezone}
                            forecastsStopped={forecastsStopped}
                        />
                        {latest?.status !== "pending" && (
                            <ActionForm
                                key={region.revision}
                                submit={t("submitLocationRequest")}
                                onSubmit={submitRequest}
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
                                    <TimezoneField
                                        label={t("timezone")}
                                        defaultValue={region.timezone}
                                    />
                                    <Field
                                        label={t("reasonOptional")}
                                        name="reason"
                                        maxLength={1000}
                                    />
                                </div>
                            </ActionForm>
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
