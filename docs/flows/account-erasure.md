# Erase an account by anonymization

A host operator handles an erasure request by running `pyracast erase_account --account ID`. Without `--execute` the command is a dry run: it does the whole erasure in a transaction that is rolled back and prints what would change. With `--execute` it anonymizes the account in place: credentials, second factors, sessions, provider identities, addresses, memberships and preferences go, as do the invitations, mail, authentication cache entries, pending flows and reminder recipient entries that name its addresses. History that points at the account (audit events, plant events, ledgers, change requests, outage reviews) keeps pointing at the anonymized row. No HTTP endpoint or screen starts it; the privacy notice (`web/src/features/public-site/legal-copy.ts`) tells people to request it by mail.

## Entry points

- `pyracast erase_account --account ID [--execute]`: `pyracast.accounts.management.commands.erase_account` `Command.handle`, through the `pyracast` script (`pyracast.cli` `main`). Actor: operator in the `api` container (`docs/DEPLOYMENT.md`, which also asks for a backup before `--execute`).
- Operation: `pyracast.erasure.erase_account` -> `_erase`; the result is an `Erasure` (changed rows by model label, `already_erased`, `platform_administrator`, `staff`, `addresses_left_out`). `pyracast.erasure.is_erased` and `anonymized` define an erased account.
- Retention of what erasure leaves: the sweeps of `pyracast.retention.RETENTION` (flow `dispatcher-cycle`).

## Sequence

