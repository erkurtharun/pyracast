# H2 fixtures (lab-made, synthetic)

Copy unchanged into `tests/fixtures/forecast_method/`; never regenerate them in a worktree. Nothing comes from the
plant: both generators patch every pandas/numpy file reader to refuse, so they read no meter, archive or cache.

| File | Bytes | What |
| --- | --- | --- |
| `../../H2a/fixtures/chain_golden.json` | 137,999 | pvlib 0.16.1 solar positions (400), daylight and mid elevation (4 days), chain cases with power, clear and sub-step intermediates |
| `../../H2a/fixtures/chain_golden.manifest.json` | 754 | sha256, generator, lab code hashes, versions, time written |
| `open_blend_parity.json` | 372,914 | synthetic plant, member runs, meter, six cases with the lab's expected days |
| `open_blend_chain.npz` | 260,416 | `starts`, `daylight`, `mid_elevation`, `<member>_power`, `<member>_clear` (1560 x 6, float64) |
| `open_blend_parity.manifest.json` | 1,709 | sha256 of both files, generator and lab code, versions, time written |

How each array was made (`numpy.random.default_rng(20261130)`, draws in a fixed order):
- Golden: sites 39.0 N 35.0 E 1000 m and -33.9, 18.4, 0 m (invented). k cycles 0, 0.2, 0.5, 0.8, 1.0, 1.15;
  ghi = k x lab clear-sky hour mean, dni = clear DNI mean x k^1.5, dhi by closure + 5; temperature
  15 + 23 sin(2 pi h/24 + random phase); wind uniform 0-12. `special_hours` names the rows of `neutral_2026-06-21`
  with a null ghi, dni, dhi, temperature or wind, the closure clamp and the twilight hour. Solar instants, sites,
  altitudes: random; temperature -20, 12, 40 by group. Values: lab `physical` chain, checked equal to `ft.chain`.
- Parity: truth k = clip(0.72 + 0.42 AR(1, 0.95), 0.03, 1.12); temperature 2 + 0.15 day + 6 sin(local hour) +
  AR noise; wind 4 + 2.5 AR. Members: k x 1.05 / 0.97 / 1.00 / 1.10 + N(0, 0.05), temperature +1 / -1 / +1 / -1,
  same recipe and rounding. Meter: `ft.chain` on the truth x 0.88, capped hourly mean, x (1 + N(0, 0.03)).
- Expected: the lab "open" pipeline per case and target day (`fx_common.lab_days`: `ft.chain`, `fin.level_members`,
  `fin.issue`, meter of days up to D-2), with one change named in `lab_variant`: the E6 grid table in float64
  (the lab's is float32; the unmodified lab differs by 8.3e-8 relative in levels and 8.2e-6 MW in hours).

Reading the formats:
- `meter_until` is exclusive: a meter hour is held when start + 1 h <= `meter_until`. The outage removes hour starts
  07:00-10:00Z on 2026-02-12; 2026-02-20 to 22 have no meter at all.
- The npz holds each member's chain on every hour its `members` block has data. A member missing from a case's
  `target_members` has no run on that day: drop or blank those rows for that case.
- Night hours are `source` "blend" with 0.0 (the hard blend). `too_few_members` and `short_meter_history` carry
  `blend_mwh` null and `analog_history_hours` 0; only `issued` and `missing_hours` carry hours.
- Branch not reached here: low sun with 100 or more history rows (about one low-sun hour a day; the real-plant gate
  covers it). Plateau hours in the meter: 10.

Regenerate (lab venv, one process at a time, about 25 s; data files come out byte-identical, manifests differ in
`written_at`): in `.dev/forecast-accuracy/lab/FT/fixtures`, run `..\..\..\.venv\Scripts\python.exe
ft9_chain_golden.py`, then `ft9_parity_fixture.py`. The real-plant gate is `ft10_method_parity.py` there.
