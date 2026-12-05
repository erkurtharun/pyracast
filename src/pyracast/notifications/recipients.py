import hashlib
import json
import string
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from email import policy
from email.parser import BytesParser

from django.core.mail import EmailMessage
from django.db import connection
from django.db.models import Case, F, QuerySet, Value, When

from pyracast.accounts.addresses import is_plain
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.mail.policy import wire_policy
from pyracast.notifications.addressing import Candidate, members_choice, roles
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    NotificationDeliveryStatus,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.regions.models import Region

OPEN_DELIVERIES = (
    NotificationDeliveryStatus.PENDING,
    NotificationDeliveryStatus.RETRY,
    NotificationDeliveryStatus.SENDING,
    NotificationDeliveryStatus.UNCERTAIN,
)


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def recipient_key(address: str) -> str:
    """The identity of an address: its exact text with only `A`-`Z` lower-cased."""
    return address.translate(_ASCII_LOWER)


@dataclass(frozen=True)
class Explicit:
    """An address the administrator entered, eligible while untied or while any tie is active."""

    address: str
    ties: frozenset[int]


@dataclass(frozen=True)
class Person:
    membership: int
    administrator: bool
    active: bool
    primary: str
    verified: frozenset[str]


@dataclass(frozen=True)
class Member:
    """A verified primary address of active members, in the lowest membership's spelling."""

    address: str
    memberships: tuple[int, ...]
    administrator: bool


@dataclass(frozen=True)
class Workspace:
    """`holds_non_plain`: a person of the read, active or not, holds a primary or verified
    address that is not plain, so a list that reads these people is not sent."""

    active: frozenset[int]
    _members: Mapping[str, Member]
    _holders: Mapping[str, frozenset[int]]
    holds_non_plain: bool = False

    @property
    def members(self) -> tuple[Member, ...]:
        return tuple(self._members.values())

    @property
    def addresses(self) -> tuple[str, ...]:
        return tuple(member.address for member in self._members.values())

    def member(self, address: str) -> Member | None:
        return self._members.get(recipient_key(address))

    def memberships(self, address: str) -> frozenset[int]:
        found = self.member(address)
        return frozenset(found.memberships) if found else frozenset()

    def are_members(self, address: str, memberships: Collection[int]) -> bool:
        """Whether these are exactly the members of the address in this read of people."""
        return self.memberships(address) == frozenset(memberships)

    def holders(self, address: str) -> frozenset[int]:
        """The memberships, active or not, holding the address verified or as primary."""
        return self._holders.get(recipient_key(address), frozenset())


NO_MEMBERS = Workspace(frozenset(), {}, {})


def workspace(tenant_id: int) -> Workspace:
    return workspaces([tenant_id])[tenant_id]


def workspaces(tenant_ids: Iterable[int]) -> dict[int, Workspace]:
    """One statement: an address confirmation locks the account, not the workspace callers hold."""
    ids = set(tenant_ids)
    rows = Membership.objects.filter(tenant_id__in=ids)
    people: dict[int, dict[int, Person]] = {pk: {} for pk in ids}
    for tenant_id, pk, role, active, primary, address, verified in rows.order_by(
        "pk", "user__emailaddress__pk"
    ).values_list(
        "tenant_id",
        "pk",
        "role",
        "user__is_active",
        "user__email",
        "user__emailaddress__email",
        "user__emailaddress__verified",
    ):
        known = people[tenant_id].get(pk) or Person(
            pk, role == WorkspaceRole.ADMIN, active, primary, frozenset()
        )
        if verified:
            known = replace(known, verified=known.verified | {address})
        people[tenant_id][pk] = known
    return {tenant_id: _workspace(list(found.values())) for tenant_id, found in people.items()}


def _workspace(people: Sequence[Person]) -> Workspace:
    grouped: dict[str, list[Person]] = {}
    holders: dict[str, set[int]] = defaultdict(set)
    for person in people:
        key = recipient_key(person.primary)
        if person.active and key in {recipient_key(address) for address in person.verified}:
            grouped.setdefault(key, []).append(person)
        for address in (person.primary, *person.verified):
            if address.strip():
                holders[recipient_key(address)].add(person.membership)
    return Workspace(
        frozenset(person.membership for person in people if person.active),
        {
            key: Member(
                found[0].primary,
                tuple(person.membership for person in found),
                any(person.administrator for person in found),
            )
            for key, found in grouped.items()
        },
        {key: frozenset(found) for key, found in holders.items()},
        not all(
            is_plain(address)
            for person in people
            for address in (person.primary, *person.verified)
            if address.strip()
        ),
    )