```mermaid
sequenceDiagram
    actor O as Operator
    participant C as erase_account
    participant D as PostgreSQL
    participant L as Security log
    O->>C: "--account ID, optional --execute"
    C->>D: "read the account; already erased: report, stop"
    C->>D: "refuse if it administers a workspace (no lock yet)"
    C->>D: "BEGIN, OPERATOR_LOCK, lock_account"
    C->>D: "re-read: erased, erased-<id> taken, last platform administrator"
    C->>D: "collect the address set, leave out addresses held verified elsewhere"
    C->>D: "lock workspaces, refuse an administrator again, lock their regions"
    C->>D: "read verified holders, lock and delete affected reminder rows and ties, advance revisions, then lock and delete delivery recipient rows"
    C->>D: "lock and delete mail, then invitations; delete cache entries"
    C->>D: "delete sessions holding the account or its flows, then identity rows"
    C->>D: "anonymize auth_user, unusable password"
    alt dry run
        C->>D: "ROLLBACK"
        C-->>O: "would change: counts, addresses left out, nothing changed"
    else --execute
        C->>D: "COMMIT"
        C->>L: "account_erased target_id"
        C-->>O: "erased: counts, addresses left out"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| `auth_user` | R/W | Locked; set to `username` `erased-<id>`, empty `email`, `first_name`, `last_name`, inactive, not staff or superuser, `last_login` null, unusable password. The row stays |
| `plants_plantmethodfacts` | — | Fact revisions retain their historical actor reference to the anonymized account. |
| `method_forecasts_retrospectiverequest` | — | Past-day calculation requests retain their historical actor reference to the anonymized account. |
| `plants_publishedseries` | — | Forecast publication records retain their historical actor reference to the anonymized account. |
| `plants_plantproductionplan`, `plants_plantproductionplanhour` | — | Production plans and hourly cost records retain their historical actor references to the anonymized account. |
| `account_emailaddress`, `socialaccount_socialaccount`, `mfa_authenticator`, `usersessions_usersession`, `accounts_membership`, `accounts_userlanguagepreference`, `auth_user_groups`, `auth_user_user_permissions` | D | Every row of the account |
| `django_session` | D | Sessions of the account's device rows, and unexpired sessions without a device row that are signed in as the account, hold its pending process or one of its addresses, or hold a pending provider sign-up under its first and last name (in that order) that names no other account |
| `notifications_outboundmail` | D | Mail whose `recipient`, `from_email`, `to_email` or `deleted_email` equals one of the addresses, and mail of the invitations below |
| `accounts_workspaceinvitation` | D | Invitations addressed to one of the addresses or accepted by the account, after their mail |
| `pyracast_authentication_cache` | D | Entries whose JSON value holds one of the addresses as an exact string |
| `notifications_reminderrecipient`, `notifications_reminderrecipienttie`, `notifications_reminderschedule` | D, D, W | The [member removal rule](member-removal.md) deletes typed entries and ties, also entries elsewhere with the account's address keys; nothing is added. Each schedule that lost a row or tie advances once and is counted once under `notifications.ReminderSchedule` |
| `notifications_remindermemberrole` | D | The account's member choices go with its memberships (cascade) |
| `notifications_deliveryrecipient` | D | Recipient rows of past and open deliveries for the addresses; a row kept for an address another account holds verified keeps its `role` |
| `accounts_tenant`, `regions_region` | lock (`FOR NO KEY UPDATE`) | Never deleted or rekeyed, so a row that references one of them commits while the account is erased; a writer that locks the row itself (`FOR UPDATE`) waits. Workspaces of the account's memberships and of the regions its reminder entries, ties or delivery recipients lead to; after the workspaces and before any schedule, every region of the membership workspaces (trashed ones too) and the regions those rows lead to, in primary-key order without the key (another region of a workspace locked only for such a row stays unlocked), so erasure and a purge each take a region before a schedule |

## Authorization

- No application authorization: the trust boundary is shell access to the host or container, as for `bootstrap_admin` (flow `platform-admin-bootstrap`). There is no operator identity.
- Refusals protect the platform and the workspaces: an account that administers a workspace (checked before any lock and again under the workspace locks), the last active platform administrator (checked under `OPERATOR_LOCK`, which the commands that grant the platform role also take), and an account whose `erased-<id>` username another account holds.
- An erased account cannot sign in: it is inactive, has no address, provider identity or usable password, and a later sign-up or provider sign-in with one of its addresses never reaches it.

## Failure paths

| Condition | Result |
| --- | --- |
| Unknown account id | `CommandError` "Account <id> does not exist." |
| Account already erased | "Account <id> is already erased. Nothing was changed."; exit 0 |
| Account administers a workspace | `CommandError` naming the workspaces: assign another administrator or purge each workspace first |
| Last active platform administrator | `CommandError`: create another one with `bootstrap_admin` first |
| Another account holds `erased-<id>` | `CommandError`: rename that account first |
| Lock timeout or deadlock | `CommandError` "...changed nothing. Run it again." |
| Any other database error | Raised unchanged; the transaction rolls back |

## Rules and invariants

- Mail, invitations, sessions and authentication cache use the account's current addresses, the addresses tied to its reminder entries, and the whole addresses followed through `email_changed` and `email_deleted` outbox mail. This discovery uses Unicode lower case (`str.lower`, SQL `lower(... COLLATE pg_unicode_fast)`) and stops at an address another account holds verified. The report counts those addresses as `addresses_left_out`.
- Forecast candidate keys come from the stored `User.email` and `EmailAddress` spellings, the keys of reminder rows tied to the account's memberships, and the original addresses in the outbox rows that discovery follows. `notifications.recipients.recipient_key` folds only ASCII `A`–`Z`. Only the recipient read after the region locks determines which forecast keys another account holds verified and keeps their delivery rows.
- Left to a later change (address history): an earlier address of the person that no row ties to them and that discovery does not reach can stay on a list; an unverified address on the account, or the key of a row tied to the account through an address it gave up, is a forecast key and can take the same address typed by another workspace or plant off its list.
- Reminder schedules follow the [member removal rule](member-removal.md): erasure only deletes rows and ties, decided by the holder read taken under the region locks, writes no choice and never hides a schedule. The remaining recipients are placed by the ordinary rule, with the consequences that page names. Erasure records the account event.
- Concurrency: lock `OPERATOR_LOCK`, the account (`accounts.processes.lock_account`, `FOR NO KEY UPDATE`), workspaces, then their affected regions (`FOR NO KEY UPDATE`). Lock affected reminder entries and ties, delete them and advance schedule revisions, then lock delivery recipient rows. Mail locks precede invitation locks in the mail worker's order. Deletes of reminder and delivery recipient rows use locked ids. Mail and invitation deletes recheck verified holders, and sessions read the held set just before matching. An invitation whose mail was queued after the mail lock stays, as do rows committed outside the locked regions after discovery. The anonymizing update takes the account's full lock because the username has a unique index.
- Mail, invitations, sessions and cache entries of an address left out by their rule age out by retention or expiry. Reminder entries and delivery recipients held under the forecast rule have no retention period.
- The report lists only tables with changed rows; both runs print the count of addresses left out, and the dry run also says when the account has platform or staff access. Erasure keeps the platform flags: the inactive account without password, session, address or factor holds no access, and its past acts stay shown to customers as Pyracast support. A dry run briefly takes the same locks.
- `account_erased` (detail `target_id` only) is written when the erasure commits; a dry run writes none. Security log lines already written keep the account id, client IP and keyed address hash until their own expiry.
- The retention sweeps never select an erased account: the abandoned sign-up sweep takes only active accounts.

## Tests

- `tests/test_account_erasure.py`: every relation to an account erased or kept for a stated reason; no personal data left and history kept; dry run; exact-address mail and cache matches; earlier addresses followed; addresses held verified elsewhere kept, unverified claims ignored; tie removal; rows committed while erasure waits kept; an audit entry on a held region recorded while its actor is erased; an administrator assignment and a reminder change that wait for the erasure holding their workspace and are then refused; pending sign-up matched by ordered names; one case rule beyond ASCII; only changed tables reported; administrator, last platform administrator and taken username refusals; lock conflicts change nothing; repeated and concurrent erasures; retention leaves erased accounts alone; console and API show kept history under the anonymized name; command output and refusals.
- `tests/test_reminder_addressing_departure.py`: only deletions, kept visibility and revisions, including another workspace, and races with confirmation, purge and save.
- Gaps: no test runs the command in the production container.
