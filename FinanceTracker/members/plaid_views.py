import json
import secrets
from urllib.parse import urlsplit
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from . import brokerage
from . import plaid_client as api
from .models import BankConnection, BrokerageConnection
from .plaid_service import RECONNECT_ERRORS, sync_connection

SESSION_KEY = "sable_bank_link"


def _body(request):
    if len(request.body) > 10_000:
        raise ValueError
    value = json.loads(request.body or b"{}")
    if not isinstance(value, dict):
        raise ValueError
    return value


def _message(error):
    if error.code in RECONNECT_ERRORS:
        return "Your bank needs you to reconnect. Use Reconnect next to this bank."
    return {
        "REDIRECT_MISSING": "The bank return URL is missing. Set PLAID_REDIRECT_URI to this site's HTTPS address followed by /bank/link/.",
        "REDIRECT_MISMATCH": "The bank return URL does not match this Sable address. Check PLAID_REDIRECT_URI: use this site's HTTPS address followed by /bank/link/, including the trailing slash and no query string.",
        "INVALID_REDIRECT_URI": "Plaid has not accepted the return URL. Add the exact PLAID_REDIRECT_URI to Allowed redirect URIs in the Plaid dashboard.",
        "INVALID_API_KEYS": "Plaid rejected the credentials. Check that the Client ID and secret belong together and that the secret matches PLAID_ENV.",
        "CONFIGURATION": "Bank linking is not configured. Ask the Sable administrator to check the Plaid environment settings.",
        "TOKEN_KEY": "Sable could not unlock this connection. The administrator must restore the bank-token encryption key.",
        "SYNC_BUSY": "This bank is already syncing. Wait a moment and try again.",
        "INACTIVE_CONNECTION": "This connection is disconnected or belongs to a different Plaid environment.",
        "INVALID_ACCESS_TOKEN": "This bank connection is no longer valid. Contact the Sable administrator.",
        "DUPLICATE_BANK": "This bank is already saved. Use Sync or Reconnect on its existing connection.",
        "SESSION_PENDING": "Plaid is still finishing this session. Please wait a moment and retry.",
        "SESSION_EXPIRED": "This bank-linking session expired. Start again from Balances.",
        "PRODUCT_NOT_READY": "Your bank data is still being prepared. Wait a minute, then press Sync.",
        "RATE_LIMIT_EXCEEDED": "Your bank is receiving too many requests. Please try again later.",
        "NO_ACCOUNTS": "No supported checking, savings or credit-card accounts were found.",
    }.get(error.code, "The bank could not complete this request. Your saved data is unchanged; please try again later.")


