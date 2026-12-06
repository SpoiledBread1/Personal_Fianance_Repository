from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import Account, AccountType, BankConnection, Budget, Category, Holding, MemberProfile, RecurringTransaction, Transaction
from .tests_investments import quote


class AccountRemovalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="owner")
        self.account = Account.objects.create(
            user=self.user, account_type=AccountType.objects.create(type_name="Checking"),
            account_name="Duplicate test account",
        )
        self.url = reverse("finance:account-remove", args=[self.account.pk])
        self.client.force_login(self.user)

    def test_confirmed_removal_deletes_only_target_account_data(self):
        entry = Transaction.objects.create(
            account=self.account, amount=20, transaction_type="debit", transaction_date=date(2026, 12, 1),
        )
        reminder = RecurringTransaction.objects.create(
            user=self.user, account=self.account, description="Bill", amount=30, transaction_type="debit",
            frequency="monthly", next_date=date(2026, 12, 15),
        )
        other = Account.objects.create(
            user=self.user, account_type=self.account.account_type, account_name="Keep this account",
        )
        confirm = self.client.get(self.url)
        self.assertContains(confirm, "1 transaction")
        self.assertContains(confirm, "1 recurring reminder")
        self.assertTrue(Account.objects.filter(pk=self.account.pk).exists())
        self.assertRedirects(self.client.post(self.url), reverse("finance:balances"))
        self.assertFalse(Account.objects.filter(pk=self.account.pk).exists())
        self.assertFalse(Transaction.objects.filter(pk=entry.pk).exists())
        self.assertFalse(RecurringTransaction.objects.filter(pk=reminder.pk).exists())
        self.assertTrue(Account.objects.filter(pk=other.pk).exists())

    def test_active_linked_account_must_be_disconnected_first(self):
        bank = BankConnection.objects.create(user=self.user, environment="sandbox", item_id="test-item")
        self.account.bank_connection = bank
        self.account.bank_account_id = "linked"
        self.account.save()
        self.assertRedirects(self.client.post(self.url), reverse("finance:balances"))
        self.assertTrue(Account.objects.filter(pk=self.account.pk).exists())
        bank.active = False
        bank.save(update_fields=["active"])
        self.assertRedirects(self.client.post(self.url), reverse("finance:balances"))
        self.assertFalse(Account.objects.filter(pk=self.account.pk).exists())
        self.assertFalse(BankConnection.objects.filter(pk=bank.pk).exists())

    def test_removing_spending_resets_an_affected_budget_without_email(self):
        category = Category.objects.create(category_name="Groceries")
        MemberProfile.objects.create(user=self.user, bank_name="", email_budget_alerts=True)
        budget = Budget.objects.create(
            user=self.user, category=category, amount=50, alert_sent=True,
            period_start=date(2026, 12, 1), period_end=date(2026, 12, 31),
        )
        Transaction.objects.create(
            account=self.account, category=category, amount=60, transaction_type="debit",
            transaction_date=date(2026, 12, 1),
        )
        with patch("members.notifications.send_mail") as email:
            self.assertRedirects(self.client.post(self.url), reverse("finance:balances"))
        email.assert_not_called()
        budget.refresh_from_db()
        self.assertFalse(budget.alert_sent)

    def test_removal_during_a_lock_conflict_leaves_data_untouched(self):
        class PostgreSQLLockUnavailable(Exception):
            sqlstate = "55P03"

        busy = OperationalError("Lock unavailable")
        busy.__cause__ = PostgreSQLLockUnavailable()
        with patch.object(Account, "delete", side_effect=busy):
            result = self.client.post(self.url, follow=True)
        self.assertContains(result, "Nothing was removed")
        self.assertTrue(Account.objects.filter(pk=self.account.pk).exists())

    def test_removal_requires_ownership_and_csrf(self):
        secure_client = Client(enforce_csrf_checks=True)
        secure_client.force_login(self.user)
        self.assertEqual(secure_client.post(self.url).status_code, 403)
        self.client.force_login(get_user_model().objects.create_user(username="other"))
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertTrue(Account.objects.filter(pk=self.account.pk).exists())


class OverviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="overview")
        self.client.force_login(self.user)

    def account(self, name, balance):
        return Account.objects.create(
            user=self.user, account_type=AccountType.objects.get_or_create(type_name=name)[0],
            account_name=name, current_balance=balance,
        )

    def test_month_changes_flows_and_ranking_but_not_cash_or_recent_activity(self):
        checking = self.account("Checking", "100")
        self.account("savings", "50")
        self.account("Credit Card", "-35")
        self.account("Investment", "700")
        for day, amount, kind, transfer in [
            (date(2026, 11, 30), 30, "debit", False),
            (date(2026, 11, 15), 45, "credit", False),
            (date(2026, 11, 12), 999, "debit", True),
            (date(2026, 12, 2), 80, "debit", False),
        ]:
            Transaction.objects.create(account=checking, transaction_date=day, amount=amount,
                                       transaction_type=kind, is_transfer=transfer)
        with patch("members.dashboard_views.timezone.localdate", return_value=date(2026, 12, 6)):
            past = self.client.get(reverse("finance:dashboard"), {"month": "2026-11"})
            future = self.client.get(reverse("finance:dashboard"), {"month": "2027-01"})
        self.assertEqual(past.context["monthly_totals"], [{"currency": "USD", "spent": 30, "income": 45}])
        self.assertEqual(past.context["spending_chart"][0]["amount"], Decimal("30"))
        self.assertEqual(past.context["transactions"][0].amount, Decimal("80"))
        self.assertEqual(past.context["available_cash"], Decimal("150"))
        self.assertEqual(future.context["selected_month"], "2026-12")
        self.assertEqual(future.context["available_cash"], Decimal("150"))

    @override_settings(FINNHUB_API_KEY="fake")
    def test_overview_portfolio_fetches_quotes_without_company_news(self):
        Holding.objects.create(user=self.user, symbol="AAPL", name="Apple", shares=2)
        with patch("members.market_data_views.load_market_content", return_value=({"AAPL": quote("AAPL")}, [], [])) as load:
            response = self.client.get(reverse("finance:market-data"), {"summary": 1})
        load.assert_called_once_with(["AAPL"], [])
        self.assertEqual(set(response.json()), {"summary"})
        self.assertEqual(response.json()["summary"]["market_value"], "400.00")
