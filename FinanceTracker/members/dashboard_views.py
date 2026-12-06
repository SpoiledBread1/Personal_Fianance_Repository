import re
import calendar
from datetime import timedelta
from decimal import Decimal
from math import cos, radians, sin

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.db.models import Case, Count, DecimalField, F, Max, Q, Sum, When
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_http_methods
from django.core.paginator import Paginator

from .forms import AccountForm, BudgetForm, TransactionForm
from .brokerage import connections_for
from .models import (
    Account,
    BankConnection,
    Budget,
    Holding,
    NetWorthSnapshot,
    RecurringTransaction,
    Transaction,
    WatchlistEntry,
)
from .notifications import budget_groups, update_budget_email_alerts
from .market_data import MarketDataError, load_market_content


SPENDING_CHART_COLORS = (
    "#d8bd82",
    "#9fbf9b",
    "#91b7c1",
    "#c69c8a",
    "#a99bc9",
    "#d28b9a",
    "#aeb7bd",
)


def _pie_slice_path(start_angle, end_angle, full_circle=False):
    if full_circle:
        return "M 100 10 A 90 90 0 1 1 100 190 A 90 90 0 1 1 100 10 Z"

    start_x = 100 + 90 * cos(radians(start_angle))
    start_y = 100 + 90 * sin(radians(start_angle))
    end_x = 100 + 90 * cos(radians(end_angle))
    end_y = 100 + 90 * sin(radians(end_angle))
    large_arc = 1 if end_angle - start_angle > 180 else 0
    return (
        f"M 100 100 L {start_x:.3f} {start_y:.3f} "
        f"A 90 90 0 {large_arc} 1 {end_x:.3f} {end_y:.3f} Z"
    )