def _validated_redirect(request):
    # Render may terminate HTTPS before Django sees the request. Validate the
    # administrator-configured public URL, not the proxy's internal scheme.
    value = getattr(settings, "PLAID_REDIRECT_URI", "").strip()
    if not value:
        if api.environment() == "production":
            raise api.BankError("REDIRECT_MISSING")
        return ""
    try:
        url = urlsplit(value)
        host = request.get_host()  # Applies Django ALLOWED_HOSTS validation.
        local_http = (api.environment() == "sandbox" and url.scheme == "http"
                      and url.hostname in {"localhost", "127.0.0.1", "::1"})
        valid = (
            (url.scheme == "https" or local_http)
            and url.netloc.casefold() == host.casefold()
            and url.path == reverse("finance:bank-link")
            and not url.query and not url.fragment
            and url.username is None and url.password is None
            and not any(character.isspace() for character in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise api.BankError("REDIRECT_MISMATCH")
    return value


def _bank(request, pk):
    return get_object_or_404(BankConnection, pk=pk, user=request.user)


@login_required
@never_cache
def link_page(request):
    attempt = request.session.get(SESSION_KEY, {})
    resuming = "oauth_state_id" in request.GET
    is_brokerage = (attempt.get("kind") == "brokerage") if resuming else request.GET.get("kind") == "brokerage"
    onboarding = not is_brokerage and (
        bool(attempt.get("onboarding")) if resuming else request.GET.get("onboarding") == "1"
    )
    model_lookup = brokerage.connections_for(request.user) if is_brokerage else BankConnection.objects.filter(user=request.user)
    connection_id = request.GET.get("connection", "")
    connection = get_object_or_404(model_lookup, pk=connection_id) if connection_id.isascii() and connection_id.isdigit() and len(connection_id) <= 18 else None
    onboarding = onboarding and connection is None
    return render(request, "members/bank_link.html", {
        "page_title": "Connect a brokerage" if is_brokerage else "Link a bank",
        "page_subtitle": "Import your investment positions into Sable." if is_brokerage else "Bring your balances and transactions into Sable.",
        "is_brokerage": is_brokerage, "onboarding": onboarding,
        "current_month": timezone.localdate().strftime("%B %Y"),
        "bank_ready": api.configured(), "bank_sandbox": getattr(settings, "PLAID_ENV", "sandbox") == "sandbox",
        "connection": connection,
    })


@login_required
@never_cache
@require_POST
@sensitive_variables()
def link_token(request):
    try:
        body = _body(request)
        previous = request.session.get(SESSION_KEY, {})
        if body.get("resume"):
            if (previous.get("user") != request.user.pk or previous.get("expires", 0) < timezone.now().timestamp()
                    or previous.get("environment") != api.environment()):
                raise api.BankError("SESSION_EXPIRED")
            return JsonResponse({"link_token": previous["link_token"]})
        if not api.configured():
            raise api.BankError("CONFIGURATION")
        is_brokerage = body.get("kind") == "brokerage"
        connection_id = body.get("connection")
        connection = None
        if connection_id:
            if is_brokerage:
                connection = get_object_or_404(brokerage.connections_for(request.user), pk=connection_id)
            else:
                connection = _bank(request, connection_id)
        if connection and (not getattr(connection, "active", True) or connection.environment != api.environment()):
            raise api.BankError("INACTIVE_CONNECTION")
        payload = {
            "client_name": "Sable", "language": "en", "country_codes": ["US"],
            "user": {"client_user_id": str(request.user.pk)},
        }
        if connection:
            payload["access_token"] = api.decrypt_token(connection.access_token_encrypted)
        elif is_brokerage:
            payload["products"] = ["investments"]
        else:
            payload.update({
                "products": ["transactions"],
                "transactions": {"days_requested": 90},
                "account_filters": {"depository": {"account_subtypes": ["checking", "savings"]},
                                    "credit": {"account_subtypes": ["credit card"]}},
            })
        redirect_uri = _validated_redirect(request)
        if redirect_uri:
            payload["redirect_uri"] = redirect_uri
        result = api.call("/link/token/create", payload)
        request.session[SESSION_KEY] = {
            "link_token": result["link_token"], "user": request.user.pk,
            "connection": connection.pk if connection else None,
            "kind": "brokerage" if is_brokerage else "bank",
            "onboarding": not is_brokerage and not connection and body.get("onboarding") is True,
            "environment": api.environment(), "expires": (timezone.now() + timedelta(minutes=30)).timestamp(),
        }
        return JsonResponse({"link_token": result["link_token"]})
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid bank request."}, status=400)
    except api.BankError as error:
        return JsonResponse({"error": _message(error), "code": error.code}, status=400)


def _session_tokens(result):
    for session in result.get("link_sessions", []):
        legacy = session.get("on_success") or {}
        if legacy.get("public_token"):
            yield legacy["public_token"]
        for item in (session.get("results") or {}).get("item_add_results", []):
            if item.get("public_token"):
                yield item["public_token"]


@login_required
@never_cache
@require_POST
@sensitive_post_parameters()
@sensitive_variables()
def exchange(request):
    try:
        body = _body(request)
        attempt = request.session.get(SESSION_KEY, {})
        if (attempt.get("user") != request.user.pk or attempt.get("expires", 0) < timezone.now().timestamp()
                or attempt.get("environment") != api.environment()):
            raise api.BankError("SESSION_EXPIRED")
        is_brokerage = attempt.get("kind") == "brokerage"
        connection_model = BrokerageConnection if is_brokerage else BankConnection
        if attempt.get("connection"):
            connection = get_object_or_404(
                connection_model, pk=attempt["connection"], user=request.user, environment=api.environment(),
            )
        else:
            public_token = body.get("public_token")
            if not isinstance(public_token, str) or not public_token or len(public_token) > 500:
                raise ValueError
            # Bind completion to a Link token issued to this authenticated Sable user.
            receipt = api.call("/link/token/get", {"link_token": attempt["link_token"]})
            if not any(secrets.compare_digest(public_token, token) for token in _session_tokens(receipt)):
                raise api.BankError("SESSION_PENDING")
            result = api.call("/item/public_token/exchange", {"public_token": public_token})
            token, item_id = result["access_token"], result["item_id"]
            # Save immediately: a retry of the page must not require exchanging a single-use token again.
            sibling_model = BankConnection if is_brokerage else BrokerageConnection
            if sibling_model.objects.filter(environment=api.environment(), item_id=item_id).exists():
                raise api.BankError("OWNERSHIP")
            connection, _ = connection_model.objects.get_or_create(
                environment=api.environment(), item_id=item_id,
                defaults={"user": request.user, "access_token_encrypted": api.encrypt_token(token)},
            )
            if connection.user_id != request.user.pk:
                raise api.BankError("OWNERSHIP")
        request.session.pop(SESSION_KEY, None)
        if is_brokerage:
            try:
                count = brokerage.sync_holdings(connection)
                messages.success(request, f"Brokerage connected. Imported {count} positions.")
            except api.BankError as error:
                messages.warning(request, "Your brokerage connection is saved. " + brokerage.explanation(error))
            return JsonResponse({"redirect": reverse("finance:investments")})
        try:
            count = sync_connection(connection)
            messages.success(request, f"Bank connected. Imported {count} posted transactions. Initial bank history may take a few minutes; press Sync again shortly.")
        except api.BankError as error:
            prefix = "" if error.code == "DUPLICATE_BANK" else "Your connection is saved. "
            messages.warning(request, prefix + _message(error))
        destination = "finance:dashboard" if attempt.get("onboarding") else "finance:balances"
        return JsonResponse({"redirect": reverse(destination)})
    except (ValueError, TypeError, KeyError):
        return JsonResponse({"error": "Invalid bank request."}, status=400)
    except api.BankError as error:
        return JsonResponse({"error": _message(error), "code": error.code}, status=400)


@login_required
@require_POST
def sync(request, pk):
    connection = _bank(request, pk)
    try:
        count = sync_connection(connection, refresh=request.POST.get("refresh") == "yes")
        messages.success(request, f"Balances synced. Added {count} transactions; existing bank entries were updated without duplicates. New bank data may still be processing.")
    except api.BankError as error:
        messages.warning(request, _message(error))
    return redirect("finance:balances")


@login_required
@never_cache
def disconnect(request, pk):
    connection = _bank(request, pk)
    if request.method == "POST":
        if connection.active:
            try:
                api.call("/item/remove", {"access_token": api.decrypt_token(connection.access_token_encrypted)}, env=connection.environment)
            except api.BankError as error:
                if error.code not in {"INVALID_ACCESS_TOKEN", "ITEM_NOT_FOUND"}:
                    messages.error(request, "Disconnection could not be confirmed. " + _message(error))
                    return redirect("finance:balances")
            connection.active = False
            connection.access_token_encrypted = ""
            connection.save(update_fields=["active", "access_token_encrypted"])
        messages.success(request, "Bank disconnected. Imported history and the last balance remain saved, but will no longer sync.")
        return redirect("finance:balances")
    return render(request, "members/bank_disconnect.html", {"connection": connection})
