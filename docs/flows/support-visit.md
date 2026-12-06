# Open a read-only support visit

The platform administrator can look at one workspace for 30 minutes. The operator's console records
the reason, the data accessed and how the visit ended.

## Entry points

- The workspace console opens a visit with `POST /admin/workspaces/<id>/open/`.
- `GET /api/session/` projects the current visit and `POST /api/session/support/end/` leaves it.
- The console's Support visits record can be filtered by workspace.

## Sequence

```mermaid
sequenceDiagram
    actor A as Platform administrator
    participant C as Console
    participant D as PostgreSQL
    participant W as Workspace API
    A->>C: Start support visit with a reason
    opt confirmation due
        A->>C: Confirm with passkey or bridge code
    end
    C->>D: Lock account, close any previous visit and record entry
    C-->>A: 303 to the workspace
    A->>W: Read with session tag and visit ID
    W->>D: Check access and record first successful read
    W-->>A: Workspace administrator data
    A->>W: Leave
    W->>D: Close the matching visit once
    W-->>A: 204
```

## Data

- `accounts_supportvisit` stores the administrator, workspace ID and name, reason, session tag
  digest, start, deadline and closing. `accounts_supportread` records the first successful GET
  for each screen and site. Plants include technical details and forecast email status and the last
  delivery. Forecast and Comparison retain their administrator visibility. Actual production and
  source details share the Production record. Outages and candidates share the Outages record.
  Location change requests and Forecast email each have a site record. Inbox and request details,
  Members and invitations, and Recycle bin each have a workspace record.
- Forecast email includes settings, recipient addresses and placements, and recorded delivery
  history. When recipients are visible, each row shows the effective placement and prefixes the
  stored choice when it is Default or differs. History shows the recorded placements and wraps long
  addresses in the recipients column.
- Disabled checkboxes and radio buttons in read-only forms have high-contrast outlines and distinct
  checked marks.
- Member actions, personal pending-request markers, unread markers and review fingerprints are
  suppressed. The personal inbox filter is absent and its API answer is empty.
- PostgreSQL permits one open visit per account and one closing per visit. Both records are retained
  for at least 365 days. Workspace and site IDs survive deletion of those objects.
- Security lines `support_entered`, `support_read` and `support_closed` carry IDs. A closing triggered
  by a request carries its client address. Entry alerts the operator after the transaction commits.
- Comparison includes modeled costs and savings when the plan supports them. Its JSON answer
  omits the submitted plan version label.

## Authorization

Entry checks the console's one-hour proof before it looks up the workspace. When the five-minute
confirmation is due, pressing **Start support visit** opens the passkey prompt and submits that
form after success. Closing the prompt preserves the reason and returns focus to the button.
The entry rechecks the live passkey confirmation under the account locks. During the bootstrap
bridge, the form sends the reason and authenticator code together and checks the code under the
account locks. The visit opens in its own transaction. Reopening the same visit returns to its
original deadline.
A visit requires both headers, the original session, current platform authority and a matching
workspace. The route table explicitly opens each visit read. Writes, downloads, saved-figure days
and the standalone region plant list are closed. Without the visit header, tenant access requires
an active membership.
The bound document opens Plants, plant sections, Members, Inbox and Recycle bin. Account,
foreign workspace paths and unknown paths return to Plants before their screens mount.
A new document outside the visited workspace opens without the visit, and reopening the workspace's address resumes it.

## Failure paths

- Entry without the console proof answers 403 with the confirmation page and returns to the
  console workspace after confirmation. Invalid entry fields answer 400 on the workspace page.
- A passkey entry without fresh confirmation answers 400 with the reason kept and no visit opened.
- Closed routes answer `permission_denied`. Expired or mismatched visits answer `support_ended`.
  Before returning a read, the API locks the account and visit and checks the live authority.
- A GET whose read record cannot be saved answers 500. Refused requests and HEAD write no read row.
- Leave is idempotent. Replacement, sign-out, loss of authority and expiry end access. An expired
  visit records its deadline as the closing time. A former operator who later joins can use their
  member role without the visit header. The old visit header returns `support_ended` and closes a
  still-live visit as `revoked`.

## Rules and invariants

Opening and reading send no customer messages, create no membership and mark no outcomes seen.
The visit document stops its visit in the session store, which outlives the screens: on
Leave before its post, at the deadline, on a `support_ended` answer and on a session read without
its visit. Stopping clears the query cache through the client's owner, unmounts the screens and is
final for the document; a later session read naming the visit changes nothing. From then on, and
from the deadline even before its timer runs, the document sends no workspace request, a pending
next page or retry included; such a request settles as a `support_ended` refusal. After Leave the
strip stays until the console loads; a failed post shows its error by Leave, which can be sent
again. Every other end replaces the strip with the ended notice. Browser history clears the figures before it restores the page. The
document keeps no workspace data in device storage.

## Tests

`tests/test_support_entry.py`, `tests/test_support_access.py`, `tests/test_support_refusals.py`,
`tests/test_support_figures.py`, `tests/test_support_records.py`, `tests/test_support_screens.py`,
`tests/test_workspace_answers_unchanged.py` and the support cases in `tests/test_route_policy.py`
cover entry, access, audit, figures and PostgreSQL constraints.
`web/tests/support-visit.spec.ts`, `web/production-tests/saved-pages.spec.ts` and
`web/integration/support-visit.spec.ts` cover the app, device and console workflow.
