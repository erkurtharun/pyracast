from datetime import timedelta
from io import StringIO

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from pyracast.notifications.models import DeliveryRecipient, NotificationDelivery, ReminderSchedule
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts, PublishedSeries
from tests.support.domain import System
from tests.support.method_email import METHOD, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)
ADDRESS = "operator@example.com"


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("user", 2),
        ("member", 2),
        ("address", 2),
        ("unverified", 2),
        ("secondary", 2),
        ("schedule", 1),
        ("plant", 1),
        ("future", 2),
        ("naive", 2),
        ("date", 2),
    ],
)
def test_preview_refuses_invalid_inputs_before_sending(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    reason: str,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.management.commands.preview_forecast_email import Command

    system, plant, _, _ = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(
        user=system.admin,
        email=ADDRESS,
        primary=reason != "secondary",
        verified=reason != "unverified",
    )
    if reason == "schedule":
        ReminderSchedule.objects.filter(region=system.region).delete()
    at = {
        "future": (SLOT + timedelta(seconds=1)).isoformat(),
        "naive": SLOT.replace(tzinfo=None).isoformat(),
        "date": "not-a-date",
    }.get(reason, SLOT.isoformat())
    username = {"user": "no-user", "member": system.member.username}.get(
        reason, system.admin.username
    )
    with pytest.raises(CommandError) as rejected:
        call_command(
            Command(),
            "--username",
            username,
            "--plant-id",
            str(-1 if reason == "plant" else plant.pk),
            "--series",
            METHOD.value,
            "--to",
            "elsewhere@example.com" if reason == "address" else ADDRESS,
            "--at",
            at,
        )
    assert rejected.value.returncode == code
    assert not getattr(mail, "outbox", [])


@pytest.mark.parametrize("given_at", [False, True])
def test_preview_composes_the_same_mail_to_one_verified_address_without_writes(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    given_at: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from pyracast.notifications.management.commands.preview_forecast_email import Command

    from pyracast.notifications.mail import build_message
    from pyracast.notifications.preparation import compose

    system, plant, delivery, facts = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 60)
    tomorrow = issue(facts, TOMORROW, SLOT, 75)
    models = (NotificationDelivery, DeliveryRecipient, PublishedSeries, MethodIssue)
    before = [model.objects.count() for model in models]
    output = StringIO()
    arguments = ["--at", SLOT.isoformat(), "--language", "tr"] if given_at else []
    with CaptureQueriesContext(connection) as queries:
        call_command(
            Command(),
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--series",
            METHOD.value,
            "--to",
            ADDRESS.upper(),
            *arguments,
            stdout=output,
        )
    assert not any(q["sql"].split(maxsplit=1)[0] in {"INSERT", "UPDATE", "DELETE"} for q in queries)
    assert [model.objects.count() for model in models] == before
    assert not PublishedSeries.objects.exists()
    (preview,) = mail.outbox
    assert preview.to == [ADDRESS.upper()]
    assert preview.cc == preview.bcc == []
    assert preview.extra_headers["Message-ID"].startswith("<preview.")
    if given_at:
        delivery.language = "tr"
    prepared = compose(delivery, SLOT, lambda _day: METHOD)
    delivery.snapshot = prepared.snapshot
    delivery.method_issue = prepared.issue
    expected = build_message(
        delivery, prepared.results, prepared_at=SLOT, report_context=prepared.context
    )
    assert preview.subject == expected.subject
    assert preview.body == expected.body
    assert preview.alternatives == expected.alternatives
    assert attached_sheet(preview)["C11"].value == 150
    assert str(today.pk) in output.getvalue()
    assert str(tomorrow.pk) in output.getvalue()
    assert preview.subject in output.getvalue()
