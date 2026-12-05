"""Small, server-only Plaid transport. Secrets and bank tokens never reach the browser."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.views.decorators.debug import sensitive_variables


class BankError(Exception):
    def __init__(self, code="BANK_UNAVAILABLE"):
        self.code = code
        super().__init__(code)


class NoRedirects(HTTPRedirectHandler):
    # Never forward a credential-bearing request to a different URL.
    def redirect_request(self, *args, **kwargs):
        return None


def environment():
    value = getattr(settings, "PLAID_ENV", "sandbox")
    if value not in {"sandbox", "production"}:
        raise BankError("CONFIGURATION")
    return value


def cipher():
    try:
        return Fernet(settings.PLAID_TOKEN_ENCRYPTION_KEY.encode("ascii"))
    except (AttributeError, ValueError, UnicodeError):
        raise BankError("CONFIGURATION") from None


def configured():
    try:
        environment()
        cipher()
        return bool(settings.PLAID_CLIENT_ID and settings.PLAID_SECRET)
    except (AttributeError, BankError):
        return False


@sensitive_variables()
def encrypt_token(value):
    return cipher().encrypt(value.encode()).decode()


@sensitive_variables()
def decrypt_token(value):
    try:
        return cipher().decrypt(value.encode()).decode()
    except (InvalidToken, UnicodeError):
        raise BankError("TOKEN_KEY") from None


@sensitive_variables()
def call(endpoint, payload=None, *, env=None):
    if not configured():
        raise BankError("CONFIGURATION")
    target = env or environment()
    if target not in {"sandbox", "production"} or not re.fullmatch(r"/[a-z_/]+", endpoint):
        raise BankError("CONFIGURATION")
    body = dict(payload or {})
    request = Request(
        f"https://{target}.plaid.com{endpoint}",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "PLAID-CLIENT-ID": settings.PLAID_CLIENT_ID,
            "PLAID-SECRET": settings.PLAID_SECRET,
            "Plaid-Version": "2020-09-14",
        },
        method="POST",
    )
    try:
        with build_opener(NoRedirects).open(request, timeout=15) as response:
            result = json.loads(response.read(12_000_001))
    except HTTPError as error:
        try:
            code = json.loads(error.read(100_000)).get("error_code", "BANK_UNAVAILABLE")
        except (ValueError, AttributeError):
            code = "BANK_UNAVAILABLE"
        raise BankError(code if isinstance(code, str) else "BANK_UNAVAILABLE") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise BankError() from None
    if not isinstance(result, dict):
        raise BankError()
    return result