def grouped_recipients(
    rows: Iterable[tuple[int, int, str, int | None]],
) -> dict[int, list[Explicit]]:
    """Rows of (schedule id, recipient id, address, tied membership id or None), one per tie."""
    found: dict[int, tuple[int, str, set[int]]] = {}
    for schedule_id, pk, address, membership_id in rows:
        ties = found.setdefault(pk, (schedule_id, address, set()))[2]
        if membership_id is not None:
            ties.add(membership_id)
    grouped: dict[int, list[Explicit]] = defaultdict(list)
    for schedule_id, address, ties in found.values():
        grouped[schedule_id].append(Explicit(address, frozenset(ties)))
    return grouped


def explicit_recipients(schedule_ids: Iterable[int | None]) -> dict[int, list[Explicit]]:
    return grouped_recipients(
        ReminderRecipient.objects.filter(schedule_id__in=[pk for pk in schedule_ids if pk])
        .order_by("pk")
        .values_list("schedule_id", "pk", "address", "ties__membership_id")
    )


def needs_members(include_workspace_members: bool, explicit: Sequence[Explicit]) -> bool:
    return include_workspace_members or any(row.ties for row in explicit)


def effective(
    include_workspace_members: bool, explicit: Sequence[Explicit], members: Workspace
) -> list[str]:
    addresses: dict[str, str] = {}
    for row in explicit:
        if not row.ties or members.active & row.ties:
            addresses.setdefault(recipient_key(row.address), row.address)
    if include_workspace_members:
        for address in members.addresses:
            addresses.setdefault(recipient_key(address), address)
    return list(addresses.values())


@dataclass(frozen=True)
class Resolved:
    """A schedule's typed rows, the workspace read with them and the addresses they permit."""

    explicit: list[Explicit]
    members: Workspace
    addresses: list[str]


def reads_people(
    include_workspace_members: bool, hide_recipients: bool, explicit: Sequence[Explicit]
) -> bool:
    """Whether the list depends on the workspace's people: for its members or for placement."""
    return needs_members(include_workspace_members, explicit) or not hide_recipients


def resolve(schedule: ReminderSchedule) -> Resolved:
    """`members` is `NO_MEMBERS` for a list that does not read people."""
    explicit = explicit_recipients([schedule.pk]).get(schedule.pk or 0, [])
    include = schedule.include_workspace_members
    members = (
        workspace(schedule.region.tenant_id)
        if reads_people(include, schedule.hide_recipients, explicit)
        else NO_MEMBERS
    )
    return Resolved(explicit, members, effective(include, explicit, members))


def effective_recipients(schedule: ReminderSchedule) -> list[str]:
    return resolve(schedule).addresses


@dataclass(frozen=True)
class TypedChoice:
    """`members` are the address's members when its To or Cc was chosen."""

    role: str
    members: frozenset[int] = frozenset()


NO_CHOICE = TypedChoice("")
HIDDEN = TypedChoice(RecipientRole.BCC)


@dataclass(frozen=True)
class Choices:
    _typed: Mapping[str, TypedChoice]
    _chosen: Mapping[int, RecipientRole]
    _hidden_ties: frozenset[int] = frozenset()

    def typed(self, address: str) -> TypedChoice | None:
        return self._typed.get(recipient_key(address))

    def of(self, member: Member) -> RecipientRole | None:
        return members_choice(self._chosen[pk] for pk in member.memberships if pk in self._chosen)

    def hides(self, member: Member) -> bool:
        """Whether one of the members is tied to a typed row whose choice is Hidden."""
        return not self._hidden_ties.isdisjoint(member.memberships)


TypedRow = tuple[str, TypedChoice, frozenset[int]]


