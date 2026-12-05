from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Tenant
from tests.support.api import verified_admin
from tests.support.domain import make_system
from tests.support.support_visits import (
    open_path,
    operator_in_visit,
    operator_session,
    reads,
    support_headers,
    visits,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_visit_and_read_records_have_tables() -> None:
    assert {"accounts_supportvisit", "accounts_supportread"} <= set(
        connection.introspection.table_names()
    )


def test_a_visit_can_only_be_updated_to_close_it_once() -> None:
    _, visit = operator_in_visit(make_system().tenant)
    rows = visits().objects.filter(pk=visit.pk)
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.update(reason="Rewritten")
    assert rows.update(closed_at=visit.started_at, closing="left") == 1
    for changes in ({"closing": "replaced"}, {"reason": "Rewritten"}, {"closed_at": None}):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.update(**changes)


@pytest.mark.parametrize(("age", "removable"), [(364, False), (366, True)])
def test_a_visit_and_its_reads_are_retained_for_365_days(age: int, removable: bool) -> None:
    _, operator = verified_admin()
    tenant = make_system().tenant
    started = timezone.now() - timedelta(days=age)
    visit = visits().objects.create(
        user=operator,
        tenant_id=tenant.pk,
        workspace=tenant.name,
        reason="Historic",
        session_digest="a" * 64,
        started_at=started,
        ends_at=started + timedelta(minutes=30),
    )
    read = reads().objects.create(visit=visit, screen="portfolio", read_at=started)
    with pytest.raises(IntegrityError), transaction.atomic():
        reads().objects.filter(pk=read.pk).update(read_at=timezone.now())
    if removable:
        assert read.delete()[0] == 1
        assert visit.delete()[0] == 1
    else:
        with pytest.raises(IntegrityError), transaction.atomic():
            read.delete()
        with pytest.raises(IntegrityError), transaction.atomic():
            visits().objects.filter(pk=visit.pk)._raw_delete("default")


@pytest.mark.parametrize("previous_visit", [False, True])
def test_opening_from_two_synchronized_sessions_keeps_one_visit(previous_visit: bool) -> None:
    tenant = make_system().tenant
    other = Tenant.objects.create(name="Another workspace")
    first, operator = verified_admin()
    second = operator_session(operator)
    if previous_visit:
        assert first.post(open_path(tenant), {"reason": "First"}).status_code == 303
        existing = visits().objects.get(user=operator)
        leave_headers = support_headers(first, existing)
    rendezvous = Barrier(2, timeout=10)

    def submit(client: Client, workspace: Tenant, leave: bool) -> int:
        try:
            rendezvous.wait()
            if leave:
                return client.post(
                    "/api/session/support/end/",
                    {},
                    content_type="application/json",
                    headers=leave_headers,
                ).status_code
            return client.post(open_path(workspace), {"reason": "Look"}).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(submit, first, tenant, previous_visit)
        b = pool.submit(submit, second, other, False)
        assert a.result(timeout=20) == (204 if previous_visit else 303)
        assert b.result(timeout=20) == 303

    assert visits().objects.filter(closed_at__isnull=True).count() == 1
    closed = visits().objects.get(closed_at__isnull=False)
    if previous_visit:
        assert closed.tenant_id == tenant.pk
        assert closed.closing in {"left", "replaced"}
        assert visits().objects.get(closed_at__isnull=True).tenant_id == other.pk
    else:
        assert closed.closing == "replaced"
