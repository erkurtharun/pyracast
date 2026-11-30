from decimal import ROUND_HALF_UP, Decimal

from pyracast.openmeteo.series import Point


def coordinate_decimal(value: float) -> Decimal:
    rounded = Decimal(repr(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return rounded if rounded else rounded.copy_abs()


def rounded_point(latitude: float, longitude: float) -> Point:
    point = Point(latitude, longitude)
    return Point(
        float(coordinate_decimal(point.latitude)), float(coordinate_decimal(point.longitude))
    )
