import httpx
import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.rows import row_sha256, row_values
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from tests.support.hosted_weather import POINT, RUN, recorded_history
from tests.support.migrations import checks, forward, migrate
from tests.support.migrations import row_values as saved_values
from tests.support.openmeteo import clock

PREVIOUS = ("hosted_weather", "0001_initial")


@pytest.mark.django_db(transaction=True)
def test_existing_weather_rows_keep_their_data_and_become_version_one() -> None:
    window = HourWindow(RUN, RUN + 3 * DAY)
    model = Model.ICON_GLOBAL
    series = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        RUN,
        window,
        now=clock,
        transport=httpx.MockTransport(recorded_history),
    )
    values = row_values(HistoryItem(model, "single_run", RUN, window), series)
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        runs = apps.get_model("hosted_weather", "HostedRun")._default_manager
        original = runs.create(**values, sha256=row_sha256(values))
        before = saved_values(runs.filter(pk=original.pk))
    finally:
        forward()

    after = saved_values(HostedRun.objects.filter(pk=original.pk))
    assert after.pop("version") == 1
    assert after == before
    assert "hostedrun_version_chk" in checks("hosted_weather_hostedrun")