@login_required
def dashboard(request):
    transaction_form = TransactionForm(user=request.user)
    account_form = AccountForm()
    budget_form = BudgetForm(user=request.user)
    requested_dialog = request.GET.get("dialog", "")
    open_dialog = (
        requested_dialog
        if requested_dialog in {
            "transaction-dialog",
            "account-dialog",
            "budget-dialog",
        }
        else ""
    )
    if request.method == "POST":
        if request.POST.get("action") == "transaction":
            transaction_form = TransactionForm(request.POST, user=request.user)
            if transaction_form.is_valid():
                with transaction.atomic():
                    entry = transaction_form.save()
                    balance_change = entry.amount
                    if entry.transaction_type == Transaction.TransactionType.DEBIT:
                        balance_change = -balance_change
                    Account.objects.filter(
                        pk=entry.account_id, user=request.user
                    ).update(current_balance=F("current_balance") + balance_change)
                if not update_budget_email_alerts(
                    request.user,
                    budget_groups(entry.category_id, entry.transaction_date),
                ):
                    messages.warning(
                        request,
                        "Transaction saved, but a budget alert email could not be sent. Check the email settings in Render.",
                    )
                messages.success(request, "Transaction added.")
                return redirect("finance:dashboard")
            open_dialog = "transaction-dialog"
        elif request.POST.get("action") == "account":
            account_form = AccountForm(request.POST)
            if account_form.is_valid():
                with transaction.atomic():
                    account_form.save(request.user)
                messages.success(request, "Account added.")
                return redirect("finance:dashboard")
            open_dialog = "account-dialog"
        elif request.POST.get("action") == "budget":
            budget_form = BudgetForm(request.POST, user=request.user)
            if budget_form.is_valid():
                with transaction.atomic():
                    budget_form.save()
                messages.success(request, "Budget added.")
                return redirect("finance:dashboard")
            open_dialog = "budget-dialog"

    today = timezone.localdate()
    month_start = today.replace(day=1)
    user_accounts = Account.objects.filter(user=request.user)
    user_transactions = Transaction.objects.filter(account__user=request.user)

    transactions = user_transactions.select_related(
        "category", "payee", "account"
    ).order_by("-transaction_date", "-created_at", "-pk")
    transaction_page = Paginator(transactions, 6).get_page(request.GET.get("page"))
    transactions = transaction_page.object_list
    budgets = []
    for budget in Budget.objects.filter(
        user=request.user, period_start__lte=today, period_end__gte=today
    ).select_related("category"):
        spent = user_transactions.filter(
            category=budget.category,
            account__currency=budget.currency,
            transaction_type=Transaction.TransactionType.DEBIT,
            transaction_date__range=(budget.period_start, budget.period_end),
        ).filter(is_transfer=False).aggregate(total=Sum("amount"))["total"] or 0
        percent = min(round((spent / budget.amount) * 100), 100) if budget.amount else 0
        budgets.append(
            {
                "name": budget.category.category_name,
                "currency": budget.currency,
                "spent": spent,
                "limit": budget.amount,
                "percent": percent,
                "remaining": max(budget.amount - spent, 0),
            }
        )

    monthly_rows = list(
        user_transactions.filter(
            is_transfer=False,
            transaction_type=Transaction.TransactionType.DEBIT,
            transaction_date__gte=month_start,
            transaction_date__lte=today,
        )
        .values("account__currency", "category__category_name")
        .annotate(total=Sum("amount"))
        .order_by("account__currency", "-total")
    )
    monthly_spending_totals = {}
    spending_charts = []
    previous_month_start = (month_start - timedelta(days=1)).replace(day=1)
    month_totals = {}
    previous_month_end = previous_month_start.replace(
        day=min(
            today.day,
            calendar.monthrange(previous_month_start.year, previous_month_start.month)[1],
        )
    )
    for period, start_date, end_date in (
        ("previous", previous_month_start, previous_month_end),
        ("current", month_start, today),
    ):
        for row in (
            user_transactions.filter(
                is_transfer=False,
                transaction_date__gte=start_date,
                transaction_date__lte=end_date,
            )
            .values("account__currency", "transaction_type")
            .annotate(total=Sum("amount"))
        ):
            currency = row["account__currency"]
            totals = month_totals.setdefault(
                currency,
                {
                    "currency": currency,
                    "current_spending": 0,
                    "previous_spending": 0,
                    "current_income": 0,
                    "previous_income": 0,
                    "has_prior_spending": False,
                },
            )
            label = "spending" if row["transaction_type"] == "debit" else "income"
            totals[f"{period}_{label}"] = row["total"]
            if period == "previous" and label == "spending":
                totals["has_prior_spending"] = row["total"] != 0
    for currency in sorted({row["account__currency"] for row in monthly_rows}):
        category_spending = [
            row for row in monthly_rows if row["account__currency"] == currency
        ]
        monthly_total = sum((item["total"] for item in category_spending), 0)
        monthly_spending_totals[currency] = monthly_total
        chart_segments = []
        start_angle = -90
        for index, item in enumerate(category_spending):
            share = float(item["total"] / monthly_total) if monthly_total else 0
            end_angle = start_angle + share * 360
            chart_segments.append(
                {
                    "name": item["category__category_name"] or "Uncategorized",
                    "amount": item["total"],
                    "percent": round(share * 100),
                    "color": SPENDING_CHART_COLORS[index % len(SPENDING_CHART_COLORS)],
                    "path": _pie_slice_path(
                        start_angle,
                        end_angle,
                        full_circle=len(category_spending) == 1,
                    ),
                }
            )
            start_angle = end_angle
        spending_charts.append(
            {"currency": currency, "total": monthly_total, "segments": chart_segments}
        )
    month_comparison = []
    for currency, totals in sorted(month_totals.items()):
        previous = totals["previous_spending"]
        current = totals["current_spending"]
        change_percent = (
            round(float((current - previous) / previous) * 100, 1)
            if previous
            else None
        )
        month_comparison.append(
            {
                **totals,
                "spending_change_percent": change_percent,
                "current_net_flow": (
                    totals["current_income"] - totals["current_spending"]
                ),
                "previous_net_flow": (
                    totals["previous_income"] - totals["previous_spending"]
                ),
            }
        )
    budget_remaining_totals = {}
    for budget in budgets:
        budget_remaining_totals[budget["currency"]] = (
            budget_remaining_totals.get(budget["currency"], 0) + budget["remaining"]
        )
    credit_card_balances = list(user_accounts.filter(
        Q(account_type__type_name__icontains="credit")
        | Q(account_type__type_name__icontains="card")
    ).values("currency").annotate(total=Sum(Case(
        When(bank_account_id__isnull=False, then=-F("current_balance")),
        default=F("current_balance"), output_field=DecimalField(),
    ))).order_by("currency"))
    cash_totals = list(
        user_accounts.values("currency")
        .annotate(total=Sum("current_balance"))
        .order_by("currency")
    )

    context = {
        "holdings": Holding.objects.filter(user=request.user),
        "holding_preview": Holding.objects.filter(user=request.user).order_by("symbol")[:4],
        "watchlist_entries": WatchlistEntry.objects.filter(user=request.user),
        "accounts": user_accounts.select_related("account_type"),
        "cash_totals": cash_totals,
        "available_cash_by_currency": cash_totals,
        "transactions": transactions,
        "transaction_page": transaction_page,
        "budgets": budgets,
        "monthly_spending_totals": [
            {"currency": currency, "total": total}
            for currency, total in monthly_spending_totals.items()
        ],
        "budget_remaining_totals": [
            {"currency": currency, "total": total}
            for currency, total in budget_remaining_totals.items()
        ],
        "credit_card_balances": credit_card_balances,
        "upcoming_recurring": RecurringTransaction.objects.filter(
            user=request.user,
            active=True,
            next_date__lte=today + timedelta(days=31),
        ).select_related("account")[:5],
        "available_cash": user_accounts.filter(currency="USD").aggregate(
            total=Sum("current_balance")
        )["total"] or 0,
        "monthly_spending": monthly_spending_totals.get("USD", 0),
        "spending_chart": next(
            (chart["segments"] for chart in spending_charts if chart["currency"] == "USD"),
            [],
        ),
        "spending_charts": spending_charts,
        "month_comparison": month_comparison,
        "budget_remaining": budget_remaining_totals.get("USD", 0),
        "credit_card_balance": next(
            (row["total"] for row in credit_card_balances if row["currency"] == "USD"),
            0,
        ),
        "current_month": today.strftime("%B %Y"),
        "transaction_form": transaction_form,
        "account_form": account_form,
        "budget_form": budget_form,
        "open_dialog": open_dialog,
    }
    return render(request, "members/dashboard.html", context)


