from datetime import timedelta

import pytest
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError

from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.models import ForecastSeries, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import TOMORROW, issue, publish
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notification_preparation import complete_saved
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT

pytestmark = pytest.mark.django_db(transaction=True)


def test_delivery_records_and_protects_its_tomorrow_issue(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    publish(system, plant, TOMORROW)
    issued = issue(facts, TOMORROW, SLOT - timedelta(hours=2), 70)
    assert prepare_delivery(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == issued.pk
    assert delivery.snapshot_id is None
    assert delivery.prepared_message is not None
    assert (
        delivery.method_issue_id
        == delivery.prepared_message["report_context"]["days"][1]["issue_id"]
    )
    snapshot = complete_saved(system, SLOT - timedelta(hours=1))
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_one_forecast_source_chk"),
        transaction.atomic(),
    ):
        NotificationDelivery.objects.filter(pk=delivery.pk).update(snapshot=snapshot)
    with pytest.raises(ProtectedError):
        issued.delete()

    (history,) = reminder_overview(delivery.schedule, SLOT, administrator=True).deliveries
    assert history.collected_at == issued.issued_at
    assert history.source_age_seconds == 7200
    assert history.forecast_complete is True


def test_retry_reuses_the_frozen_issue_after_a_series_change(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    publish(system, plant, TOMORROW)
    issued = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)

    first: list[EmailMessage] = []

    def failed(message: EmailMessage) -> None:
        first.append(message)
        raise NotSentError

    with replying(failed):
        assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.method_issue_id == issued.pk
    frozen = delivery.prepared_message
    publish(system, plant, TOMORROW, ForecastSeries.SOLCAST, at=SLOT + timedelta(seconds=1))
    with replying(lambda _message: None) as second:
        assert process_notification(delivery.pk, delivery.available_at)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id == issued.pk
    assert delivery.prepared_message == frozen
    assert first[0].body == second[0].body
    assert first[0].attachments == second[0].attachments
