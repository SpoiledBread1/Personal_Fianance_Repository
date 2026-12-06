from decimal import Decimal, InvalidOperation
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from . import plaid_client as api
from .market_data import SYMBOL_PATTERN
from .models import BrokerageConnection, BrokeragePosition

US_MARKETS = {"XNYS", "XNAS", "XASE", "ARCX", "BATS", "XNGS", "XNCM", "XNMS", "IEXG"}


def connections_for(user):
    return BrokerageConnection.objects.filter(user=user, environment=getattr(settings, "PLAID_ENV", "sandbox"))


def positions_for(user):
    return BrokeragePosition.objects.filter(connection__in=connections_for(user)).select_related("connection")


def explanation(error):
    return {
        "PRODUCT_NOT_READY": "Plaid is still preparing your holdings. Try Sync holdings shortly.",
        "DUPLICATE_BROKERAGE": "This brokerage is already connected. Use Sync on the original connection and disconnect the extra connection.",
        "NO_BROKERAGE": "Plaid returned no supported investment accounts. Your last holdings were kept.",
        "ITEM_LOGIN_REQUIRED": "Your brokerage needs you to reconnect before syncing.",
        "NO_AUTH_ACCOUNTS": "No investment accounts were authorized. Check the accounts selected in Plaid.",
        "INVALID_ACCESS_TOKEN": "This connection can no longer be synced. Disconnect it and link again.",
        "TOKEN_KEY": "Sable could not unlock this connection. Ask the administrator to check the token encryption key.",
    }.get(error.code, "The brokerage request could not be completed. Try again later.")


def _decimal(value, places):
    if value is None:
        return None
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) >= Decimal(10) ** (24 - places):
        raise ValueError
    number = number.quantize(Decimal(10) ** -places)
    if abs(number) >= Decimal(10) ** (24 - places):
        raise ValueError
    return number


def _positions(data, connection_id):
    try:
        accounts = {row["account_id"]: row for row in data["accounts"] if row.get("type") == "investment"}
        securities = {row["security_id"]: row for row in data["securities"]}
        if not accounts:
            raise api.BankError("NO_BROKERAGE")
        positions = {}
        for holding in data["holdings"]:
            account_id, security_id = holding["account_id"], holding["security_id"]
            account, security = accounts[account_id], securities[security_id]
            if any(not isinstance(key, str) or not key or len(key) > 150 for key in (account_id, security_id)):
                raise ValueError
            symbol = str(security.get("ticker_symbol") or "").strip().upper()[:30]
            currency = holding.get("iso_currency_code")
            currency = currency if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) else ""
            # Use Finnhub only when Plaid identifies a compatible US-listed instrument.
            quote_symbol = symbol if (
                currency == "USD" and security.get("market_identifier_code") in US_MARKETS
                and security.get("type") in {"equity", "etf"} and SYMBOL_PATTERN.fullmatch(symbol)
            ) else ""
            account_name = str(account.get("name") or "Investment account")[:150]
            if account.get("mask"):
                account_name += " •" + str(account["mask"])[-4:]
            shares = _decimal(holding["quantity"], 10)
            if shares is None or (account_id, security_id) in positions:
                raise ValueError
            positions[account_id, security_id] = BrokeragePosition(
                connection_id=connection_id, account_id=account_id, security_id=security_id,
                account_name=account_name, symbol=symbol, quote_symbol=quote_symbol,
                name=str(security.get("name") or symbol or "Unnamed position")[:160], currency=currency,
                shares=shares, reported_value=_decimal(holding.get("institution_value"), 6),
                reported_date=parse_date(holding.get("institution_price_as_of") or ""),
                cost_basis=_decimal(holding.get("cost_basis"), 6),
            )
        return list(positions.values())
    except (KeyError, ValueError, TypeError, AttributeError, InvalidOperation):
        raise api.BankError("INVALID_HOLDINGS") from None


@sensitive_variables()
def sync_holdings(connection):
    if connection.environment != api.environment():
        raise api.BankError("INACTIVE_CONNECTION")
    started_at = timezone.now()
    result = api.call("/investments/holdings/get", {
        "access_token": api.decrypt_token(connection.access_token_encrypted),
    })
    positions = _positions(result, connection.pk)
    item = result.get("item") or {}
    institution_id = str(item.get("institution_id") or "")[:100]
    name = str(item.get("institution_name") or "")[:150]
    try:
        with transaction.atomic():
            current = BrokerageConnection.objects.select_for_update().filter(pk=connection.pk).first()
            if not current:
                raise api.BankError("INACTIVE_CONNECTION")
            if current.last_synced_at and current.last_synced_at >= started_at:
                return current.positions.count()
            # Claim the institution before replacing the snapshot. Another Item
            # for the same institution cannot add a second copy of its holdings.
            if institution_id:
                current.institution_id = institution_id
            if name:
                current.institution_name = name
            current.last_synced_at = started_at
            current.save(update_fields=["last_synced_at", "institution_id", "institution_name"])
            current.positions.all().delete()
            BrokeragePosition.objects.bulk_create(positions)
    except IntegrityError:
        if institution_id and connections_for(connection.user).filter(institution_id=institution_id).exclude(pk=connection.pk).exists():
            raise api.BankError("DUPLICATE_BROKERAGE") from None
        raise
    return len(positions)


@login_required
@require_POST
def sync(request, pk):
    connection = get_object_or_404(connections_for(request.user), pk=pk)
    try:
        count = sync_holdings(connection)
        messages.success(request, f"Brokerage synced: {count} positions.")
    except api.BankError as error:
        messages.warning(request, explanation(error))
    return redirect("finance:investments")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def disconnect(request, pk):
    connection = get_object_or_404(connections_for(request.user), pk=pk)
    if request.method == "GET":
        return render(request, "members/brokerage_disconnect.html", {
            "connection": connection, "page_title": "Disconnect brokerage",
        })
    try:
        api.call("/item/remove", {"access_token": api.decrypt_token(connection.access_token_encrypted)})
    except api.BankError as error:
        if error.code not in {"INVALID_ACCESS_TOKEN", "ITEM_NOT_FOUND"}:
            messages.error(request, "Brokerage could not be disconnected. " + explanation(error))
            return redirect("finance:investments")
    connection.delete()
    messages.success(request, "Brokerage disconnected. Its linked positions were removed from Sable.")
    return redirect("finance:investments")
