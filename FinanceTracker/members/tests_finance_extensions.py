import calendar
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Account,
    AccountType,
    Budget,
    Category,
    Holding,
    NetWorthSnapshot,
    RecurringTransaction,
    Transaction,
)
from .statement_imports import parse_statement
from .recurring_views import _next_occurrence


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class FinanceExtensionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="extension-user", password="Strong-test-password-123!"
        )
        self.account_type = AccountType.objects.create(type_name="Checking")
        self.account = Account.objects.create(
            user=self.user,
            account_type=self.account_type,
            account_name="PayPal",
            current_balance=Decimal("100.00"),
        )
        self.client.force_login(self.user)

    def upload_csv(self, content):
        return SimpleUploadedFile("statement.csv", content.encode("utf-8"), content_type="text/csv")

    def test_import_and_recurring_pages_render(self):
        import_response = self.client.get(reverse("finance:statement-import"))
        recurring_response = self.client.get(reverse("finance:recurring"))

        self.assertContains(import_response, "Preview statement")
        self.assertContains(import_response, "PayPal")
        self.assertContains(recurring_response, "Add a recurring reminder")
        self.assertContains(recurring_response, "never sends payments")

    def test_statement_parsing_handles_paypal_venmo_and_card_conventions(self):
        paypal = parse_statement(
            b"Date,Name,Type,Status,Gross,Category\n12/03/2026,Coffee Shop,Payment sent,Completed,-12.50,Dining\n",
            positive_amount="income",
            source="paypal",
        )
        venmo = parse_statement(
            b"Datetime,Note,Type,Status,Amount total\n2026-12-03T11:30:00Z,Lunch,Standard Transfer,Completed,14.25\n",
            positive_amount="income",
            source="venmo",
        )
        card = parse_statement(
            b"Transaction Date,Description,Type,Amount\n12/03/2026,Card payment,Payment,-30.00\n12/03/2026,Groceries,Purchase,42.00\n",
            positive_amount="spending",
            source="card",
        )

        self.assertEqual(paypal["rows"][0]["transaction_type"], "debit")
        self.assertEqual(paypal["rows"][0]["amount"], "12.50")
        self.assertEqual(venmo["rows"][0]["transaction_type"], "credit")
        self.assertEqual(card["rows"][0]["transaction_type"], "credit")
        self.assertEqual(card["rows"][1]["transaction_type"], "debit")

    def test_statement_parser_supports_debit_credit_columns_and_ignores_pending_rows(self):
        parsed = parse_statement(
            b"Date,Description,Debit,Credit,Status\n"
            b"12/03/2026,Bookstore,18.00,0.00,Completed\n"
            b"12/03/2026,Refund,0.00,4.00,Completed\n"
            b"12/03/2026,Pending charge,5.00,0.00,Pending\n",
            positive_amount="spending",
        )

        self.assertEqual(len(parsed["rows"]), 2)
        self.assertEqual(parsed["skipped"], 1)
        self.assertEqual(
            [row["transaction_type"] for row in parsed["rows"]],
            ["debit", "credit"],
        )

    def test_statement_import_preview_commit_and_duplicate_protection(self):
        url = reverse("finance:statement-import")
        payload = {
            "source": "paypal",
            "account": str(self.account.pk),
            "positive_amount": "income",
            "file": self.upload_csv(
                "Date,Name,Type,Status,Gross,Category\n"
                "12/03/2026,Coffee Shop,Payment sent,Completed,-12.50,Dining\n"
            ),
        }
        response = self.client.post(url, payload)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review import")
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(self.account.current_balance, Decimal("100.00"))

        self.client.post(url, {"action": "confirm"})
        self.account.refresh_from_db()
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(self.account.current_balance, Decimal("87.50"))

        self.client.post(url, payload)
        self.client.post(url, {"action": "confirm"})
        self.account.refresh_from_db()
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(self.account.current_balance, Decimal("87.50"))

    def test_statement_import_rejects_an_account_owned_by_another_user(self):
        other = get_user_model().objects.create_user(username="other", password="Strong-test-password-123!")
        foreign = Account.objects.create(
            user=other,
            account_type=self.account_type,
            account_name="Private",
        )
        response = self.client.post(
            reverse("finance:statement-import"),
            {
                "source": "card",
                "account": foreign.pk,
                "positive_amount": "spending",
                "file": self.upload_csv("Date,Amount\n12/03/2026,2.00\n"),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")
        self.assertEqual(Transaction.objects.count(), 0)

    def test_recurring_reminder_records_only_after_user_confirmation(self):
        today = timezone.localdate()
        reminder = RecurringTransaction.objects.create(
            user=self.user,
            account=self.account,
            amount=Decimal("25.00"),
            transaction_type=Transaction.TransactionType.DEBIT,
            description="Internet",
            frequency=RecurringTransaction.Frequency.MONTHLY,
            next_date=today,
        )
        self.assertEqual(Transaction.objects.count(), 0)

        response = self.client.post(
            reverse("finance:recurring-record", args=[reminder.pk])
        )

        self.assertRedirects(response, reverse("finance:recurring"))
        self.assertEqual(Transaction.objects.count(), 1)
        self.account.refresh_from_db()
        reminder.refresh_from_db()
        self.assertEqual(self.account.current_balance, Decimal("75.00"))
        self.assertGreater(reminder.next_date, today)

    def test_monthly_recurring_date_keeps_end_of_month_anchor(self):
        reminder = RecurringTransaction(
            user=self.user,
            account=self.account,
            amount=Decimal("10.00"),
            transaction_type=Transaction.TransactionType.DEBIT,
            description="Rent",
            frequency=RecurringTransaction.Frequency.MONTHLY,
            next_date=date(2026, 1, 31),
            anchor_day=31,
        )

        february = _next_occurrence(reminder)
        reminder.next_date = february

        self.assertEqual(february, date(2026, 2, 28))
        self.assertEqual(_next_occurrence(reminder), date(2026, 3, 31))

    def test_balance_snapshot_is_currency_scoped(self):
        url = reverse("finance:balances")
        response = self.client.post(url)

        self.assertRedirects(response, url)
        snapshot = NetWorthSnapshot.objects.get(user=self.user, currency="USD")
        self.assertEqual(snapshot.account_total, Decimal("100.00"))
        self.assertEqual(snapshot.investment_total, Decimal("0"))

    def test_dashboard_spending_and_budgets_are_separated_by_currency(self):
        today = timezone.localdate()
        eur_account = Account.objects.create(
            user=self.user,
            account_type=self.account_type,
            account_name="Euro card",
            currency="EUR",
        )
        category = Category.objects.create(category_name="Dining")
        for account, amount in ((self.account, "20.00"), (eur_account, "30.00")):
            Transaction.objects.create(
                account=account,
                category=category,
                transaction_date=today,
                amount=Decimal(amount),
                transaction_type=Transaction.TransactionType.DEBIT,
            )
            Budget.objects.create(
                user=self.user,
                category=category,
                currency=account.currency,
                amount=Decimal("100.00"),
                period_start=today.replace(day=1),
                period_end=today,
            )

        response = self.client.get(reverse("finance:dashboard"))

        spending = {
            entry["currency"]: entry["spent"]
            for entry in response.context["monthly_totals"]
        }
        budgets = self.client.get(reverse("finance:budgets"))
        remaining = {
            entry["currency"]: entry["limit"] - entry["spent"]
            for entry in budgets.context["current_budget_totals"]
        }
        self.assertEqual(spending, {"EUR": Decimal("30.00"), "USD": Decimal("20.00")})
        self.assertEqual(remaining, {"EUR": Decimal("70.00"), "USD": Decimal("80.00")})

    def test_budget_page_projects_period_spend_from_current_pace(self):
        today = timezone.localdate()
        category = Category.objects.create(category_name="Utilities")
        Budget.objects.create(
            user=self.user,
            category=category,
            amount=Decimal("100.00"),
            period_start=today.replace(day=1),
            period_end=today.replace(
                day=calendar.monthrange(today.year, today.month)[1]
            ),
        )
        Transaction.objects.create(
            account=self.account,
            category=category,
            transaction_date=today,
            amount=Decimal("10.00"),
            transaction_type=Transaction.TransactionType.DEBIT,
        )

        response = self.client.get(reverse("finance:budgets"))

        expected = Decimal("10.00") * calendar.monthrange(today.year, today.month)[1] / today.day
        self.assertEqual(response.context["budgets"][0]["projected"], expected)

    @override_settings(FINNHUB_API_KEY="test")
    @patch("members.market_data_views.load_market_content")
    def test_market_summary_reports_unrealized_return_when_cost_basis_exists(self, load_content):
        holding = Holding.objects.create(
            user=self.user,
            symbol="TEST",
            name="Test Corp",
            shares=Decimal("2"),
            cost_basis=Decimal("100.00"),
        )
        load_content.return_value = (
            {
                holding.symbol: {
                    "price": "60",
                    "change": "2",
                    "change_percent": "3.45",
                    "quote_at": timezone.now().isoformat(),
                    "stale": False,
                }
            },
            [],
            [],
        )

        response = self.client.get(reverse("finance:market-data"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["summary"]["market_value"], "120.00")
        self.assertEqual(response.json()["summary"]["unrealized_gain"], "20.00")
        self.assertEqual(response.json()["holdings"][0]["cost_basis"], "100.00")
