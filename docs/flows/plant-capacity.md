# Plant capacity over time

A plant has one list of dated panel capacities in MWp and grid export limits in MW. The declaration records the first list. Both values are required and must be positive and finite. The first day defaults to today in the plant’s time zone. Approval keeps the existing list and checks it against the list shown during review.

Each saved list is an immutable revision. On any plant-local day, the row with the latest start on or before that day supplies both values. The plant API returns the rows newest first and identifies the current, planned and past rows. Days before the first row have no capacity.

## Edit one row

A workspace administrator posts `add`, `correct` or `delete` to `/api/tenants/{tenant}/regions/{region}/plants/{plant}/capacity/`. Every operation includes the list `revision` that the administrator saw. Corrections and deletions identify the row by `entry`. Additions and corrections provide `first_day`, `dc_capacity_mw` and `export_limit_mw`.

The save compares the referenced row with the latest revision under the workspace, region and plant locks. A change to a different row is preserved. An identical retry returns the current list with no new revision. An intervening edit to the same row returns `409 capacity_entry_changed` with the current plant. Duplicate start days, equal neighboring values, a first row after today and deleting the only current row are refused. Deleting a row between two equal rows keeps the earlier of those neighbors.

Workspace members can read the list. A suspended plant refuses saves. The platform console shows the list. Before first approval, Edit plant requires the earliest row?s date and shows later rows below it. Add plant defaults an empty date to plant-local today and accepts an earlier date. Technical details remain a separate revision. The `configure_plant` command takes capacity when it creates the plant.

## Use the values in force

- A live forecast pins the newest list recorded by its slot. Retrospective requests pin the list shown at request time, and recorded replay reads the issued revision. The history starts on the later of the first capacity day and the facts history start.
- The background forecast uses the list available at snapshot collection. New payloads read day-specific capacity. Existing payloads and their saved scenarios stay as issued.
- An outage records the panel capacity in force at its local start. A start before the first row uses that first row. Scenarios scale a reported available panel capacity against its recorded denominator. The production preview checks each hour against the applicable row.
- A save records one capacity event and supersedes open calibration runs. A change within processed outage history queues a recheck bounded by the scan?s history limit. The scan can rewind to the start of a stop or baseline that overlaps the changed day. A planned step needs no recheck. The save performs no weather or meter collection.

The cutover checks existing values before adding tables. A submission awaiting approval must agree with the capacity in force on the cutover day. It copies each facts revision into a capacity revision, links issued work by its original facts revision and preserves the panel value used in each outage declaration.
