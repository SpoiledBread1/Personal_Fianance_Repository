"""Offline integration tests: no real bank access and no production trial slots used."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import plaid_client as api
from .forms import RecurringTransactionForm, TransactionForm
from .models import Account, AccountType, BankConnection, Category, Transaction
from .plaid_service import sync_connection
from .plaid_views import SESSION_KEY
from .statement_imports import StatementUploadForm, commit_statement

TEST_KEY = Fernet.generate_key().decode()


def account_row(identifier="bank-account", balance="1000.00", kind="depository", subtype="checking"):
    return {"account_id": identifier, "name": "Everyday checking", "type": kind, "subtype": subtype,
            "mask": "1234", "balances": {"current": balance, "iso_currency_code": "USD"}}


def row(identifier="txn-1", amount="25.00", **extra):
    return {"transaction_id": identifier, "account_id": "bank-account", "date": "2026-11-10",
            "amount": amount, "pending": False, "iso_currency_code": "USD", "name": "Grocer",
            "personal_finance_category": {"primary": "FOOD_AND_DRINK", "detailed": "FOOD_AND_DRINK_GROCERIES"}, **extra}


def page(added=None, modified=None, removed=None, cursor="cursor-1", more=False):
    return {"added": added or [], "modified": modified or [], "removed": removed or [],
            "next_cursor": cursor, "has_more": more}


@override_settings(PLAID_ENV="sandbox", PLAID_CLIENT_ID="test-client", PLAID_SECRET="test-secret",
                   PLAID_TOKEN_ENCRYPTION_KEY=TEST_KEY, PLAID_REDIRECT_URI="https://testserver/bank/link/")
class PlaidIntegrationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="bank-tester", password="test-password")
        self.other = get_user_model().objects.create_user(username="other-tester", password="test-password")
        self.bank = BankConnection.objects.create(user=self.user, environment="sandbox", item_id="item-one",
            institution_id="ins-1", institution_name="Demo bank", access_token_encrypted=api.encrypt_token("test-bank-access"))
        self.client.force_login(self.user)

    def sync(self, *pages, accounts=None):
        with patch.object(api, "call", side_effect=[{"accounts": accounts or [account_row()]}, *(pages or [page()])]) as mocked:
            count = sync_connection(self.bank)
        return count, mocked

    def linked(self):
        self.sync(page([row()]))
        return Account.objects.get(bank_connection=self.bank), Transaction.objects.get(bank_transaction_id="txn-1")

    def test_access_token_is_encrypted_and_roundtrips(self):
        self.assertNotIn("test-bank-access", self.bank.access_token_encrypted)
        self.assertEqual(api.decrypt_token(self.bank.access_token_encrypted), "test-bank-access")

    def test_changed_encryption_key_fails_closed(self):
        with override_settings(PLAID_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode()):
            with self.assertRaises(api.BankError):
                api.decrypt_token(self.bank.access_token_encrypted)

    def test_import_does_not_subtract_history_from_bank_balance(self):
        account, entry = self.linked()
        self.assertEqual(account.current_balance, Decimal("1000.00"))
        self.assertEqual(entry.amount, Decimal("25.00"))
        self.assertEqual(entry.transaction_type, "debit")

    def test_repeated_row_does_not_duplicate(self):
        self.sync(page([row()]))
        count, _ = self.sync(page([row()], cursor="cursor-2"))
        self.assertEqual(count, 0)
        self.assertEqual(Transaction.objects.count(), 1)

    def test_negative_provider_amount_is_income(self):
        self.sync(page([row(amount="-90.00")]))
        entry = Transaction.objects.get()
        self.assertEqual((entry.transaction_type, entry.amount), ("credit", Decimal("90.00")))

    def test_provider_modifications_and_removals(self):
        self.linked()
        self.sync(page(modified=[row(amount="30.00")], cursor="cursor-2"))
        self.assertEqual(Transaction.objects.get().amount, Decimal("30.00"))
        self.sync(page(removed=[{"transaction_id": "txn-1"}], cursor="cursor-3"))
        self.assertFalse(Transaction.objects.exists())

    def test_pending_excluded_then_posted_imported(self):
        self.sync(page([row(pending=True)]))
        self.assertFalse(Transaction.objects.exists())
        self.sync(page([row(identifier="posted-1")], cursor="cursor-2"))
        self.assertEqual(Transaction.objects.count(), 1)

    def test_pages_commit_together(self):
        self.sync(page([row()], cursor="middle", more=True), page([row("txn-2")], cursor="final"))
        self.bank.refresh_from_db()
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertEqual(self.bank.cursor, "final")

    def test_later_page_failure_commits_neither_accounts_nor_transactions(self):
        with patch.object(api, "call", side_effect=[{"accounts": [account_row()]},
                page([row()], cursor="middle", more=True), api.BankError("BANK_UNAVAILABLE")]):
            with self.assertRaises(api.BankError):
                sync_connection(self.bank)
        self.assertFalse(Transaction.objects.exists())
        self.assertFalse(Account.objects.exists())
        self.bank.refresh_from_db()
        self.assertEqual(self.bank.cursor, "")
        self.assertEqual(self.bank.sync_lease, "")

    def test_mutation_restarts_pagination_at_original_cursor(self):
        with patch.object(api, "call", side_effect=[{"accounts": [account_row()]},
                page([row("discarded")], cursor="middle", more=True),
                api.BankError("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
                page([row("correct")], cursor="final")]) as calls:
            sync_connection(self.bank)
        self.assertEqual(list(Transaction.objects.values_list("bank_transaction_id", flat=True)), ["correct"])
        self.assertNotIn("cursor", calls.call_args_list[-1].args[1])

    def test_invalid_row_rolls_back_entire_sync(self):
        with self.assertRaises(api.BankError):
            self.sync(page([row(), row("bad", amount="NaN")]))
        self.assertFalse(Account.objects.exists())
        self.assertFalse(Transaction.objects.exists())

    def test_card_debt_is_negative_in_net_worth(self):
        self.sync(page(), accounts=[account_row(kind="credit", subtype="credit card", balance="200.00")])
        self.assertEqual(Account.objects.get().current_balance, Decimal("-200.00"))

    def test_unsupported_brokerage_is_not_imported_as_cash(self):
        self.sync(page(), accounts=[account_row(kind="investment", subtype="brokerage")])
        self.assertFalse(Account.objects.exists())

    def test_transfer_remains_visible_but_flagged(self):
        self.sync(page([row(personal_finance_category={"primary": "TRANSFER_OUT", "detailed": "TRANSFER_OUT_ACCOUNT_TRANSFER"})]))
        entry = Transaction.objects.get()
        self.assertTrue(entry.is_transfer)
        self.assertEqual(entry.category.category_name, "Transfers")

    def test_active_lease_prevents_overlapping_sync(self):
        self.bank.sync_lease_until = timezone.now() + timedelta(minutes=1)
        self.bank.save()
        with patch.object(api, "call") as call:
            with self.assertRaises(api.BankError) as caught:
                sync_connection(self.bank)
        self.assertEqual(caught.exception.code, "SYNC_BUSY")
        call.assert_not_called()

    def test_wrong_environment_is_not_contacted(self):
        self.bank.environment = "production"
        with patch.object(api, "call") as call:
            with self.assertRaises(api.BankError):
                sync_connection(self.bank)
        call.assert_not_called()

    def test_sync_does_not_touch_other_users_records(self):
        foreign = BankConnection.objects.create(user=self.other, environment="sandbox", item_id="other-item")
        kind = AccountType.objects.create(type_name="Savings")
        account = Account.objects.create(user=self.other, account_type=kind, account_name="Other", bank_connection=foreign, bank_account_id="other-bank-account")
        entry = Transaction.objects.create(account=account, bank_transaction_id="txn-1", transaction_date="2026-11-10", amount=12, transaction_type="debit")
        self.sync(page(removed=[{"transaction_id": "txn-1"}]))
        self.assertTrue(Transaction.objects.filter(pk=entry.pk).exists())

    def test_manual_forms_do_not_offer_linked_accounts(self):
        account, _ = self.linked()
        self.assertNotIn(account, TransactionForm(user=self.user).fields["account"].queryset)
        self.assertNotIn(account, StatementUploadForm(user=self.user).fields["account"].queryset)
        self.assertNotIn(account, RecurringTransactionForm(user=self.user).fields["account"].queryset)

    def test_direct_csv_commit_to_linked_account_is_blocked(self):
        from django.core.exceptions import PermissionDenied
        account, _ = self.linked()
        with self.assertRaises(PermissionDenied):
            commit_statement(self.user, account, [])

    def test_imported_amount_and_date_cannot_be_tampered_with(self):
        account, entry = self.linked()
        response = self.client.post(reverse("finance:transaction-edit", args=[entry.pk]), {
            "account": "999999", "amount": "9999", "transaction_date": "2001-01-01",
            "transaction_type": "credit", "description": "My label", "category_name": "Dining",
        })
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db(); account.refresh_from_db()
        self.assertEqual(entry.amount, Decimal("25.00"))
        self.assertEqual(str(entry.transaction_date), "2026-11-10")
        self.assertEqual(entry.transaction_type, "debit")
        self.assertEqual(entry.description, "My label")
        self.assertEqual(account.current_balance, Decimal("1000.00"))
        self.sync(page(modified=[row(amount="26.00")]))
        entry.refresh_from_db()
        self.assertEqual(entry.description, "My label")
        self.assertEqual(entry.category.category_name, "Dining")
        self.assertEqual(entry.amount, Decimal("26.00"))

    def test_imported_deletion_forbidden(self):
        _, entry = self.linked()
        response = self.client.post(reverse("finance:transaction-delete", args=[entry.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Transaction.objects.filter(pk=entry.pk).exists())

    def test_other_user_cannot_read_or_operate_connection(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("finance:bank-link") + f"?connection={self.bank.pk}").status_code, 404)
        self.assertEqual(self.client.post(reverse("finance:bank-sync", args=[self.bank.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("finance:bank-disconnect", args=[self.bank.pk])).status_code, 404)

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("finance:bank-link")).status_code, 302)

    def test_csrf_required_for_bank_mutations(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        for name, args in [("bank-token", []), ("bank-exchange", []), ("bank-sync", [self.bank.pk]), ("bank-disconnect", [self.bank.pk])]:
            self.assertEqual(client.post(reverse("finance:" + name, args=args)).status_code, 403)

    def test_get_cannot_sync(self):
        self.assertEqual(self.client.get(reverse("finance:bank-sync", args=[self.bank.pk])).status_code, 405)

    def test_bank_ui_renders_without_access_tokens(self):
        response = self.client.get(reverse("finance:balances"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Connect a bank")
        self.assertNotContains(response, self.bank.access_token_encrypted)
        self.assertNotContains(response, "test-bank-access")
        response = self.client.get(reverse("finance:bank-link"))
        self.assertContains(response, "Sandbox")

    def test_malformed_json_rejected(self):
        response = self.client.post(reverse("finance:bank-token"), data="[1]", content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_token_issued_for_logged_in_user_and_correct_products(self):
        with patch.object(api, "call", return_value={"link_token": "link-test"}) as call:
            response = self.client.post(reverse("finance:bank-token"), data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 200)
        data = call.call_args.args[1]
        self.assertEqual(data["user"]["client_user_id"], str(self.user.pk))
        self.assertEqual(data["products"], ["transactions"])
        self.assertNotIn("auth", data["products"])

    def test_exchange_requires_issued_session_and_matching_receipt(self):
        response = self.client.post(reverse("finance:bank-exchange"), data=json.dumps({"public_token": "public-test"}), content_type="application/json")
        self.assertEqual(response.status_code, 400)
        session = self.client.session
        session[SESSION_KEY] = {"user": self.user.pk, "link_token": "link-test", "environment": "sandbox", "expires": timezone.now().timestamp() + 100}
        session.save()
        with patch.object(api, "call", return_value={"link_sessions": []}) as call:
            response = self.client.post(reverse("finance:bank-exchange"), data=json.dumps({"public_token": "public-test"}), content_type="application/json")
        self.assertEqual(response.json()["code"], "SESSION_PENDING")
        self.assertEqual(call.call_count, 1)

    def prepare_link(self):
        session = self.client.session
        session[SESSION_KEY] = {"user": self.user.pk, "link_token": "link-test", "environment": "sandbox", "expires": timezone.now().timestamp() + 100}
        session.save()
        return {"link_sessions": [{"results": {"item_add_results": [{"public_token": "public-test"}]}}]}

    def test_exchange_saved_even_when_first_bank_metadata_call_fails(self):
        receipt = self.prepare_link()
        with patch.object(api, "call", side_effect=[receipt, {"access_token": "new-private-token", "item_id": "new-item"}, api.BankError("BANK_UNAVAILABLE")]):
            response = self.client.post(reverse("finance:bank-exchange"), data=json.dumps({"public_token": "public-test"}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        saved = BankConnection.objects.get(item_id="new-item")
        self.assertEqual(api.decrypt_token(saved.access_token_encrypted), "new-private-token")
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertNotContains(response, "new-private-token")

    def test_exchange_imports_verified_connection(self):
        receipt = self.prepare_link()
        with patch.object(api, "call", side_effect=[receipt,
            {"access_token": "new-private-token", "item_id": "new-item"},
            {"item": {"institution_id": "ins-2"}}, {"institution": {"name": "Second bank"}},
            {"accounts": [account_row()]}, page([row()])]):
            response = self.client.post(reverse("finance:bank-exchange"), data=json.dumps({"public_token": "public-test"}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(BankConnection.objects.get(item_id="new-item").institution_name, "Second bank")
        self.assertEqual(Transaction.objects.count(), 1)

    def test_duplicate_bank_is_revoked_without_import(self):
        receipt = self.prepare_link()
        with patch.object(api, "call", side_effect=[receipt,
            {"access_token": "new-private-token", "item_id": "duplicate-item"},
            {"item": {"institution_id": "ins-1"}}, {}]):
            response = self.client.post(reverse("finance:bank-exchange"), data=json.dumps({"public_token": "public-test"}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(BankConnection.objects.filter(item_id="duplicate-item").exists())
        self.assertFalse(Transaction.objects.exists())

    def test_cash_excludes_card_debt_but_accounts_keeps_the_balance(self):
        self.sync(page(), accounts=[account_row(kind="credit", subtype="credit card", balance="200.00")])
        overview = self.client.get(reverse("finance:dashboard"))
        self.assertEqual(overview.context["available_cash"], 0)
        accounts = self.client.get(reverse("finance:balances"))
        self.assertEqual(list(accounts.context["currency_totals"])[0]["total"], Decimal("-200.00"))

    def test_signup_link_resumes_and_returns_to_overview(self):
        receipt = {"link_sessions": [{"on_success": {"public_token": "public-test"}}]}
        with patch.object(api, "call", side_effect=[
            {"link_token": "link-test"}, receipt,
            {"access_token": "new-private-token", "item_id": "first-link"},
            {"item": {"institution_id": "ins-onboarding"}},
            {"institution": {"name": "Test institution"}},
            {"accounts": [account_row()]}, page([row()]),
        ]) as call:
            token = self.client.post(reverse("finance:bank-token"), data='{"onboarding":true}', content_type="application/json")
            self.assertEqual(token.status_code, 200)
            self.assertNotIn("onboarding", call.call_args.args[1])
            resumed = self.client.get(reverse("finance:bank-link") + "?oauth_state_id=abc")
            self.assertContains(resumed, "Skip for now")
            response = self.client.post(reverse("finance:bank-exchange"), data='{"public_token":"public-test"}', content_type="application/json")
        self.assertEqual(response.json()["redirect"], reverse("finance:dashboard"))
        self.assertTrue(Account.objects.filter(user=self.user, bank_connection__item_id="first-link").exists())

    def test_transfers_do_not_inflate_dashboard_spending(self):
        today = timezone.localdate().isoformat()
        self.sync(page([row(date=today), row("transfer", amount="100", date=today,
            personal_finance_category={"primary": "TRANSFER_OUT"})]))
        response = self.client.get(reverse("finance:dashboard"))
        self.assertEqual(response.context["monthly_spending"], Decimal("25.00"))

    def test_missing_production_redirect_fails_before_api_call(self):
        with override_settings(PLAID_ENV="production", PLAID_REDIRECT_URI=""), patch.object(api, "call") as call:
            response = self.client.post(reverse("finance:bank-token"), data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 400)
        call.assert_not_called()

    def test_resuming_oauth_returns_original_link_token(self):
        self.prepare_link()
        with patch.object(api, "call") as call:
            response = self.client.post(reverse("finance:bank-token"), data='{"resume":true}', content_type="application/json")
        self.assertEqual(response.json()["link_token"], "link-test")
        call.assert_not_called()

    def test_disconnect_revokes_and_erases_token_but_keeps_history(self):
        account, entry = self.linked()
        with patch.object(api, "call", return_value={}):
            response = self.client.post(reverse("finance:bank-disconnect", args=[self.bank.pk]))
        self.assertEqual(response.status_code, 302)
        self.bank.refresh_from_db()
        self.assertFalse(self.bank.active)
        self.assertEqual(self.bank.access_token_encrypted, "")
        self.assertTrue(Transaction.objects.filter(pk=entry.pk).exists())
        self.assertTrue(Account.objects.get(pk=account.pk).is_bank_linked)

    def test_failed_disconnect_keeps_working_connection(self):
        with patch.object(api, "call", side_effect=api.BankError("BANK_UNAVAILABLE")):
            self.client.post(reverse("finance:bank-disconnect", args=[self.bank.pk]))
        self.bank.refresh_from_db()
        self.assertTrue(self.bank.active)
        self.assertTrue(self.bank.access_token_encrypted)

    def test_manual_transaction_edit_keeps_existing_balance_behavior(self):
        kind = AccountType.objects.create(type_name="Cash")
        account = Account.objects.create(user=self.user, account_type=kind, account_name="Wallet", current_balance=75)
        entry = Transaction.objects.create(account=account, transaction_date="2026-11-10", amount=25, transaction_type="debit")
        response = self.client.post(reverse("finance:transaction-edit", args=[entry.pk]), {
            "account": account.pk, "amount": "30", "transaction_date": "2026-11-10", "transaction_type": "debit",
            "description": "Corrected", "category_name": "Groceries",
        })
        self.assertEqual(response.status_code, 302)
        account.refresh_from_db()
        self.assertEqual(account.current_balance, Decimal("70.00"))
