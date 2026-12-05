import secrets
from collections.abc import Callable
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.accounts.invitations import invitation_digest
from pyracast.accounts.models import (
    Membership,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.operations import register_account
from tests.support.concurrency import behind_open_transaction
from tests.support.migrations import migrate, reset_to_leaf, triggers
from tests.support.workspaces import (
    ACCEPT,
    administered_workspace,
    post,
    signed_in,
    verified_account,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

PREVIOUS = ("accounts", "0010_support_visits")
RULE = ("accounts", "0011_platform_accounts_hold_no_membership")
TRIGGERS = {"membership_platform_account_guard", "user_platform_flags_guard"}
REFUSAL = "Platform administrator accounts cannot hold a workspace membership"
JOIN_REFUSAL = "platform_account_cannot_join"
TOKEN = secrets.token_urlsafe()


def test_migration_reports_platform_memberships_and_rolls_back() -> None:
    migrate(PREVIOUS)
    try:
        actor = User.objects.create_user(
            username="private-operator", email="private@example.com", is_staff=True
        )
        viewer = Tenant.objects.create(name="Private viewer workspace")
        administrator = Tenant.objects.create(name="Private administrator workspace")
        Membership.objects.create(tenant=viewer, user=actor)
        Membership.objects.create(tenant=administrator, user=actor, role=WorkspaceRole.ADMIN)

        with pytest.raises(
            RuntimeError, match="Remove these memberships before this release"
        ) as failure:
            migrate(RULE)
        message = str(failure.value)
        assert f"account {actor.pk} in workspace {viewer.pk} (viewer)" in message
        assert f"account {actor.pk} in workspace {administrator.pk} (admin)" in message
        assert all(
            value not in message
            for value in (actor.email, actor.username, viewer.name, administrator.name)
        )
        assert TRIGGERS.isdisjoint(triggers())
        assert Membership.objects.filter(user=actor).count() == 2
        Membership.objects.filter(user=actor).delete()
        migrate(RULE)
        assert triggers() >= TRIGGERS
    finally:
        reset_to_leaf()


def joined_visit(actor: User) -> SupportVisit:
    now = timezone.now()
    return SupportVisit.objects.create(
        user=actor,
        tenant_id=1,
        workspace="Customer workspace",
        reason="Check forecasts",
        session_digest="visit",
        started_at=now,
        ends_at=now + timedelta(minutes=30),
        closed_at=now,
        closing="joined",
    )


def test_migration_leaves_old_closing_rule_and_rolls_back_on_joined_visit() -> None:
    migrate(PREVIOUS)
    try:
        actor = User.objects.create_user(username="operator", is_staff=True)
        visit = joined_visit(actor)
        with pytest.raises(IntegrityError, match="supportvisit_closing_reason_chk"):
            migrate(RULE)
        assert TRIGGERS.isdisjoint(triggers())
        visit.refresh_from_db()
        assert visit.closing == "joined"
        assert joined_visit(actor).closing == "joined"
    finally:
        reset_to_leaf()
    assert triggers() >= TRIGGERS


@pytest.mark.parametrize(
    ("staff", "superuser", "active"),
    [(True, False, True), (False, True, True), (True, True, True), (True, False, False)],
)
@pytest.mark.parametrize("move", [False, True], ids=["insert", "move"])
def test_database_refuses_membership_for_either_platform_flag(
    staff: bool, superuser: bool, active: bool, move: bool
) -> None:
    actor = User.objects.create_user(
        username="operator", is_staff=staff, is_superuser=superuser, is_active=active
    )
    tenant = Tenant.objects.create(name="Customer workspace")
    memberships = Membership.objects.filter(tenant=tenant)
    if move:
        member = User.objects.create_user(username="member")
        memberships.create(tenant=tenant, user=member)
        with pytest.raises(IntegrityError, match=REFUSAL):
            memberships.update(user=actor)
        assert memberships.get().user_id == member.pk
    else:
        with pytest.raises(IntegrityError, match=REFUSAL):
            memberships.create(tenant=tenant, user=actor)
    assert not memberships.filter(user=actor).exists()


@pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
def test_database_refuses_adding_a_platform_flag_to_a_member(flag: str) -> None:
    _, member = administered_workspace()
    account = User.objects.filter(pk=member.pk)
    with pytest.raises(IntegrityError, match=REFUSAL):
        account.update(**{flag: True})
    member.refresh_from_db()
    assert not member.is_staff
    assert not member.is_superuser
    assert account.update(is_staff=False, is_superuser=False) == 1


def test_database_refuses_missing_account_at_membership_insert() -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    with transaction.atomic():
        with pytest.raises(IntegrityError) as failure, transaction.atomic():
            Membership.objects.create(tenant=tenant, user_id=100_000)
        assert getattr(failure.value.__cause__, "sqlstate", None) == "23503"
        assert not Membership.objects.filter(tenant=tenant).exists()


def test_database_refuses_membership_before_its_flagged_account_in_one_transaction() -> None:
    tenant = Tenant.objects.create(name="Customer workspace")

    @transaction.atomic
    def add_membership_before_account() -> None:
        Membership.objects.create(tenant=tenant, user_id=100_000)
        User.objects.create_user(pk=100_000, username="operator", is_staff=True)

    with pytest.raises(IntegrityError) as failure:
        add_membership_before_account()
    assert getattr(failure.value.__cause__, "sqlstate", None) == "23503"
    assert not Membership.objects.filter(tenant=tenant).exists()
    assert not User.objects.filter(pk=100_000).exists()


@pytest.fixture
def invitation() -> tuple[Tenant, User, WorkspaceInvitation]:
    tenant, administrator = administered_workspace()
    guest = verified_account("guest", "guest@example.com")
    invite = WorkspaceInvitation.objects.create(
        tenant=tenant,
        email=guest.email,
        created_by=administrator,
        expires_at=timezone.now() + timedelta(days=1),
        token_hash=invitation_digest(TOKEN),
    )
    return tenant, guest, invite


def test_registration_and_ordinary_acceptance_create_memberships(
    invitation: tuple[Tenant, User, WorkspaceInvitation],
) -> None:
    tenant, guest, _ = invitation
    new = User(username="new")
    with transaction.atomic():
        new.save()
        register_account(new, language="en", workspace_name="New workspace")
    assert Membership.objects.get(user=new).role == WorkspaceRole.ADMIN
    assert post(signed_in(guest), ACCEPT, {"token": TOKEN}).status_code == 200
    assert Membership.objects.get(user=guest, tenant=tenant).role == WorkspaceRole.VIEWER


def write_result(action: Callable[[], object]) -> str | None:
    try:
        action()
    except IntegrityError as error:
        return str(error)
    return None


def test_committing_acceptance_refuses_a_concurrent_platform_flag(
    invitation: tuple[Tenant, User, WorkspaceInvitation],
) -> None:
    tenant, guest, invite = invitation
    client = signed_in(guest)
    account = User.objects.filter(pk=guest.pk)
    accepted, refused = behind_open_transaction(
        lambda: post(client, ACCEPT, {"token": TOKEN}),
        lambda: write_result(lambda: account.update(is_staff=True)),
    )
    assert accepted.status_code == 200
    assert refused is not None
    assert REFUSAL in refused
    assert not account.get().is_staff
    assert Membership.objects.filter(tenant=tenant, user=guest).exists()
    invite.refresh_from_db()
    assert invite.accepted_by_id == guest.pk


@pytest.mark.parametrize("api", [False, True], ids=["database", "api"])
def test_committing_platform_flag_refuses_a_concurrent_join(
    invitation: tuple[Tenant, User, WorkspaceInvitation], api: bool
) -> None:
    tenant, guest, invite = invitation
    client = signed_in(guest)
    account = User.objects.filter(pk=guest.pk)

    def join() -> tuple[int, str] | str | None:
        if api:
            response = post(client, ACCEPT, {"token": TOKEN})
            return response.status_code, response.json().get("code", "")
        return write_result(lambda: Membership.objects.create(tenant=tenant, user=guest))

    changed, refused = behind_open_transaction(lambda: account.update(is_superuser=True), join)
    assert changed == 1
    if api:
        assert refused == (400, JOIN_REFUSAL)
    else:
        assert isinstance(refused, str)
        assert REFUSAL in refused
    assert account.get().is_superuser
    assert not Membership.objects.filter(tenant=tenant, user=guest).exists()
    invite.refresh_from_db()
    assert invite.accepted_at is None
