from typing import Any, Literal, cast

from allauth.account.internal.flows.password_reset_by_code import PasswordResetVerificationProcess
from allauth.account.internal.flows.reauthentication import raise_if_reauthentication_required
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.headless.base.response import ConflictResponse, ForbiddenResponse
from allauth.headless.base.views import APIView
from allauth.headless.internal.restkit.inputs import Input
from allauth.headless.mfa import inputs, views
from allauth.headless.mfa.response import (
    AddWebAuthnResponse,
    AuthenticatorResponse,
)
from allauth.mfa import signals as mfa_signals
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal import auth, flows
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from fido2.utils import websafe_decode
from fido2.webauthn import CollectedClientData

from pyracast.accounts.adapters import acting_on_judged_confirmation
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import requires_admin_mfa
from pyracast.accounts.mfa_views import PendingFactorView, shown_once
from pyracast.accounts.passkey_ceremony import bind_ceremony, consume_ceremony, invalid_passkey
from pyracast.accounts.processes import (
    PROVIDER_SIGNUP_SESSION_KEY,
    StartingView,
    confirmation,
    credential_write,
    end_confirmations,
    lock_account,
)
from pyracast.accounts.security import Factor, strongest_factor
from pyracast.accounts.sessions import revoke_other_sessions
from pyracast.accounts.step_up import StepUpAnswers, require_recent_mfa


def active_customer(user: User) -> bool:
    return User.objects.filter(
        pk=user.pk, is_active=True, is_staff=False, is_superuser=False
    ).exists()


def _client_data(credential: Any) -> CollectedClientData:
    # fido2 verifies the RP ID, signature, challenge and UV. Pyracast accepts credentials only
    # from its configured app origin, including its port, and only in a first-party context.
    try:
        data = CollectedClientData(websafe_decode(credential["response"]["clientDataJSON"]))
        if data.origin != settings.PYRACAST_PUBLIC_ORIGIN or data.cross_origin:
            raise invalid_passkey()
        if data.type == CollectedClientData.TYPE.CREATE:
            registration = auth.parse_registration_response(credential)
            if registration.response.attestation_object.auth_data.credential_data is None:
                raise invalid_passkey()
        else:
            auth.parse_authentication_response(credential)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise invalid_passkey() from error
    return data


def validate_passkey_origin(credential: Any) -> None:
    _client_data(credential)


def validate_passkey_assertion(credential: Any) -> None:
    if _client_data(credential).type != CollectedClientData.TYPE.GET:
        raise invalid_passkey()


def replaced_assertion(credential: Any, state: dict[str, Any]) -> bool:
    try:
        data = auth.parse_authentication_response(credential).response.client_data
    except AttributeError, KeyError, TypeError, ValidationError, ValueError:
        return False
    return (
        data.type == CollectedClientData.TYPE.GET
        and data.origin == settings.PYRACAST_PUBLIC_ORIGIN
        and not data.cross_origin
        and data.challenge != websafe_decode(state["challenge"])
    )


class PasskeyInput(forms.Form):
    credential = forms.JSONField(validators=[validate_passkey_origin])


class PasskeyAssertionInput(forms.Form):
    credential = forms.JSONField(validators=[validate_passkey_assertion])


class EnrollPasskeyInput(PasskeyInput, inputs.AddWebAuthnInput):
    name = forms.CharField(required=False, max_length=100)


class LoginPasskeyInput(PasskeyInput, inputs.LoginWebAuthnInput):
    def clean_credential(self) -> Authenticator:
        verified = super().clean_credential()
        # Only a valid assertion identifies an account to lock. Re-read the credential and its
        # owner under those locks before issuing a session.
        lock_account(verified.user_id)
        current: Authenticator | None = (
            Authenticator.objects.select_related("user")
            .filter(
                pk=verified.pk,
                user_id=verified.user_id,
                type=Authenticator.Type.WEBAUTHN,
                data=verified.data,
                user__is_active=True,
            )
            .first()
        )
        if current is None:
            raise invalid_passkey()
        return current


class AuthenticatePasskeyInput(PasskeyInput, inputs.AuthenticateWebAuthnInput):
    pass


class ReauthenticatePasskeyInput(PasskeyInput, inputs.ReauthenticateWebAuthnInput):
    pass


PasskeyFailure = Literal[SecurityEvent.MFA_FAILED, SecurityEvent.REAUTHENTICATION_FAILED]


def record_passkey_failure(
    request: HttpRequest, event: PasskeyFailure, *, user: User | None
) -> None:
    if event is SecurityEvent.REAUTHENTICATION_FAILED:
        record_security_event(
            SecurityEvent.REAUTHENTICATION_FAILED,
            request=request,
            user_id=None if user is None else user.pk,
            method="mfa",
            authenticator_type=Authenticator.Type.WEBAUTHN,
        )
        return
    # `mfa_failed` is allauth's signalled event; the audit receiver writes its line.
    mfa_signals.authentication_failed.send(
        sender=Authenticator,
        request=request,
        user=user,
        type=Authenticator.Type.WEBAUTHN,
        reauthentication=False,
    )


