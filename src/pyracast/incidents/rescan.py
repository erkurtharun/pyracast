from datetime import datetime

from django.db.models import OuterRef, Subquery

from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateStatus,
    OutageReviewStatus,
)


def flag_signals_for_rescan(
    plant_id: int,
    *,
    configuration_id: int,
    from_at: datetime,
    requested_at: datetime,
    other_than: OutageReferenceSource | None = None,
    replaces_support: bool = False,
) -> int:
    versions = OutageCandidateEvidence.objects.filter(
        candidate_id=OuterRef("pk"), revision=OuterRef("revision")
    ).values("support")
    rows = (
        OutageCandidate.objects.select_for_update()
        .filter(
            plant_id=plant_id,
            evidence__configuration_id=configuration_id,
            review_status=OutageReviewStatus.PENDING,
            tracked_through__gt=from_at,
        )
        .annotate(recheck_support=Subquery(versions))
        .order_by("pk")
    )
    if other_than is not None:
        rows = rows.exclude(evidence__reference_source=other_than)
    candidates = list(rows)
    replacements = []
    for candidate in candidates:
        candidate.evidence = {
            **candidate.evidence,
            "recheck_requested_at": requested_at.isoformat(),
            "recheck_from_at": from_at.isoformat(),
            **({"recheck_replaces_support": True} if replaces_support else {}),
        }
        if candidate.ends_at is None:
            candidate.status = OutageCandidateStatus.STALE
        candidate.revision += 1
        replacements.append(
            OutageCandidateEvidence(
                candidate=candidate,
                revision=candidate.revision,
                support=candidate.recheck_support,
                shadow_eligible=False,
            )
        )
    OutageCandidate.objects.bulk_update(candidates, ("evidence", "status", "revision"))
    OutageCandidateEvidence.objects.bulk_create(replacements)
    return len(candidates)
