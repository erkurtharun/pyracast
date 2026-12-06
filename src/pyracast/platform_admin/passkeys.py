import json
from typing import TYPE_CHECKING, Any, cast

from allauth.core.exceptions import ReauthenticationRequired
from allauth.mfa.models import Authenticator
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.audit import SecurityEvent
from pyracast.accounts.operator_passkeys import (
    Removal,
    activate_passkey,
    begin_registration,
    operator_passkeys,
    remove_passkey,
    stage_passkey,
)
from pyracast.accounts.passkey_ceremony import consume_ceremony
from pyracast.accounts.passkey_views import (
    EnrollPasskeyInput,
    PasskeyAssertionInput,
    record_passkey_failure,
    replaced_assertion,
)
from pyracast.accounts.security import (
    CONFIRMATION,
    CONSOLE_PROOF,
    has_mfa_evidence,
    latest_passkey_confirmation,
)

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


class OperatorPasskeyInput(EnrollPasskeyInput):
    def clean_name(self) -> str:
        name: str = self.cleaned_data["name"]
        return name


_REMOVAL_STATUS: dict[Removal | None, int] = {Removal.LAST_KEY: 400, Removal.NEEDS_KEPT_KEY: 403}


def _body(request: HttpRequest) -> dict[str, Any]:
    try:
        data = json.loads(request.body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _enrollment_confirmation(request: HttpRequest, site: PlatformAdminSite) -> HttpResponse:
    return site.confirmation(
        request,
        None,
        reverse("admin:workspace_passkey_new"),
        status=403,
        refused=request.method == "POST",
    )


@require_GET
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    keys = list(operator_passkeys(cast(User, request.user)).order_by("created_at", "pk"))
    return site.workspace_response(request, "passkeys", _("Passkeys"), {"keys": keys})


@require_http_methods(["GET", "POST"])
def new(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    user = cast(User, request.user)
    if request.method == "GET":
        if not (
            has_mfa_evidence(request, within=CONSOLE_PROOF)
            and has_mfa_evidence(request, within=CONFIRMATION)
        ):
            return _enrollment_confirmation(request, site)
        return site.workspace_response(
            request,
            "passkeys",
            _("Add a passkey"),
            {
                "passkey_creation": True,
                "options": json.dumps(begin_registration(request, user)),
            },
            template="passkey_new",
        )

    with consume_ceremony(request.path) as state:
        if not has_mfa_evidence(request, within=CONFIRMATION):
            return _enrollment_confirmation(request, site)
        if state is None:
            return HttpResponse(status=409)
        form = OperatorPasskeyInput(_body(request), user=user)
        if not form.is_valid():
            return HttpResponse(status=400)
    options = stage_passkey(
        reverse("admin:workspace_passkey_verify"),
        name=form.cleaned_data["name"],
        registration=form.cleaned_data["credential"],
    )
    return JsonResponse({"options": options})


def _refused_verification(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    record_passkey_failure(request, SecurityEvent.MFA_FAILED, user=cast(User, request.user))
    return response


@require_POST
def verify(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    with consume_ceremony(request.path) as state:
        if not has_mfa_evidence(request, within=CONFIRMATION):
            return _refused_verification(request, _enrollment_confirmation(request, site))
        if state is None:
            return _refused_verification(request, HttpResponse(status=409))
        form = PasskeyAssertionInput(_body(request))
        if not form.is_valid():
            return _refused_verification(request, HttpResponse(status=400))
        if replaced_assertion(form.cleaned_data["credential"], state):
            return _refused_verification(request, HttpResponse(status=409))
        try:
            activate_passkey(request, state, form.cleaned_data["credential"])
        except ValidationError:
            return _refused_verification(request, HttpResponse(status=400))
        except ReauthenticationRequired:
            return _refused_verification(request, _enrollment_confirmation(request, site))
    messages.success(request, _("Passkey added."))
    return HttpResponse(status=303, headers={"Location": reverse("admin:workspace_passkeys")})


@require_http_methods(["GET", "POST"])
def removal(
    request: HttpRequest, authenticator_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    if not has_mfa_evidence(request, within=CONSOLE_PROOF):
        return site.confirmation(
            request, None, request.path, status=403, refused=request.method == "POST"
        )
    keys = operator_passkeys(cast(User, request.user))
    try:
        key = keys.get(pk=authenticator_id)
        result = remove_passkey(request, authenticator_id) if request.method == "POST" else None
    except Authenticator.DoesNotExist as error:
        raise Http404 from error
    except ReauthenticationRequired:
        result = Removal.NEEDS_KEPT_KEY

    if result is Removal.REMOVED:
        messages.success(request, _("Passkey removed."))
        return redirect("admin:workspace_passkeys")
    proof = latest_passkey_confirmation(request)
    fresh_for = (
        0
        if proof is None or proof.authenticator_id == authenticator_id
        else proof.milliseconds_left
    )
    return site.workspace_response(
        request,
        "passkeys",
        _("Remove “%(name)s”?") % {"name": key.data["name"]},
        {
            "last_key": result is Removal.LAST_KEY or keys.count() == 1,
            "kept_key_needed": fresh_for == 0,
            "refused": result is Removal.NEEDS_KEPT_KEY,
            "fresh_for": fresh_for,
        },
        status=_REMOVAL_STATUS.get(result, 200),
        template="passkey_removal",
    )