def choices(typed: Iterable[TypedRow], chosen: Mapping[int, RecipientRole]) -> Choices:
    """A schedule holds one typed row per key."""
    rows = list(typed)
    return Choices(
        {recipient_key(address): choice for address, choice, _ in rows if choice.role},
        chosen,
        frozenset(
            pk for _, choice, ties in rows if choice.role == RecipientRole.BCC for pk in ties
        ),
    )


def typed_choices(schedule: ReminderSchedule) -> list[TypedRow]:
    """Each typed row's address, choice and ties, in one statement."""
    found: dict[int, tuple[str, TypedChoice, set[int]]] = {}
    for pk, address, role, members, tie in (
        ReminderRecipient.objects.filter(schedule_id=schedule.pk)
        .order_by("pk")
        .values_list("pk", "address", "role", "role_members", "ties__membership_id")
    ):
        row = found.setdefault(pk, (address, TypedChoice(role, frozenset(members)), set()))
        if tie is not None:
            row[2].add(tie)
    return [(address, choice, frozenset(ties)) for address, choice, ties in found.values()]


def member_choices(schedule: ReminderSchedule) -> dict[int, RecipientRole]:
    chosen = ReminderMemberRole.objects.filter(schedule_id=schedule.pk)
    return {pk: RecipientRole(role) for pk, role in chosen.values_list("membership_id", "role")}


def stored_choices(schedule: ReminderSchedule) -> Choices:
    return choices(typed_choices(schedule), member_choices(schedule))


def candidates(addresses: Sequence[str], members: Workspace, choices: Choices) -> list[Candidate]:
    found = []
    for address in addresses:
        member, typed = members.member(address), choices.typed(address)
        found.append(
            Candidate(
                address,
                member=member is not None,
                administrator=member is not None and member.administrator,
                chosen=choices.of(member) if member else None,
                typed=RecipientRole(typed.role) if typed else None,
                counts=typed is None or members.are_members(address, typed.members),
                tied_hidden=member is not None and choices.hides(member),
            )
        )
    return found


def placements(
    schedule: ReminderSchedule,
    members: Workspace,
    addresses: Sequence[str],
    read: Choices | None = None,
) -> list[RecipientRole]:
    """The header of each address of the list; a schedule sent hidden, or a read of people
    holding an address that is not plain, reads no choice and hides every address."""
    hidden = schedule.hide_recipients or members.holds_non_plain
    found = (
        [Candidate(address) for address in addresses]
        if hidden
        else candidates(addresses, members, stored_choices(schedule) if read is None else read)
    )
    return roles(
        found,
        hide_recipients=hidden,
        include_workspace_members=schedule.include_workspace_members,
    )


Headers = tuple[list[str], list[str], list[str]]


def headers(addresses: Sequence[str], placed: Sequence[RecipientRole]) -> Headers:
    """`To`, `Cc` and `Bcc`, each key once in its address's text at its first placement."""
    found: dict[RecipientRole, list[str]] = {role: [] for role in RecipientRole}
    keys: set[str] = set()
    for address, role in zip(addresses, placed, strict=True):
        if (key := recipient_key(address)) not in keys:
            keys.add(key)
            found[role].append(address)
    return found[RecipientRole.TO], found[RecipientRole.CC], found[RecipientRole.BCC]


