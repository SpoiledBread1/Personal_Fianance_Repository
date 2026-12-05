"""Incremental, posted-only bank imports with cursor commits and database leases."""
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.debug import sensitive_variables

from . import plaid_client as api
from .models import Account, AccountType, BankConnection, Category, Transaction

RECONNECT_ERRORS = {"ITEM_LOGIN_REQUIRED", "ITEM_LOCKED", "USER_PERMISSION_REVOKED", "ITEM_NOT_SUPPORTED"}
CATEGORY_MAP = {
    "FOOD_AND_DRINK_GROCERIES": "Groceries", "FOOD_AND_DRINK": "Dining",
    "TRANSPORTATION": "Transport", "TRAVEL": "Travel", "RENT_AND_UTILITIES": "Utilities",
    "MEDICAL": "Healthcare", "ENTERTAINMENT": "Entertainment", "GENERAL_MERCHANDISE": "Shopping",
    "PERSONAL_CARE": "Personal Care", "EDUCATION": "Education",
    "RENT_AND_UTILITIES_RENT": "Housing", "RENT_AND_UTILITIES_MORTGAGE": "Housing",
}


def money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or abs(amount) >= Decimal("10000000000"):
            raise ValueError
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise api.BankError("INVALID_BANK_DATA") from None


def _category(row):
    source = row.get("personal_finance_category") or {}
    detailed, primary = source.get("detailed", ""), source.get("primary", "")
    transfer = primary in {"TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS"}
    name = "Transfers" if transfer else CATEGORY_MAP.get(detailed, CATEGORY_MAP.get(primary))
    if not name:
        return None, transfer
    obj = Category.objects.filter(category_name__iexact=name).first()
    return obj or Category.objects.create(category_name=name), transfer


def _apply_accounts(connection, rows):
    accounts = {}
    for row in rows:
        kind, subtype = row.get("type"), row.get("subtype")
        if kind == "depository" and subtype in {"checking", "savings"}:
            name = subtype.title()
        elif kind == "credit" and subtype == "credit card":
            name = "Credit Card"
        else:
            continue
        currency = (row.get("balances") or {}).get("iso_currency_code")
        if not currency or len(currency) != 3:
            raise api.BankError("UNSUPPORTED_CURRENCY")
        identifier = row.get("account_id")
        if not isinstance(identifier, str) or not identifier or len(identifier) > 150:
            raise api.BankError("INVALID_BANK_DATA")
        account_type, _ = AccountType.objects.get_or_create(type_name=name)
        balance = (row.get("balances") or {}).get("current")
        account, created = Account.objects.get_or_create(
            bank_connection=connection, bank_account_id=identifier,
            defaults={"user": connection.user, "account_type": account_type,
                      "account_name": str(row.get("name") or name)[:100], "currency": currency},
        )
        if account.user_id != connection.user_id:
            raise api.BankError("OWNERSHIP")
        account.bank_mask = str(row.get("mask") or "")[:8]
        account.account_type = account_type
        if account.currency != currency:
            raise api.BankError("UNSUPPORTED_CURRENCY")
        if balance is not None:
            amount = money(balance)
            # Credit debt reduces net worth; it is displayed separately as amount owed.
            account.current_balance = -amount if kind == "credit" else amount
            account.bank_balance_updated_at = timezone.now()
        account.save()
        accounts[identifier] = account
    return accounts


def _apply_row(connection, accounts, row):
    identifier = row.get("transaction_id")
    if not isinstance(identifier, str) or not identifier or len(identifier) > 150:
        raise api.BankError("INVALID_BANK_DATA")
    existing = Transaction.objects.filter(
        account__bank_connection=connection, bank_transaction_id=identifier
    ).first()
    # No pending amounts enter spending totals; posted replacements arrive as new IDs.
    if row.get("pending"):
        if existing:
            existing.delete()
        return 0
    account = accounts.get(row.get("account_id"))
    if account is None:
        return 0
    amount = money(row.get("amount"))
    date = parse_date(str(row.get("date") or ""))
    if date is None:
        raise api.BankError("INVALID_BANK_DATA")
    currency = row.get("iso_currency_code")
    if currency and currency != account.currency:
        raise api.BankError("UNSUPPORTED_CURRENCY")
    category, transfer = _category(row)
    values = {
        "account": account, "transaction_date": date, "amount": abs(amount),
        "transaction_type": "debit" if amount >= 0 else "credit",
        "description": str(row.get("merchant_name") or row.get("name") or "Bank transaction")[:255],
        "category": category, "is_transfer": transfer,
    }
    if existing:
        if existing.bank_category_edited:
            values.pop("category")
        if existing.bank_description_edited:
            values.pop("description")
        for key, value in values.items():
            setattr(existing, key, value)
        existing.save()
        return 0
    Transaction.objects.create(bank_transaction_id=identifier, **values)
    return 1


