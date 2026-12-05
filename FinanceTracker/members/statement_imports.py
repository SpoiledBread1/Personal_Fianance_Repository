import csv
import hashlib
import hmac
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django import forms
from django.conf import settings
from django.db import transaction
from django.db.models import F

from .models import Account, Category, Transaction

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000

HEADER_ALIASES = {
    "date": {
        "date", "transactiondate", "posteddate", "paymentdate",
        "transactioncreationdate", "datetime", "time",
    },
    "description": {
        "description", "name", "merchant", "memo", "note", "subject",
        "title", "payee", "counterparty"
    },
    "amount": {"amount", "gross", "net", "total", "amounttotal"},
    "debit": {"debit", "debitamount", "withdrawal", "withdrawals"},
    "credit": {"credit", "creditamount", "deposit", "deposits"},
    "type": {"type", "transactiontype", "details"},
    "category": {"category", "transactioncategory"},
    "status": {"status", "state"},
}

DATE_FORMATS = (
    "%m/%d/%Y",
    "%m/%d/%y",
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%m/%d/%Y %H:%M:%S",
    "%d/%m/%Y",
)

IGNORED_STATUSES = {"pending", "failed", "cancelled", "canceled", "declined", "void"}


class StatementUploadForm(forms.Form):
    source = forms.ChoiceField(
        label="Statement source",
        choices=(
            ("paypal", "PayPal"),
            ("venmo", "Venmo"),
            ("card", "Credit or debit card"),
            ("other", "Other CSV statement"),
        ),
    )
    account = forms.ModelChoiceField(queryset=Account.objects.none())
    positive_amount = forms.ChoiceField(
        label="When the amount is positive",
        choices=(
            ("spending", "It is money spent (typical for card statements)"),
            ("income", "It is money received (typical for PayPal or Venmo)"),
        ),
        initial="income",
    )
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,text/csv"}),
        help_text="CSV only, up to 2 MB. The uploaded file is not retained; the preview expires after 30 minutes."
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = Account.objects.filter(user=user, bank_account_id__isnull=True).order_by(
            "account_name"
        )

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if uploaded.size > MAX_UPLOAD_BYTES:
            raise forms.ValidationError("Choose a CSV file no larger than 2 MB.")
        if not uploaded.name.lower().endswith(".csv"):
            raise forms.ValidationError("Choose a CSV file.")
        return uploaded


def _header_key(value):
    return re.sub(r"[^a-z0-9]", "", (value or "").casefold())


def _columns(headers):
    keys = [_header_key(value) for value in headers]
    found = {}
    for field, aliases in HEADER_ALIASES.items():
        for index, key in enumerate(keys):
            if key in aliases:
                found[field] = index
                break
    if "net" in keys:
        found["amount"] = keys.index("net")
    return found


def _parse_date(value):
    value = value.strip()
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(value, date_format).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    raise ValueError("Use a recognizable date such as MM/DD/YYYY or YYYY-MM-DD.")


def _parse_amount(value, *, allow_zero=False):
    cleaned = value.strip().replace(",", "").replace("$", "").replace("€", "").replace("£", "")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    cleaned = re.sub(r"\s*(CR|DR)$", "", cleaned, flags=re.IGNORECASE)
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as error:
        raise ValueError("Amount is not a valid number.") from error
    if negative:
        amount = -amount
    if not amount.is_finite() or (amount == 0 and not allow_zero):
        raise ValueError("Amount must be a non-zero number.")
    if amount.copy_abs() >= Decimal("10000000000"):
        raise ValueError("Amount is larger than the supported account limit.")
    if amount.as_tuple().exponent < -2:
        raise ValueError("Amounts can have no more than two decimal places.")
    return amount


def _explicit_type(value, source):
    text = value.casefold()
    if any(
        word in text
        for word in ("refund", "received", "deposit", "cashback", "credit", "incoming")
    ):
        return Transaction.TransactionType.CREDIT
    if "payment" in text:
        return (
            Transaction.TransactionType.CREDIT
            if source == "card"
            else Transaction.TransactionType.DEBIT
        )
    if any(
        word in text
        for word in (
            "purchase", "sent", "send", "withdraw", "charge", "debit", "outgoing", "sale"
        )
    ):
        return Transaction.TransactionType.DEBIT
    return None


