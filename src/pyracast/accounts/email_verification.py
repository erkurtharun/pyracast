from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from django.http import HttpRequest

from pyracast.accounts.processes import (
    authorize_credential_write,
    code_account,
    renew_authority,
    require_authority,
)


def _authorize_own_email_change(request: HttpRequest, account_id: int | None) -> bool:
    if account_id != request.user.pk:
        return False
    authorize_credential_write(request)
    return True


def complete_email_verification(
    request: HttpRequest, process: EmailVerificationProcess, *, signing_in: bool
) -> EmailAddress | None:
    require_authority(request, EMAIL_VERIFICATION_CODE_SESSION_KEY)
    account_id = code_account(process.state)
    if signing_in:
        require_authority(request, LOGIN_SESSION_KEY)
        own_change = False
    else:
        own_change = _authorize_own_email_change(request, account_id)
    confirmed = process.finish()
    if own_change:
        renew_authority(request, request.user.pk)
    return confirmed
