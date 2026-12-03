from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .models import Account
from .notifications import update_budget_email_alerts
from .statement_imports import StatementUploadForm, commit_statement, parse_statement

PREVIEW_KEY = "statement_import_preview"


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def statement_import(request):
    preview = None
    form = StatementUploadForm(user=request.user)

    if request.method == "POST" and request.POST.get("action") == "confirm":
        staged = request.session.get(PREVIEW_KEY)
        if (
            not staged
            or staged.get("user_id") != request.user.pk
            or staged.get("created_at", 0) < timezone.now().timestamp() - 1800
        ):
            request.session.pop(PREVIEW_KEY, None)
            messages.error(request, "That import preview expired. Upload the statement again.")
            return redirect("finance:statement-import")
        if staged["errors"]:
            messages.error(request, "Fix the statement rows with errors and upload the CSV again.")
            return redirect("finance:statement-import")
        account = get_object_or_404(
            Account, pk=staged["account_id"], user=request.user
        )
        with transaction.atomic():
            count, changed_groups = commit_statement(request.user, account, staged["rows"])
        request.session.pop(PREVIEW_KEY, None)
        if not update_budget_email_alerts(request.user, changed_groups):
            messages.warning(
                request,
                "Some transactions were imported, but a budget alert email could not be sent. Check the email settings in Render.",
            )
        messages.success(
            request,
            f"Imported {count} transaction{'s' if count != 1 else ''} into {account.account_name}. "
            "Previously imported rows were skipped.",
        )
        return redirect("finance:transactions")

    if request.method == "POST":
        form = StatementUploadForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            try:
                parsed = parse_statement(
                    form.cleaned_data["file"].read(),
                    positive_amount=form.cleaned_data["positive_amount"],
                    source=form.cleaned_data["source"],
                )
            except ValueError as error:
                form.add_error("file", str(error))
            else:
                staged = {
                    **parsed,
                    "user_id": request.user.pk,
                    "account_id": form.cleaned_data["account"].pk,
                    "account_name": form.cleaned_data["account"].account_name,
                    "currency": form.cleaned_data["account"].currency,
                    "source": form.cleaned_data["source"],
                    "created_at": timezone.now().timestamp(),
                }
                request.session[PREVIEW_KEY] = staged
                preview = staged

    if preview is None:
        staged = request.session.get(PREVIEW_KEY)
        if (
            staged
            and staged.get("user_id") == request.user.pk
            and staged.get("created_at", 0) >= timezone.now().timestamp() - 1800
        ):
            preview = staged
        elif staged:
            request.session.pop(PREVIEW_KEY, None)

    return render(
        request,
        "members/statement_import.html",
        {
            "page_title": "Import statement",
            "page_subtitle": "Preview a payment app or card statement before adding transactions.",
            "current_month": timezone.localdate().strftime("%B %Y"),
            "form": form,
            "preview": preview,
        },
    )