@login_required
def transactions(request):
    entries = Transaction.objects.filter(account__user=request.user).select_related(
        "account", "category", "payee"
    )
    current_year = timezone.localdate().year
    years = sorted(
        {
            current_year,
            *(transaction_date.year for transaction_date in entries.dates("transaction_date", "year")),
        },
        reverse=True,
    )

    selected_year = request.GET.get("year", str(current_year))
    if selected_year == "all":
        year_value = None
    elif re.fullmatch(r"\d{4}", selected_year) and int(selected_year) in years:
        year_value = int(selected_year)
    else:
        selected_year = str(current_year)
        year_value = current_year

    transaction_type = request.GET.get("type", "")
    if transaction_type not in dict(Transaction.TransactionType.choices):
        transaction_type = ""
    account_id = request.GET.get("account", "")
    user_account_ids = set(
        Account.objects.filter(user=request.user).values_list("pk", flat=True)
    )
    if not re.fullmatch(r"\d{1,10}", account_id) or int(account_id) not in user_account_ids:
        account_id = ""
    category_id = request.GET.get("category", "")
    user_category_ids = set(
        entries.exclude(category=None).values_list("category_id", flat=True)
    )
    if not re.fullmatch(r"\d{1,10}", category_id) or int(category_id) not in user_category_ids:
        category_id = ""

    start_date = request.GET.get("start", "").strip()
    end_date = request.GET.get("end", "").strip()
    try:
        parsed_start = parse_date(start_date) if start_date else None
    except ValueError:
        parsed_start = None
    try:
        parsed_end = parse_date(end_date) if end_date else None
    except ValueError:
        parsed_end = None
    filter_error = ""
    if start_date and parsed_start is None:
        filter_error = "Enter a valid start date."
        start_date = ""
    if end_date and parsed_end is None:
        filter_error = "Enter a valid end date."
        end_date = ""
    if parsed_start and parsed_end and parsed_start > parsed_end:
        filter_error = "The start date must be on or before the end date."
        parsed_start = parsed_end = None
        start_date = end_date = ""

    search = request.GET.get("q", "").strip()[:100]
    filtered_entries = entries
    if year_value is not None:
        filtered_entries = filtered_entries.filter(transaction_date__year=year_value)
    if transaction_type:
        filtered_entries = filtered_entries.filter(transaction_type=transaction_type)
    if account_id:
        filtered_entries = filtered_entries.filter(account_id=account_id)
    if category_id:
        filtered_entries = filtered_entries.filter(category_id=category_id)
    if parsed_start:
        filtered_entries = filtered_entries.filter(transaction_date__gte=parsed_start)
    if parsed_end:
        filtered_entries = filtered_entries.filter(transaction_date__lte=parsed_end)
    if search:
        filtered_entries = filtered_entries.filter(
            Q(description__icontains=search)
            | Q(payee__payee_name__icontains=search)
            | Q(category__category_name__icontains=search)
        )

    page_obj = Paginator(
        filtered_entries.order_by("-transaction_date", "-created_at", "-pk"), 25
    ).get_page(request.GET.get("page"))
    totals = list(
        filtered_entries.values("account__currency", "transaction_type")
        .annotate(total=Sum("amount"))
        .order_by("account__currency", "transaction_type")
    )
    filter_query = request.GET.copy()
    filter_query.pop("page", None)
    categories = (
        entries.exclude(category=None)
        .values("category_id", "category__category_name")
        .distinct()
        .order_by("category__category_name")
    )
    return render(
        request,
        "members/transactions.html",
        {
            "page_title": "Transactions",
            "page_subtitle": "A complete, searchable history of money in and out.",
            "current_month": timezone.localdate().strftime("%B %Y"),
            "page_obj": page_obj,
            "transactions": page_obj.object_list,
            "years": years,
            "selected_year": selected_year,
            "selected_type": transaction_type,
            "selected_account": account_id,
            "selected_category": category_id,
            "start_date": start_date,
            "end_date": end_date,
            "search": search,
            "filter_error": filter_error,
            "filter_query": filter_query.urlencode(),
            "transaction_types": Transaction.TransactionType.choices,
            "accounts": Account.objects.filter(user=request.user).order_by("account_name"),
            "categories": categories,
            "totals": totals,
        },
    )


