from decimal import Decimal
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from . import brokerage, plaid_client
from .models import BankConnection, BrokerageConnection, Holding
from .tests_investments import quote


def snapshot():
    return {
        "item": {"institution_id": "ins_test", "institution_name": "Sample Brokerage"},
        "accounts": [
            {"account_id": "taxable", "type": "investment", "name": "Brokerage", "mask": "1111"},
            {"account_id": "retirement", "type": "investment", "name": "IRA", "mask": "2222"},
        ],
        "securities": [{"security_id": "apple", "ticker_symbol": "AAPL", "name": "Apple",
                        "type": "equity", "market_identifier_code": "XNAS"}],
        "holdings": [
            {"account_id": account, "security_id": "apple", "quantity": shares, "iso_currency_code": "USD",
             "institution_value": value, "institution_price_as_of": "2026-12-04"}
            for account, shares, value in [("taxable", "2", "390"), ("retirement", "3.125", "600")]
        ],
    }


@override_settings(
    PLAID_ENV="sandbox", PLAID_CLIENT_ID="test-id", PLAID_SECRET="test-secret",
    PLAID_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), PLAID_REDIRECT_URI="https://testserver/bank/link/",
    FINNHUB_API_KEY="test-quotes",
)
class BrokerageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="owner")
        self.client.force_login(self.user)

    def post_json(self, name, **body):
        return self.client.post(reverse("finance:" + name), body, content_type="application/json")

    def connection(self, item="example"):
        return BrokerageConnection.objects.create(
            user=self.user, item_id=item, environment="sandbox",
            access_token_encrypted=plaid_client.encrypt_token("test-access-token"),
        )

    def test_link_resume_exchange_and_sync_use_brokerage_product(self):
        results = [
            {"link_token": "link-for-brokerage"},
            {"link_sessions": [{"on_success": {"public_token": "public-brokerage"}}]},
            {"access_token": "test-access-token", "item_id": "fresh"},
            snapshot(),
        ]
        with patch("members.plaid_client.call", side_effect=results) as call:
            response = self.post_json("bank-token", kind="brokerage")
            self.assertEqual(response.status_code, 200)
            payload = call.call_args.args[1]
            self.assertEqual(payload["products"], ["investments"])
            self.assertNotIn("account_filters", payload)
            self.assertEqual(payload["redirect_uri"], "https://testserver/bank/link/")
            resumed_page = self.client.get(reverse("finance:bank-link") + "?oauth_state_id=example")
            self.assertContains(resumed_page, 'data-kind="brokerage"')
            self.assertEqual(self.post_json("bank-token", resume=True).json()["link_token"], "link-for-brokerage")
            finished = self.post_json("bank-exchange", public_token="public-brokerage")
        self.assertEqual(finished.json()["redirect"], reverse("finance:investments"))
        self.assertEqual([item.args[0] for item in call.call_args_list], [
            "/link/token/create", "/link/token/get", "/item/public_token/exchange", "/investments/holdings/get",
        ])
        connection = BrokerageConnection.objects.get()
        self.assertEqual(connection.positions.count(), 2)
        self.assertNotEqual(connection.access_token_encrypted, "test-access-token")
        self.assertFalse(BankConnection.objects.exists())

    def test_successful_sync_replaces_sold_positions_and_bad_snapshot_keeps_last(self):
        connection = self.connection()
        second = snapshot()
        second["holdings"] = second["holdings"][1:]
        second["holdings"][0]["quantity"] = "4.5"
        bad = snapshot()
        bad["holdings"][0]["security_id"] = "missing"
        with patch("members.plaid_client.call", side_effect=[snapshot(), second, bad]):
            self.assertEqual(brokerage.sync_holdings(connection), 2)
            self.assertEqual(brokerage.sync_holdings(connection), 1)
            with self.assertRaisesMessage(plaid_client.BankError, "INVALID_HOLDINGS"):
                brokerage.sync_holdings(connection)
        self.assertEqual(connection.positions.get().shares, Decimal("4.5"))

    def test_duplicate_institution_cannot_count_same_brokerage_twice(self):
        first, duplicate = self.connection("first"), self.connection("duplicate")
        with patch("members.plaid_client.call", side_effect=[snapshot(), snapshot()]):
            brokerage.sync_holdings(first)
            with self.assertRaisesMessage(plaid_client.BankError, "DUPLICATE_BROKERAGE"):
                brokerage.sync_holdings(duplicate)
        self.assertEqual(first.positions.count(), 2)
        self.assertFalse(duplicate.positions.exists())

    def test_linked_market_rows_use_one_quote_exclude_manual_overlap_and_keep_fallback(self):
        with patch("members.plaid_client.call", return_value=snapshot()):
            brokerage.sync_holdings(self.connection())
        Holding.objects.create(user=self.user, symbol="AAPL", name="Manual copy", shares=50)
        with patch("members.market_data_views.load_market_content", return_value=({"AAPL": quote("AAPL")}, [], [])) as load:
            data = self.client.get(reverse("finance:market-data")).json()
        load.assert_called_once_with(["AAPL"], ["AAPL"])
        manual, *linked = data["holdings"]
        self.assertTrue(manual["excluded"])
        self.assertTrue(manual["edit_url"])
        self.assertEqual({row["account_name"] for row in linked}, {"Brokerage •1111", "IRA •2222"})
        self.assertTrue(all(row["edit_url"] is None for row in linked))
        self.assertEqual(data["summary"]["market_value"], "1025.00")
        self.assertEqual(data["summary"]["day_change"], "10.25")
        with patch("members.market_data_views.load_market_content", return_value=({}, [], [])):
            fallback = self.client.get(reverse("finance:market-data")).json()
        self.assertEqual(fallback["summary"]["market_value"], "990.00")
        self.assertIsNone(fallback["summary"]["day_change"])
        self.assertEqual(fallback["holdings"][1]["reported_date"], "2026-12-04")

    def test_other_user_cannot_view_or_change_brokerage(self):
        connection = self.connection()
        with patch("members.plaid_client.call", return_value=snapshot()):
            brokerage.sync_holdings(connection)
        other = get_user_model().objects.create_user(username="other")
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("finance:market-data")).json()["holdings"], [])
        for name in ("brokerage-sync", "brokerage-disconnect"):
            self.assertEqual(self.client.post(reverse("finance:" + name, args=[connection.pk])).status_code, 404)

    def test_disconnect_preserves_manual_holdings(self):
        connection = self.connection()
        with patch("members.plaid_client.call", return_value=snapshot()):
            brokerage.sync_holdings(connection)
        Holding.objects.create(user=self.user, symbol="MSFT", name="Manual", shares=2)
        path = reverse("finance:brokerage-disconnect", args=[connection.pk])
        self.assertContains(self.client.get(path), "Disconnect Sample Brokerage")
        with patch("members.plaid_client.call", return_value={}) as call:
            self.assertRedirects(self.client.post(path), reverse("finance:investments"))
        call.assert_called_once_with("/item/remove", {"access_token": "test-access-token"})
        self.assertFalse(BrokerageConnection.objects.exists())
        self.assertFalse(connection.positions.exists())
        self.assertTrue(Holding.objects.filter(user=self.user).exists())
