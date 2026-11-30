# Open blend forecast

`open-blend-v2` estimates a plant's hourly generation from four weather models with equal weights.
Each target day has its own members, fit and diagnostics. The calculation uses the supplied slot
and inputs and produces the same result for the same inputs.

The calculation currently starts from member chain matrices and solar geometry. The plant chain
that turns weather into those matrices is in place (`IRRADIANCE.md`, "Forecast method chain");
the versioned weather-to-forecast entry point is not connected to it yet.

## Inputs and hours

The world spans contiguous plant-local days, from the first day of history or meter readings
through the last target day. Timestamps are UTC hour starts. Local dates select the plant facts
in effect on each hour, including the DC in service and export limit, both in MW.

Each weather run represents one member and local day. The required daylight inputs are GHI,
DNI and DHI in W/m² and 2 m temperature in °C. The plant chain uses wind in m/s and supplies six
ten-minute estimates and six clear-sky reference estimates in MW per hour. Meter readings are
usable hourly energy in MWh, supplied at the slot. The calculation uses only readings through
D−2 for a target day D.

## Calculation

1. Fit a level for each member using the absolute error of its hourly estimates after capping each
   sub-step. A day contributes if it has at least three metered daylight hours with a complete,
   positive-mean member estimate. Plateau readings contribute. The float64 grid runs from 0.30 to
   1.60 in steps of 0.0025, with parabolic refinement. Losses decay with a 14-day half-life. The
   fit requires seven counted days and 40 eligible hours on counted days. Fitted levels can move
   by at most 1% a day. A target day uses the fitted level from two days earlier.
2. Select the target day's members with runs and fitted levels. Apply each member's daily level
   series to its power and clear-sky estimates throughout the world. An hour needs at least two
   members with all six sub-steps of both estimates. Average their available values with equal
   weights. The hard blend first caps each member's sub-steps at the export limit, then averages
   them. Model spread is the population standard deviation of members' uncapped hourly means.
3. Build analog history from metered daylight hours with finite blended power and a clear-sky
   mean of at least 2 MW. Invert the capped power calculation to get the clearness error and
   treat meter readings at or above 98% of the export limit as right-censored. With at least 400
   eligible history hours, select up to 300 nearest neighbors using hourly and daily clearness,
   sine of the sun elevation and normalized model spread. Scale each feature by its history
   standard deviation plus `1e-9`. Daily clearness uses all usable hours, including hours
   without meter data.
4. Estimate the median error with Kaplan–Meier probabilities. Place the unresolved tail at a
   clear-sky ceiling estimated from the last 60 history days, using 1.05 as the realized clearness
   ceiling when fewer than 100 eligible hours support the estimate. Evaluate the median using
   the six sub-steps capped at the export limit.
5. From the first day with an analog median, low-sun daylight hours start from the capped mean of
   the blended sub-steps. With 100 eligible low-sun history hours, add their median meter residual
   and clip the result to the export range. Use the hard blend when a daylight hour has no median
   or low-sun result. Night hours are 0 MW even when weather values are missing.

## Results

The first applicable condition determines the day's status.

| Status | Condition | Hours returned |
| --- | --- | --- |
| `too_few_members` | Fewer than two members have a run | None |
| `short_meter_history` | Fewer than two members have both a run and a fitted level | None |
| `short_analog_history` | Fewer than 400 usable analog history hours | None |
| `missing_hours` | At least one daylight hour has no estimate | All |
| `issued` | Every hour has an estimate | All |

An hour's source is `analog`, `low_sun`, `blend` or `missing`. Its value is the capped mean MW,
numerically equal to MWh for the hour, or `None` for a missing daylight estimate. Internal arrays
use NaN for missing data. Diagnostics give the members' levels and run times, the number of
eligible analog hours and the number of meter days through D−2. The `blend_mwh` diagnostic sums
the day's finite hard-blend values during daylight and is `None` when no daylight hour has one.

## In the product

The [shadow forecast job](flows/method-issues.md) prepares weather and meter history held at an
enrolled plant's update slot. The worker invokes each registered version and retains its result
for the next two local days.

## Parity and budget

The synthetic lab fixture covers full and missing members, partial slot-day meter and short
history. Core parity checks hourly values and the hard-blend day total within 0.000001 MW and
MWh, respectively, and levels within a relative tolerance of 0.000000001. A change to a released
method creates a new version with its own shadow days.

The end-to-end budget is 60 seconds and 300 MB of peak traced allocation for 395 history days,
four members and two target days. A local run from chain matrices at that size took 1.99 seconds
and 10.67 MB on Windows. The end-to-end budget is measured once the weather entry point and plant
chain are connected. Before release, the method is also compared with the reference implementation on
licensed plant data outside the repository.