@login_required
def budgets(request):
    today = timezone.localdate()
    entries = Transaction.objects.filter(
        account__user=request.user,
        transaction_type=Transaction.TransactionType.DEBIT,
        is_transfer=False,
    )
    budget_rows = []
    for budget in Budget.objects.filter(user=request.user).select_related(
        "category"
    ).order_by("-period_start", "category__category_name"):
        spent = entries.filter(
            category=budget.category,
            account__currency=budget.currency,
            transaction_date__range=(budget.period_start, budget.period_end),
        ).filter(is_transfer=False).aggregate(total=Sum("amount"))["total"] or 0
        period_days = max((budget.period_end - budget.period_start).days + 1, 1)
        elapsed_days = min(max((today - budget.period_start).days + 1, 1), period_days)
        projected = spent * period_days / elapsed_days if budget.period_start <= today else spent
        budget_rows.append(
            {
                "category": budget.category.category_name,
                "currency": budget.currency,
                "period_start": budget.period_start,
                "period_end": budget.period_end,
                "spent": spent,
                "limit": budget.amount,
                "projected": projected,
                "remaining": max(budget.amount - spent, 0),
                "over_budget": max(spent - budget.amount, 0),
                "percent": min(round(spent / budget.amount * 100), 100)
                if budget.amount
                else 0,
                "is_current": budget.period_start <= today <= budget.period_end,
            }
        )
    active_budgets = [budget for budget in budget_rows if budget["is_current"]]
    current_by_currency = {}
    for budget in active_budgets:
        totals = current_by_currency.setdefault(
            budget["currency"], {"currency": budget["currency"], "limit": 0, "spent": 0}
        )
        totals["limit"] += budget["limit"]
        totals["spent"] += budget["spent"]
    return render(
        request,
        "members/budgets.html",
        {
            "page_title": "Budgets",
            "page_subtitle": "Plan a little ahead. See how each category is tracking.",
            "current_month": today.strftime("%B %Y"),
            "budgets": budget_rows,
            "current_budget_count": len(active_budgets),
            "current_limit_total": sum(
                (budget["limit"] for budget in active_budgets if budget["currency"] == "USD"), 0
            ),
            "current_spent_total": sum(
                (budget["spent"] for budget in active_budgets if budget["currency"] == "USD"), 0
            ),
            "current_budget_currencies": sorted(
                {budget["currency"] for budget in active_budgets}
            ),
            "current_budget_totals": list(current_by_currency.values()),
        },
    )