def parse_statement(content, *, positive_amount, source="other"):
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("This CSV is not UTF-8 encoded. Export it as CSV UTF-8 and try again.") from error
    try:
        reader = csv.reader(io.StringIO(decoded, newline=""))
        headers = next(reader, None)
        if not headers:
            raise ValueError("The CSV is empty.")
        columns = _columns(headers)
        amount_columns = {"amount", "debit", "credit"} & columns.keys()
        if "date" not in columns or not amount_columns:
            raise ValueError(
                "Could not identify a date and amount column. Use a statement with Date and Amount columns."
            )

        rows, errors, skipped = [], [], 0
        occurrences = {}
        for row_number, raw in enumerate(reader, start=2):
            if not any(cell.strip() for cell in raw):
                continue
            if row_number > MAX_ROWS + 1:
                raise ValueError(f"Statements are limited to {MAX_ROWS} rows per import.")
            try:
                def value(field):
                    index = columns.get(field)
                    return raw[index].strip() if index is not None and index < len(raw) else ""

                status = value("status").casefold()
                if status in IGNORED_STATUSES:
                    skipped += 1
                    continue
                date_value = _parse_date(value("date"))
                description = value("description") or value("type") or "Imported transaction"
                if ("debit" in columns and value("debit")) or (
                    "credit" in columns and value("credit")
                ):
                    debit = _parse_amount(value("debit"), allow_zero=True) if value("debit") else Decimal("0")
                    credit = _parse_amount(value("credit"), allow_zero=True) if value("credit") else Decimal("0")
                    if debit and credit:
                        raise ValueError("A row cannot contain both debit and credit amounts.")
                    amount = abs(debit or credit)
                    transaction_type = (
                        Transaction.TransactionType.DEBIT if debit else Transaction.TransactionType.CREDIT
                    )
                    if amount == 0:
                        raise ValueError("Amount must be a non-zero number.")
                else:
                    amount_field = "amount" if "amount" in columns else (
                        "debit" if "debit" in columns else "credit"
                    )
                    signed_amount = _parse_amount(value(amount_field))
                    explicit = _explicit_type(value("type"), source)
                    transaction_type = explicit or (
                        Transaction.TransactionType.DEBIT
                        if (signed_amount > 0) == (positive_amount == "spending")
                        else Transaction.TransactionType.CREDIT
                    )
                    amount = abs(signed_amount)
                normalized = (
                    date_value.isoformat(),
                    description.strip()[:255],
                    str(amount),
                    transaction_type,
                    value("category").strip()[:100],
                    tuple(cell.strip() for cell in raw),
                )
                occurrence = occurrences.get(normalized, 0)
                occurrences[normalized] = occurrence + 1
                fingerprint = hmac.new(
                    settings.SECRET_KEY.encode("utf-8"),
                    repr(normalized + (occurrence,)).encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                rows.append(
                    {
                        "date": date_value.isoformat(),
                        "description": description.strip()[:255],
                        "amount": str(amount),
                        "transaction_type": transaction_type,
                        "category": value("category").strip()[:100],
                        "fingerprint": fingerprint,
                    }
                )
            except (ValueError, IndexError) as error:
                errors.append(f"Row {row_number}: {error}")
                if len(errors) >= 20:
                    errors.append("Further row errors are not shown.")
                    break
        return {"rows": rows, "errors": errors, "skipped": skipped}
    except csv.Error as error:
        raise ValueError("The statement CSV could not be read. Check its formatting.") from error


@transaction.atomic
def commit_statement(user, account, rows):
    account = Account.objects.select_for_update().get(pk=account.pk, user=user)
    if account.is_bank_linked:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Bank-linked accounts are updated by bank sync.")
    created = 0
    balance_delta = Decimal("0")
    changed_groups = set()
    for row in rows:
        fingerprint = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            f"{account.pk}:{row['fingerprint']}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        category = None
        if row["category"]:
            category = Category.objects.filter(
                category_name__iexact=row["category"]
            ).first()
            if category is None:
                category = Category.objects.create(category_name=row["category"])
        entry, was_created = Transaction.objects.get_or_create(
            import_fingerprint=fingerprint,
            defaults={
                "account": account,
                "transaction_date": row["date"],
                "amount": Decimal(row["amount"]),
                "transaction_type": row["transaction_type"],
                "description": row["description"],
                "category": category,
            },
        )
        if was_created:
            created += 1
            if entry.category_id:
                changed_groups.add((entry.category_id, entry.transaction_date))
            balance_delta += (
                -entry.amount
                if entry.transaction_type == Transaction.TransactionType.DEBIT
                else entry.amount
            )
    Account.objects.filter(pk=account.pk, user=user).update(
        current_balance=F("current_balance") + balance_delta
    )
    return created, changed_groups
