# Manage the platform administrator's passkeys

The platform administrator manages passkeys in the console. An account bootstrapped with an
authenticator code can still sign in and confirm changes while it sets up its first passkey.
After activation, the passkey provides the proof for sign-in, console changes and support entry.

## Entry points

- `GET /admin/passkeys/` lists the account's keys with their names, added dates and last use.
- `GET /admin/passkeys/new/` asks for confirmation within 300 seconds before issuing
  registration options. A blank name uses **Passkey** followed by the account's key count plus one.
- `POST /admin/passkeys/new/` verifies registration and returns assertion options for the staged key.
  `POST /admin/passkeys/new/verify/` verifies its use and redirects to the list with **Passkey added**.
- `GET|POST /admin/passkeys/<id>/removal/` removes an owned key while another key remains. It
  checks the hourly console proof itself instead of the console's generic confirmation guard.
  Without a recent confirmation by another key, the page shows **Confirm with a passkey you're
  keeping.** and **Remove passkey** opens the passkey prompt first, then submits; a refusal shows
  the page again with that text as an alert.
- **Manage passkeys** on the platform Account screen links to the console. Password, address, linked
  accounts and device settings stay in the app.

## Sequence

1. The console issues a discoverable registration with required device user verification. The
   app's public origin fixes the exact origin, including its port, and the host fixes the RP ID.
   The server checks the challenge, origin, RP ID and user verification before staging the public
   credential in the session.
2. The operator chooses **Use passkey** and verifies with that same credential. Assertion options
   allow only the staged credential and require user verification. Each challenge is tied to its
   route and expires after 300 seconds. An answer consumes the challenge even when the
   original confirmation has expired.
3. Under the account locks, activation stores the passkey. For the first key, it deletes the
   TOTP row and any bridge recovery-code row. Activation ends the other sessions and previous
   confirmations and queues one passkey-added notice. The verified use records a real MFA
   confirmation in the enrolling session and rotates its session key.
4. Removal rechecks ownership, the remaining key count and the newest passkey confirmation under
   the same locks. The confirmation must name a live key that will stay. Removal ends other
   sessions and confirmations and queues one passkey-removed notice. The current session retains
   its hourly console proof from the kept key.

## Authority and failure paths

- Django's console gate admits active staff superusers with live MFA evidence. Customers manage
  their own keys in Account. Staff-only accounts and customers cannot reach the operator routes.
- Sign-in proof opens the console for one hour. Unsafe console operations require a distinct
  confirmation inside 300 seconds. `security.has_passkey_evidence(request, within=...)` matches
  an active user's `mfa` record to its live `webauthn` row and applies the caller's proof window.
  For changes, pass `CONFIRMATION`, which only counts reauthentication.
- An expired or spent challenge returns 409. Invalid registration or assertion returns 400; so do
  malformed JSON and a registration sent where a new key's use is expected.
  Dismissing the device prompt sends no answer. A device that already holds a key for the account
  is named as the reason. A browser without passkeys is told so when the page opens. If a passkey
  answer is lost, `admin-passkeys.js` opens the form's return page by GET, so a refused change is
  never sent again; a lost activation answer opens the list, which shows whether the key was added. A refusal before activation leaves the bridge
  usable. Removing the only key is refused. An ID outside the account returns 404.
- Activation and removal are atomic with session revocation and notice intent. Audit records for
  factor changes leave on commit. Refused assertions reaching the ceremony write one
  `mfa_failed` at sign-in, the second-factor step or verification of a new key, or
  `reauthentication_failed` at confirmation.

## Recovery

Add a second key on another device and confirm that it can sign in and authorize a console change
with the first device offline. If one is lost, use the kept key to confirm removal of the lost
key, then add a replacement. If all keys are lost, use the host's
[`reset_mfa` and `bootstrap_admin`](platform-admin-bootstrap.md) commands, sign in through the
authenticator code bridge and add a passkey. The same host procedure restores code sign-in before
rolling back to a release that refuses platform passkeys.

## Tests

- `tests/test_operator_passkeys.py` covers verification, origin and RP, one-use challenges,
  role boundaries, the bridge switch, notices, rollback, concurrent removal and support entry.
- `tests/e2e/test_operator_passkeys_spec.py` and `web/integration/operator-passkeys.spec.ts` exercise
  the console with a Chromium virtual authenticator and the production content security policy.
- `web/tests/admin-passkeys.spec.ts` covers a lost answer, an unsupported browser and an
  already registered device in `admin-passkeys.js`.
- `web/tests/account-security.spec.ts` checks the Account link in English and Turkish.