@login_required
def balances(request):
    today = timezone.localdate()
    if request.method == "POST":
        cash_by_currency = {
            row["currency"]: row["total"]
            for row in Account.objects.filter(user=request.user)
            .values("currency")
            .annotate(total=Sum("current_balance"))
        }
        holdings = list(Holding.objects.filter(user=request.user))
        if not cash_by_currency and not holdings:
            messages.info(request, "Add an account or investment before capturing a net worth snapshot.")
            return redirect("finance:balances")
        investment_total = 0
        market_complete = True
        if holdings:
            try:
                quotes, _, _ = load_market_content(
                    list(dict.fromkeys(holding.symbol for holding in holdings)), []
                )
            except MarketDataError:
                quotes = {}
                market_complete = False
            else:
                market_complete = all(
                    quotes.get(holding.symbol)
                    and not quotes[holding.symbol].get("stale", False)
                    for holding in holdings
                )
                if market_complete:
                    investment_total = sum(
                        (
                            Decimal(quotes[holding.symbol]["price"]) * holding.shares
                            for holding in holdings
                        ),
                        Decimal("0"),
                    )
        for currency, account_total in cash_by_currency.items():
            currency_investments = (
                investment_total
                if currency == "USD" and (market_complete or not holdings)
                else (Decimal("0") if currency != "USD" else None)
            )
            NetWorthSnapshot.objects.update_or_create(
                user=request.user,
                snapshot_date=today,
                currency=currency,
                defaults={
                    "account_total": account_total,
                    "investment_total": currency_investments,
                },
            )
        if "USD" not in cash_by_currency and holdings:
            NetWorthSnapshot.objects.update_or_create(
                user=request.user,
                snapshot_date=today,
                currency="USD",
                defaults={
                    "account_total": Decimal("0"),
                    "investment_total": investment_total if market_complete else None,
                },
            )
        if holdings and not market_complete:
            messages.warning(
                request,
                "Cash balances were saved. Investment value is incomplete because one or more live quotes were unavailable.",
            )
        else:
            messages.success(request, "Net worth snapshot saved.")
        return redirect("finance:balances")

    accounts = Account.objects.filter(user=request.user).select_related(
        "account_type"
    ).annotate(
        transaction_count=Count("transactions"),
        last_transaction=Max("transactions__transaction_date"),
    ).order_by("currency", "account_name")
    totals = Account.objects.filter(user=request.user).values("currency").annotate(
        total=Sum("current_balance")
    ).order_by("currency")
    snapshots = NetWorthSnapshot.objects.filter(
        user=request.user, snapshot_date__gte=today - timedelta(days=365)
    ).order_by("-snapshot_date", "currency")
    grouped_snapshots = {}
    for snapshot in snapshots:
        bucket = grouped_snapshots.setdefault(
            snapshot.currency, {"currency": snapshot.currency, "rows": []}
        )
        total = (
            snapshot.account_total + snapshot.investment_total
            if snapshot.investment_total is not None
            else None
        )
        bucket["rows"].append(
            {"date": snapshot.snapshot_date, "total": total, "complete": total is not None}
        )
    snapshot_history = []
    for group in grouped_snapshots.values():
        rows = group["rows"][:12]
        comparable = [abs(row["total"]) for row in rows if row["total"] is not None]
        scale = max(comparable, default=Decimal("0"))
        for row in rows:
            row["width"] = (
                float(abs(row["total"]) / scale * 100)
                if row["total"] is not None and scale
                else 0
            )
        snapshot_history.append({**group, "rows": rows})
    return render(
        request,
        "members/balances.html",
        {
            "bank_connections": BankConnection.objects.filter(user=request.user).order_by("created_at"),
            "page_title": "Balances",
            "page_subtitle": "Your accounts, grouped by currency and activity.",
            "current_month": today.strftime("%B %Y"),
            "accounts": accounts,
            "currency_totals": totals,
            "snapshot_history": snapshot_history,
        },
    )


