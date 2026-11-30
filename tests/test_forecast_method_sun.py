import json
from pathlib import Path

import numpy as np

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "forecast_method" / "chain_golden.json").read_text(
        "utf-8"
    )
)


def test_solar_position_matches_reference_at_each_temperature() -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    for case in GOLDEN["solar_position"]:
        site = Site(**case["site"])
        times = np.array([instant.removesuffix("Z") for instant in case["times"]], "datetime64[s]")
        positions = sun.solar_positions(site, times, case["temperature_c"])
        for field in ("zenith", "azimuth", "apparent_zenith", "apparent_elevation"):
            np.testing.assert_allclose(
                getattr(positions, field), case[field], atol=1e-6, rtol=0, err_msg=field
            )
        at_twelve = sun.solar_positions(site, times, 12.0)
        np.testing.assert_array_equal(positions.shape_zenith, at_twelve.apparent_zenith)
        np.testing.assert_array_equal(positions.zenith, at_twelve.zenith)
        np.testing.assert_array_equal(positions.azimuth, at_twelve.azimuth)


def test_daylight_and_midpoint_elevation_match_reference() -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    for case in GOLDEN["daylight"]:
        site = Site(**case["site"])
        starts = np.array(
            [instant.removesuffix("Z") for instant in case["starts"]], "datetime64[s]"
        )
        np.testing.assert_array_equal(sun.daylight_hours(site, starts), case["daylight"])
        np.testing.assert_allclose(
            sun.hour_mid_elevation(site, starts), case["mid_elevation"], atol=1e-6, rtol=0
        )