class PasskeyCeremony(APIView):
    answer_input: type[Input]
    failure_event: PasskeyFailure | None = None

    def get_input_class(self) -> type[Input] | None:
        return self.answer_input if self.request.method == "POST" else super().get_input_class()

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method == "POST":
            with consume_ceremony(request.path) as state:
                response = (
                    ConflictResponse(request)
                    if state is None or self.replaced_answer(request, state)
                    else super().handle(request, *args, **kwargs)
                )
                if response.status_code in {400, 409, 429}:
                    self.audit_failure(request)
                return response
        response = super().handle(request, *args, **kwargs)
        if request.method == "GET" and response.status_code == 200:
            bind_ceremony(request.path, request.session[auth.STATE_SESSION_KEY])
        return response

    def replaced_answer(self, request: HttpRequest, state: dict[str, Any]) -> bool:
        return False

    def _parse_json(self, request: HttpRequest) -> Any:
        try:
            return super()._parse_json(request)
        except ImmediateHttpResponse:
            self.audit_failure(request)
            raise

    def audit_failure(self, request: HttpRequest) -> None:
        if self.failure_event is not None:
            stage = getattr(self, "stage", None)
            user = request.user if stage is None else stage.login.user
            record_passkey_failure(
                request,
                self.failure_event,
                user=cast(User, user) if user.is_authenticated else None,
            )


AUTOFILL_STATE = "pyracast.passkey_autofill"


class LoginCeremony(PasskeyCeremony):
    failure_event = SecurityEvent.MFA_FAILED

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.user.is_authenticated or LOGIN_SESSION_KEY in request.session:
            return ConflictResponse(request)
        if "autofill" not in request.GET:
            return super().handle(request, *args, **kwargs)
        if (
            PROVIDER_SIGNUP_SESSION_KEY in request.session
            or PasswordResetVerificationProcess.resume(request)
        ):
            return ConflictResponse(request)

        # A passive tab can replace another passive request, but cannot disturb a modal
        # ceremony. Only the newest passive answer may consume the passive slot.
        saved = auth.get_state()
        if request.method == "POST":
            state = request.session.get(AUTOFILL_STATE)
            if state is None or state["challenge"] != request.GET["autofill"]:
                self.audit_failure(request)
                return ConflictResponse(request)
            auth.set_state(request.session.pop(AUTOFILL_STATE))
        try:
            response = super().handle(request, *args, **kwargs)
            if request.method == "GET" and response.status_code == 200:
                request.session[AUTOFILL_STATE] = request.session[auth.STATE_SESSION_KEY]
            return response
        finally:
            if (
                saved
                and not request.user.is_authenticated
                and LOGIN_SESSION_KEY not in request.session
            ):
                auth.set_state(saved)
            else:
                auth.clear_state()


class LoginView(StartingView, LoginCeremony, views.LoginWebAuthnView):
    answer_input = LoginPasskeyInput


class AuthenticateView(PendingFactorView, views.AuthenticateWebAuthnView, PasskeyCeremony):
    answer_input = AuthenticatePasskeyInput
    failure_event = SecurityEvent.MFA_FAILED


class ReauthenticateView(PasskeyCeremony, views.ReauthenticateWebAuthnView):
    answer_input = ReauthenticatePasskeyInput
    failure_event = SecurityEvent.REAUTHENTICATION_FAILED

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if not request.user.is_authenticated:
            return ForbiddenResponse(request)
        with confirmation(request):
            user = User.objects.filter(pk=request.user.pk, is_active=True).first()
            if user is None or (
                strongest_factor(user) is not Factor.MFA
                and not (request.method == "POST" and requires_admin_mfa(user))
            ):
                return ForbiddenResponse(request)
            return super().handle(request, *args, **kwargs)

    def replaced_answer(self, request: HttpRequest, state: dict[str, Any]) -> bool:
        if not requires_admin_mfa(request.user):
            return False
        data = self._parse_json(request)
        return isinstance(data, dict) and replaced_assertion(data.get("credential"), state)


class ManageView(StepUpAnswers, PasskeyCeremony, views.ManageWebAuthnView):
    answer_input = EnrollPasskeyInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        with credential_write(request):
            user = cast(User, request.user)
            if not active_customer(user):
                return ForbiddenResponse(request)
            if request.method == "DELETE" and (refused := require_recent_mfa(request)) is not None:
                return refused
            if (
                request.method in {"GET", "POST"}
                and not EmailAddress.objects.filter(user=user, verified=True, primary=True).exists()
            ):
                return ForbiddenResponse(request)
            raise_if_reauthentication_required(request, app="allauth.mfa")
            with acting_on_judged_confirmation():
                return super().handle(request, *args, **kwargs)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        options = flows.begin_registration(request, request.user, passwordless=True)
        return AddWebAuthnResponse(request, options)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        authenticator, generated = flows.add_authenticator(
            request,
            name=self.input.cleaned_data["name"],
            credential=self.input.cleaned_data["credential"],
        )
        user = cast(User, request.user)
        revoke_other_sessions(request, user, "mfa_added")
        end_confirmations(request, user)
        meta = None if generated is None else {"recovery_codes": shown_once(generated)}
        return AuthenticatorResponse(request, authenticator, meta=meta)

    def delete(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = super().delete(request, *args, **kwargs)
        end_confirmations(request, cast(User, request.user))
        return response