@login_required
def investments(request):
    return render(
        request,
        "members/investments.html",
        {
            "page_title": "Investments",
            "page_subtitle": "Your portfolio, watchlist, and market headlines.",
            "current_month": timezone.localdate().strftime("%B %Y"),
            "brokerage_connections": connections_for(request.user).order_by("pk"),
            "holdings": Holding.objects.filter(user=request.user),
            "watchlist_entries": WatchlistEntry.objects.filter(user=request.user),
        },
    )


def _balance_effect(entry):
    return -entry.amount if entry.transaction_type == Transaction.TransactionType.DEBIT else entry.amount


@login_required
@require_http_methods(["GET", "POST"])
def transaction_edit(request, pk):
    # Capture the old values before ModelForm validation mutates its instance.
    updated_entry = None
    old_group = None
    with transaction.atomic():
        entries = Transaction.objects.filter(account__user=request.user)
        if request.method == "POST":
            entries = entries.select_for_update(of=("self",))
        entry = get_object_or_404(entries, pk=pk)
        if entry.account.is_bank_linked and not entry.bank_transaction_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("Bank-linked account records are managed by bank sync.")
        old_category_id, old_description = entry.category_id, entry.description
        old_account_id = entry.account_id
        old_effect = _balance_effect(entry)
        old_group = (entry.category_id, entry.transaction_date)
        form = TransactionForm(
            request.POST if request.method == "POST" else None,
            instance=entry,
            user=request.user,
        )
        if request.method == "POST" and form.is_valid():
            # Lock both accounts in a consistent order when moving an entry.
            list(Account.objects.select_for_update().filter(
                pk__in={old_account_id, form.cleaned_data["account"].pk},
                user=request.user,
            ).order_by("pk"))
            updated = form.save()
            if updated.bank_transaction_id:
                updated.bank_category_edited = updated.bank_category_edited or updated.category_id != old_category_id
                updated.bank_description_edited = updated.bank_description_edited or updated.description != old_description
                updated.save(update_fields=["bank_category_edited", "bank_description_edited"])
            changes = {} if updated.bank_transaction_id else {old_account_id: -old_effect}
            if not updated.bank_transaction_id:
                changes[updated.account_id] = changes.get(updated.account_id, 0) + _balance_effect(updated)
            for account_id in sorted(changes):
                Account.objects.filter(pk=account_id, user=request.user).update(
                    current_balance=F("current_balance") + changes[account_id]
                )
            updated_entry = updated
    if updated_entry:
        if not update_budget_email_alerts(
            request.user,
            (old_group, (updated_entry.category_id, updated_entry.transaction_date)),
        ):
            messages.warning(
                request,
                "Transaction updated, but a budget alert email could not be sent. Check the email settings in Render.",
            )
        messages.success(request, "Transaction updated.")
        return redirect("finance:transactions")
    return render(request, "members/transaction_edit.html", {"form": form, "entry": entry})


@login_required
@require_http_methods(["GET", "POST"])
def transaction_delete(request, pk):
    deleted_group = None
    with transaction.atomic():
        entries = Transaction.objects.filter(account__user=request.user)
        if request.method == "POST":
            entries = entries.select_for_update(of=("self",))
        entry = get_object_or_404(entries, pk=pk)
        if entry.bank_transaction_id or entry.account.is_bank_linked:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("Bank-imported transactions cannot be deleted here. Correct them with your bank.")
        if request.method == "POST":
            deleted_group = (entry.category_id, entry.transaction_date)
            Account.objects.filter(pk=entry.account_id, user=request.user).update(
                current_balance=F("current_balance") - _balance_effect(entry)
            )
            entry.delete()
    if deleted_group:
        update_budget_email_alerts(request.user, (deleted_group,), allow_send=False)
        messages.success(request, "Transaction deleted and account balance corrected.")
        return redirect("finance:transactions")
    return render(request, "members/transaction_delete.html", {"entry": entry})
