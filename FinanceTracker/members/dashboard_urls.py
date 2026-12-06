from django.contrib.auth import views as auth_views
from django.urls import path
from .account_views import (
    AccountLoginView,
    account_settings,
    confirm_email_change,
    login_verify,
)
from .dashboard_views import (
    account_remove,
    balances,
    budgets,
    dashboard,
    investments,
    transaction_delete,
    transaction_edit,
    transactions,
)
from .market_data_views import market_data, instrument_search
from .investment_views import holding_form, holding_delete, watchlist_add, watchlist_delete
from .statement_views import statement_import
from .recurring_views import recurring, recurring_delete, recurring_record
from .views import signup

from . import brokerage, plaid_views

app_name = "finance"
urlpatterns = [
    path("bank/link/", plaid_views.link_page, name="bank-link"),
    path("bank/token/", plaid_views.link_token, name="bank-token"),
    path("bank/exchange/", plaid_views.exchange, name="bank-exchange"),
    path("bank/<int:pk>/sync/", plaid_views.sync, name="bank-sync"),
    path("bank/<int:pk>/disconnect/", plaid_views.disconnect, name="bank-disconnect"),
    path("", dashboard, name="dashboard"),
    path("transactions/", transactions, name="transactions"),
    path("transactions/import/", statement_import, name="statement-import"),
    path("recurring/", recurring, name="recurring"),
    path("recurring/<int:pk>/record/", recurring_record, name="recurring-record"),
    path("recurring/<int:pk>/remove/", recurring_delete, name="recurring-delete"),
    path("budgets/", budgets, name="budgets"),
    path("balances/", balances, name="balances"),
    path("balances/<int:pk>/remove/", account_remove, name="account-remove"),
    path("investments/", investments, name="investments"),
    path("investments/brokerage/<int:pk>/sync/", brokerage.sync, name="brokerage-sync"),
    path("investments/brokerage/<int:pk>/disconnect/", brokerage.disconnect, name="brokerage-disconnect"),
    path("transactions/<int:pk>/edit/", transaction_edit, name="transaction-edit"),
    path("transactions/<int:pk>/delete/", transaction_delete, name="transaction-delete"),
    path("investments/add/", holding_form, name="holding-add"),
    path("investments/<int:pk>/edit/", holding_form, name="holding-edit"),
    path("investments/<int:pk>/remove/", holding_delete, name="holding-delete"),
    path("investments/search/", instrument_search, name="instrument-search"),
    path("watchlist/add/", watchlist_add, name="watchlist-add"),
    path("watchlist/<int:pk>/remove/", watchlist_delete, name="watchlist-delete"),
    path("market-data/", market_data, name="market-data"),
    path("account/", account_settings, name="account"),
    path(
        "account/confirm-email/<str:token>/",
        confirm_email_change,
        name="email-confirm",
    ),
    path("account/login-verify/", login_verify, name="login-verify"),
    path("login/", AccountLoginView.as_view(), name="login"),
    path("signup/", signup, name="signup"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
]
