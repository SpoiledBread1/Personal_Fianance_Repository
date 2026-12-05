import calendar
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import RecurringTransactionForm
from .models import Account, RecurringTransaction, Transaction
from .notifications import budget_groups, update_budget_email_alerts


def _next_occurrence(entry):
    current = entry.next_date
    if entry.frequency == RecurringTransaction.Frequency.WEEKLY:
        return current + timedelta(days=7)
    if entry.frequency == RecurringTransaction.Frequency.BIWEEKLY:
        return current + timedelta(days=14)
    if entry.frequency == RecurringTransaction.Frequency.YEARLY:
        year, month = current.year + 1, current.month
    else:
        year, month = current.year + (current.month == 12), current.month % 12 + 1
    return current.replace(
        year=year,
        month=month,
        day=min(entry.anchor_day or current.day, calendar.monthrange(year, month)[1]),
    )


@login_required
def recurring(request):
    form = RecurringTransactionForm(
        request.POST if request.method == "POST" else None,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Recurring reminder added.")
        return redirect("finance:recurring")

    return render(
        request,
        "members/recurring.html",
        {
            "page_title": "Recurring",
            "page_subtitle": "Plan regular bills and income; nothing is posted automatically.",
            "current_month": timezone.localdate().strftime("%B %Y"),
            "form": form,
            "entries": RecurringTransaction.objects.filter(
                user=request.user, active=True
            ).select_related("account", "category"),
            "today": timezone.localdate(),
        },
    )


@login_required
@require_POST
def recurring_record(request, pk):
    with transaction.atomic():
        entry = get_object_or_404(
            RecurringTransaction.objects.select_for_update().select_related("account"),
            user=request.user,
            pk=pk,
            active=True,
        )
        today = timezone.localdate()
        if entry.next_date > today:
            messages.error(request, "That recurring entry is not due yet.")
            return redirect("finance:recurring")

        occurrence_date = entry.next_date
        account = get_object_or_404(
            Account.objects.select_for_update(),
            pk=entry.account_id,
            user=request.user,
        )
        if account.is_bank_linked:
            messages.error(request, "This account is bank-linked. Sync it instead of recording a duplicate payment.")
            return redirect("finance:recurring")
        created = Transaction.objects.create(
            account=account,
            category=entry.category,
            transaction_date=occurrence_date,
            amount=entry.amount,
            transaction_type=entry.transaction_type,
            description=entry.description,
        )
        balance_delta = (
            -created.amount
            if created.transaction_type == Transaction.TransactionType.DEBIT
            else created.amount
        )
        Account.objects.filter(pk=account.pk, user=request.user).update(
            current_balance=F("current_balance") + balance_delta
        )
        entry.next_date = _next_occurrence(entry)
        entry.save(update_fields=("next_date",))

    if not update_budget_email_alerts(
        request.user, budget_groups(created.category_id, created.transaction_date)
    ):
        messages.warning(
            request,
            "Transaction recorded, but a budget alert email could not be sent. Check the email settings in Render.",
        )
    messages.success(request, "Scheduled transaction recorded.")
    return redirect("finance:recurring")


@login_required
@require_POST
def recurring_delete(request, pk):
    entry = get_object_or_404(
        RecurringTransaction, user=request.user, pk=pk
    )
    entry.delete()
    messages.success(request, "Recurring reminder removed.")
    return redirect("finance:recurring")