def disclosure_digest(
    schedule: ReminderSchedule,
    members: Workspace,
    addresses: Sequence[str],
    read: Choices | None = None,
) -> str:
    """A digest of the mode and the exact `To` and `Cc` lists the configuration places."""
    to, cc, _ = headers(addresses, placements(schedule, members, addresses, read))
    shown = {"hidden": schedule.hide_recipients, "to": to, "cc": cc}
    canonical = json.dumps(shown, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _lists(raw: bytes) -> tuple[list[str] | None, ...]:
    """Each header's addr-specs, `[]` when absent, `None` when repeated, empty or defective."""
    parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    found: list[list[str] | None] = []
    for name in ("To", "Cc", "Bcc"):
        values = parsed.get_all(name) or []
        if not values:
            found.append([])
        elif len(values) > 1 or values[0].defects or not values[0].addresses:
            found.append(None)
        else:
            found.append([address.addr_spec for address in values[0].addresses])
    return tuple(found)


def serialized_headers(message: EmailMessage) -> dict[str, tuple[list[str] | None, ...]]:
    """`To`, `Cc` and `Bcc` read back from the bytes each transport writes: SMTP under either
    body type, and Gmail, which also writes the hidden list into the message."""
    seven_bit = message.message(policy=wire_policy(eight_bit=False))
    eight_bit = message.message(policy=wire_policy(eight_bit=True))
    found = {"smtp 7bit": _lists(seven_bit.as_bytes()), "smtp 8bit": _lists(eight_bit.as_bytes())}
    if message.bcc:
        eight_bit["Bcc"] = ", ".join(message.bcc)
    found["gmail"] = _lists(eight_bit.as_bytes())
    return found


def carries_exactly(message: EmailMessage, placed: Headers) -> bool:
    """Whether every address is plain and the envelope and every serialization carry exactly
    the placed `To`, `Cc` and `Bcc`, in order."""
    to, cc, bcc = placed
    if not all(is_plain(address) for address in (*to, *cc, *bcc)):
        return False
    if list(message.recipients()) != [*to, *cc, *bcc]:
        return False
    expected = {"smtp 7bit": (to, cc, []), "smtp 8bit": (to, cc, []), "gmail": (to, cc, bcc)}
    return serialized_headers(message) == expected


def planned_recipients(
    members: Workspace, stored: Sequence[Explicit], addresses: Sequence[str]
) -> list[Explicit]:
    """Each address keeps its ties and gains those of the members who hold it now, so an email
    change of its member never makes it an external address."""
    ties: dict[str, frozenset[int]] = defaultdict(frozenset)
    for row in stored:
        ties[recipient_key(row.address)] |= row.ties
    return [
        Explicit(address, ties.get(recipient_key(address), frozenset()) | members.holders(address))
        for address in addresses
    ]


def store_recipients(
    schedule: ReminderSchedule,
    stored: Sequence[Explicit],
    planned: Sequence[Explicit],
    *,
    roles: Sequence[TypedChoice],
    stored_roles: Sequence[TypedChoice],
) -> bool:
    """Rewrites the rows when they, their ties or their aligned choices differ; whether it did."""
    if list(stored) == list(planned) and list(roles) == list(stored_roles):
        return False
    ReminderRecipient.objects.filter(schedule=schedule).delete()
    rows = ReminderRecipient.objects.bulk_create(
        ReminderRecipient(
            schedule=schedule,
            address=row.address,
            key=recipient_key(row.address),
            role=choice.role,
            role_members=sorted(choice.members),
        )
        for row, choice in zip(planned, roles, strict=True)
    )
    ReminderRecipientTie.objects.bulk_create(
        ReminderRecipientTie(recipient=stored_row, membership_id=membership_id)
        for stored_row, row in zip(rows, planned, strict=True)
        for membership_id in sorted(row.ties)
    )
    return True


def store_member_choices(
    schedule: ReminderSchedule, choices: Mapping[int, RecipientRole | None]
) -> bool:
    """Stores or, for `None`, deletes each named membership's choice; whether any changed."""
    rows = ReminderMemberRole.objects.filter(schedule=schedule)
    stored = dict(rows.filter(membership_id__in=choices).values_list("membership_id", "role"))
    deleted = [pk for pk, role in choices.items() if role is None and pk in stored]
    changed = {pk: role for pk, role in choices.items() if role and stored.get(pk) != role}
    if deleted:
        rows.filter(membership_id__in=deleted).delete()
    ReminderMemberRole.objects.bulk_create(
        (
            ReminderMemberRole(schedule=schedule, membership_id=pk, role=role)
            for pk, role in changed.items()
        ),
        update_conflicts=True,
        unique_fields=("schedule", "membership"),
        update_fields=("role",),
    )
    return bool(deleted or changed)


def freeze_recipients(delivery: NotificationDelivery, addresses: Sequence[str]) -> None:
    DeliveryRecipient.objects.bulk_create(
        DeliveryRecipient(delivery=delivery, address=address, key=recipient_key(address))
        for address in addresses
    )


def narrow_recipients(delivery: NotificationDelivery, current: Sequence[str]) -> list[str]:
    """Deletes the candidate rows that are revoked or no longer current; rows never return."""
    keys = {recipient_key(address) for address in current}
    rows = list(DeliveryRecipient.objects.filter(delivery=delivery).order_by("pk"))
    kept = [row for row in rows if not row.revoked and row.key in keys]
    if excluded := [row.pk for row in rows if row not in kept]:
        DeliveryRecipient.objects.filter(pk__in=excluded).delete()
    return [row.address for row in kept]


def record_roles(
    delivery: NotificationDelivery, addresses: Sequence[str], placed: Sequence[RecipientRole]
) -> None:
    """Writes every remaining row's header of this attempt, so a retry keeps no earlier role."""
    keys = {
        role: [
            recipient_key(address)
            for address, given in zip(addresses, placed, strict=True)
            if given == role
        ]
        for role in (RecipientRole.TO, RecipientRole.CC)
    }
    DeliveryRecipient.objects.filter(delivery=delivery).update(
        role=Case(
            *(When(key__in=found, then=Value(role)) for role, found in keys.items() if found),
            default=Value(RecipientRole.BCC),
        )
    )


def _envelope(delivery: NotificationDelivery) -> list[DeliveryRecipient]:
    return [
        row
        for row in delivery.recipient_rows.all()
        if delivery.transmit_started_at is not None or not row.revoked
    ]


def delivery_addresses(delivery: NotificationDelivery) -> list[str]:
    """The envelope once the transmit marker is set, otherwise the rows not revoked."""
    return [row.address for row in _envelope(delivery)]


def delivery_recipient_count(delivery: NotificationDelivery) -> int:
    return len(_envelope(delivery))


def delivery_roles(delivery: NotificationDelivery) -> list[tuple[str, RecipientRole]] | None:
    """Only for a message that reached or may have reached anyone: a rejected one showed none."""
    if delivery.status not in (
        NotificationDeliveryStatus.SENT,
        NotificationDeliveryStatus.UNCERTAIN,
    ):
        return None
    return [(row.address, RecipientRole(row.role)) for row in _envelope(delivery)]


@dataclass(frozen=True)
class DepartureWorkspace:
    before: Workspace
    after: Workspace
    verified_keys: frozenset[str]


def _departure_people(
    tenant_ids: set[int], account_id: int, leaving: frozenset[int], keys: set[str]
) -> tuple[dict[int, DepartureWorkspace], set[str]]:
    people: dict[int, list[Person]] = {tenant_id: [] for tenant_id in tenant_ids}
    held: set[str] = set()
    # Confirmation locks only its account, so both sides of the decision need one snapshot.
    with connection.cursor() as cursor:
        cursor.execute(
            """WITH departure_people AS (
                SELECT m.tenant_id, m.id, m.role = %s, u.is_active, u.email,
                       ARRAY(SELECT e.email FROM account_emailaddress e
                             WHERE e.user_id = u.id AND e.verified)
                FROM accounts_membership m JOIN auth_user u ON u.id = m.user_id
                WHERE m.tenant_id = ANY(%s)
            )
            SELECT * FROM departure_people
            UNION ALL
            SELECT NULL, NULL, FALSE, FALSE, email, ARRAY[]::varchar[]
            FROM account_emailaddress
            WHERE verified AND user_id <> %s
              AND translate(email COLLATE "C", %s, %s) = ANY(%s)
            ORDER BY 2""",
            [
                WorkspaceRole.ADMIN,
                list(tenant_ids),
                account_id,
                string.ascii_uppercase,
                string.ascii_lowercase,
                list(keys),
            ],
        )
        for tenant_id, membership, administrator, active, primary, verified in cursor.fetchall():
            if tenant_id is None:
                held.add(recipient_key(primary))
            else:
                people[tenant_id].append(
                    Person(membership, administrator, active, primary, frozenset(verified))
                )

    workspaces = {}
    for tenant_id, before in people.items():
        after = [person for person in before if person.membership not in leaving]
        workspaces[tenant_id] = DepartureWorkspace(
            _workspace(before),
            _workspace(after),
            frozenset(recipient_key(address) for person in after for address in person.verified),
        )
    return workspaces, keys - held


@dataclass
class DepartureEdits:
    workspaces: dict[int, DepartureWorkspace]
    unheld_keys: set[str]
    removed: set[int] = field(default_factory=set)
    removed_ties: set[int] = field(default_factory=set)
    added_ties: list[ReminderRecipientTie] = field(default_factory=list)
    typed_choices: list[ReminderRecipient] = field(default_factory=list)
    member_roles: list[ReminderMemberRole] = field(default_factory=list)
    revised: set[int] = field(default_factory=set)

    def changed_recipients(self) -> QuerySet[ReminderRecipient]:
        return ReminderRecipient.objects.filter(
            pk__in=self.removed | {row.pk for row in self.typed_choices}
        )

    def changed_ties(self) -> QuerySet[ReminderRecipientTie]:
        return ReminderRecipientTie.objects.filter(pk__in=self.removed_ties)

    def apply(self) -> Counter[str]:
        changes: Counter[str] = Counter()
        changes.update(ReminderRecipient.objects.filter(pk__in=self.removed).delete()[1])
        changes.update(self.changed_ties().delete()[1])
        changes[ReminderRecipientTie._meta.label] += len(
            ReminderRecipientTie.objects.bulk_create(self.added_ties)
        )
        changes[ReminderRecipient._meta.label] += ReminderRecipient.objects.bulk_update(
            self.typed_choices, ["role_members"]
        )
        changes[ReminderMemberRole._meta.label] += len(
            ReminderMemberRole.objects.bulk_create(
                self.member_roles,
                update_conflicts=True,
                unique_fields=("schedule", "membership"),
                update_fields=("role",),
            )
        )
        changes[ReminderSchedule._meta.label] += ReminderSchedule.objects.filter(
            pk__in=self.revised
        ).update(revision=F("revision") + 1)
        return +changes


def _remaining_ties(
    row: ReminderRecipient,
    ties: frozenset[int],
    leaving: frozenset[int],
    people: DepartureWorkspace,
    unheld_keys: set[str],
    visible_memberships: set[int],
) -> frozenset[int] | None:
    if row.key in unheld_keys:
        return None
    remaining = ties - leaving
    if not ties or remaining:
        return remaining
    if ties.isdisjoint(people.before.active) or row.key not in people.verified_keys:
        return None
    (planned,) = planned_recipients(people.after, [], [row.address])
    if row.role != RecipientRole.BCC or planned.ties.isdisjoint(visible_memberships):
        return planned.ties
    safe_ties = planned.ties - visible_memberships
    return safe_ties if safe_ties & people.after.active else frozenset()


def _visible_keys(
    schedule: ReminderSchedule,
    people: Workspace,
    rows: list[TypedRow],
    chosen: Mapping[int, RecipientRole],
) -> set[str]:
    include = schedule.include_workspace_members
    addresses = effective(include, [Explicit(address, ties) for address, _, ties in rows], people)
    placed = roles(
        candidates(addresses, people, choices(rows, chosen)),
        hide_recipients=False,
        include_workspace_members=include,
    )
    return {
        recipient_key(address)
        for address, role in zip(addresses, placed, strict=True)
        if role != RecipientRole.BCC
    }


def _preserve_privacy(
    edits: DepartureEdits,
    schedule: ReminderSchedule,
    people: Workspace,
    leaving: frozenset[int],
    rows: Mapping[str, ReminderRecipient],
    newly_visible: set[str],
) -> None:
    for key in sorted(newly_visible):
        if memberships := people.memberships(key):
            edits.member_roles.extend(
                ReminderMemberRole(schedule=schedule, membership_id=pk, role=RecipientRole.BCC)
                for pk in sorted(memberships)
            )
        else:
            row = rows[key]
            # A departed membership cannot match this stored To or Cc again.
            row.role_members = sorted(leaving.union(row.role_members))
            edits.typed_choices.append(row)
        edits.revised.add(schedule.pk)


def _plan_schedule_departure(
    edits: DepartureEdits,
    schedule: ReminderSchedule,
    rows: Sequence[ReminderRecipient],
    leaving: frozenset[int],
) -> None:
    people = edits.workspaces[schedule.region.tenant_id]
    ties_by_row = {row.pk: {tie.membership_id: tie.pk for tie in row.ties.all()} for row in rows}
    before = [
        (
            row.address,
            TypedChoice(row.role, frozenset(row.role_members)),
            frozenset(ties_by_row[row.pk]),
        )
        for row in rows
    ]
    chosen = {} if schedule.hide_recipients else member_choices(schedule)
    visible = (
        set()
        if schedule.hide_recipients
        else _visible_keys(schedule, people.before, before, chosen)
    )
    visible_memberships = {pk for key in visible for pk in people.before.memberships(key)}
    after: list[TypedRow] = []
    for row, (_, choice, original) in zip(rows, before, strict=True):
        remaining = _remaining_ties(
            row, original, leaving, people, edits.unheld_keys, visible_memberships
        )
        if remaining is None:
            edits.removed.add(row.pk)
        else:
            after.append((row.address, choice, remaining))
            edits.removed_ties.update(ties_by_row[row.pk][pk] for pk in original - remaining)
            edits.added_ties.extend(
                ReminderRecipientTie(recipient=row, membership_id=pk)
                for pk in sorted(remaining - original)
            )
        if remaining != original:
            edits.revised.add(schedule.pk)
    if not schedule.hide_recipients and (
        schedule.pk in edits.revised or not people.before.active.isdisjoint(leaving)
    ):
        remaining_choices = {pk: role for pk, role in chosen.items() if pk not in leaving}
        newly_visible = _visible_keys(schedule, people.after, after, remaining_choices) - visible
        _preserve_privacy(
            edits, schedule, people.after, leaving, {row.key: row for row in rows}, newly_visible
        )


def plan_departure(
    account_id: int, leaving: frozenset[int], region_ids: Collection[int], keys: set[str]
) -> DepartureEdits:
    schedules = list(
        ReminderSchedule.objects.filter(region_id__in=region_ids)
        .select_related("region")
        .order_by("pk")
    )
    people, unheld = _departure_people(
        {schedule.region.tenant_id for schedule in schedules}, account_id, leaving, keys
    )
    edits = DepartureEdits(people, unheld)
    rows: dict[int, list[ReminderRecipient]] = defaultdict(list)
    for row in ReminderRecipient.objects.filter(schedule__in=schedules).prefetch_related("ties"):
        rows[row.schedule_id].append(row)
    for schedule in schedules:
        _plan_schedule_departure(edits, schedule, rows[schedule.pk], leaving)
    return edits


def remove_member_recipients(
    tenant_id: int, membership_id: int, account_id: int, emails: set[str]
) -> None:
    regions = list(
        Region.objects.select_for_update()
        .filter(tenant_id=tenant_id)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    keys = {key for address in emails if (key := recipient_key(address))}
    keys.update(
        ReminderRecipient.objects.filter(
            schedule__region_id__in=regions, ties__membership_id=membership_id
        ).values_list("key", flat=True)
    )
    edits = plan_departure(account_id, frozenset({membership_id}), regions, keys)
    list(edits.changed_recipients().select_for_update().order_by("pk").values_list("pk", flat=True))
    list(edits.changed_ties().select_for_update().order_by("pk").values_list("pk", flat=True))
    edits.apply()
    if tenant_id in edits.workspaces:
        _revoke_unauthorized(tenant_id, edits.workspaces[tenant_id].after, keys)


def _revoke_unauthorized(tenant_id: int, members: Workspace, keys: set[str]) -> None:
    """Revokes the open deliveries' rows of these keys that their schedule no longer authorizes
    without the leaving membership; an address another active member holds stays."""
    if not keys:
        return
    candidates = list(
        DeliveryRecipient.objects.filter(
            delivery__schedule__region__tenant_id=tenant_id,
            delivery__status__in=OPEN_DELIVERIES,
            key__in=keys,
        ).values_list(
            "pk",
            "key",
            "delivery__schedule_id",
            "delivery__schedule__include_workspace_members",
        )
    )
    if not candidates:
        return
    schedules = {schedule_id: include for _, _, schedule_id, include in candidates}
    explicit = explicit_recipients(schedules)
    authorized = {
        (schedule_id, recipient_key(address))
        for schedule_id, include in schedules.items()
        for address in effective(include, explicit.get(schedule_id, []), members)
    }
    DeliveryRecipient.objects.filter(
        pk__in=[
            pk for pk, key, schedule_id, _ in candidates if (schedule_id, key) not in authorized
        ]
    ).update(revoked=True)