@sensitive_variables()
def sync_connection(connection, *, refresh=False):
    if not connection.active or connection.environment != api.environment():
        raise api.BankError("INACTIVE_CONNECTION")
    now, lease = timezone.now(), uuid.uuid4().hex
    obtained = BankConnection.objects.filter(pk=connection.pk, active=True).filter(
        Q(sync_lease_until__isnull=True) | Q(sync_lease_until__lt=now)
    ).update(sync_lease=lease, sync_lease_until=now + timedelta(minutes=3))
    if not obtained:
        raise api.BankError("SYNC_BUSY")
    try:
        connection.refresh_from_db()
        original_cursor = connection.cursor
        token = api.decrypt_token(connection.access_token_encrypted)
        if not connection.institution_id:
            info = api.call("/item/get", {"access_token": token})["item"]
            identifier = info.get("institution_id") or ""
            if identifier:
                duplicate = BankConnection.objects.filter(user=connection.user,
                    environment=connection.environment, institution_id=identifier).exclude(pk=connection.pk).exists()
                if duplicate:
                    api.call("/item/remove", {"access_token": token})
                    connection.delete()
                    raise api.BankError("DUPLICATE_BANK")
                name = api.call("/institutions/get_by_id", {
                    "institution_id": identifier, "country_codes": ["US"]
                })["institution"]["name"]
                try:
                    with transaction.atomic():
                        connection.institution_id = identifier
                        connection.institution_name = name[:150]
                        connection.save(update_fields=["institution_id", "institution_name"])
                except IntegrityError:
                    api.call("/item/remove", {"access_token": token})
                    connection.delete()
                    raise api.BankError("DUPLICATE_BANK") from None
        if refresh and (not connection.refresh_requested_at or
                        connection.refresh_requested_at < now - timedelta(minutes=5)):
            api.call("/transactions/refresh", {"access_token": token})
            BankConnection.objects.filter(pk=connection.pk).update(refresh_requested_at=now)
        account_rows = api.call("/accounts/balance/get", {"access_token": token})["accounts"]
        # Collect every page before writing anything; retry from the original cursor on mutation.
        for attempt in range(3):
            cursor, changes = original_cursor, []
            try:
                for _ in range(100):
                    payload = {"access_token": token, "count": 500}
                    if cursor:
                        payload["cursor"] = cursor
                    page = api.call("/transactions/sync", payload)
                    changes.append(page)
                    cursor = page["next_cursor"]
                    if not page["has_more"]:
                        break
                else:
                    raise api.BankError("SYNC_TOO_LARGE")
                break
            except api.BankError as error:
                if error.code != "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION" or attempt == 2:
                    raise
        count = 0
        with transaction.atomic():
            locked = BankConnection.objects.select_for_update().get(pk=connection.pk)
            if not locked.active or locked.sync_lease != lease or locked.cursor != original_cursor:
                raise api.BankError("SYNC_BUSY")
            accounts = _apply_accounts(locked, account_rows)
            for page in changes:
                for row in page.get("added", []) + page.get("modified", []):
                    count += _apply_row(locked, accounts, row)
                identifiers = [row["transaction_id"] for row in page.get("removed", [])]
                Transaction.objects.filter(
                    account__bank_connection=locked, bank_transaction_id__in=identifiers
                ).delete()
            locked.cursor = cursor
            locked.last_synced_at = timezone.now()
            locked.last_error = ""
            locked.save(update_fields=["cursor", "last_synced_at", "last_error"])
        return count
    except api.BankError as error:
        # Store only a bounded provider code, never response bodies or account tokens.
        BankConnection.objects.filter(pk=connection.pk).update(last_error=error.code[:80])
        raise
    except (KeyError, TypeError, ValueError):
        raise api.BankError("INVALID_BANK_DATA") from None
    finally:
        BankConnection.objects.filter(pk=connection.pk, sync_lease=lease).update(
            sync_lease="", sync_lease_until=None
        )
