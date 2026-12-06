from django.conf import settings
from django.db import models


class MemberProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile"
    )
    bank_name = models.CharField(max_length=100)
    email_monthly_summary = models.BooleanField(default=False)
    email_budget_alerts = models.BooleanField(default=False)
    pending_email = models.EmailField(blank=True)
    totp_secret = models.TextField(blank=True)
    totp_enabled = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.user} profile"


class AccountType(models.Model):
    type_name = models.CharField(max_length=50, unique=True)

    def __str__(self):
        return self.type_name


class BankConnection(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bank_connections")
    environment = models.CharField(max_length=12)
    item_id = models.CharField(max_length=150)
    institution_id = models.CharField(max_length=100, blank=True)
    institution_name = models.CharField(max_length=150, default="Linked bank")
    access_token_encrypted = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    cursor = models.TextField(blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    refresh_requested_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=80, blank=True)
    sync_lease = models.CharField(max_length=32, blank=True)
    sync_lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["environment", "item_id"], name="bank_env_item"),
            models.UniqueConstraint(fields=["user", "environment", "institution_id"],
                condition=~models.Q(institution_id=""), name="bank_user_env_institution"),
        ]

    def __str__(self):
        return self.institution_name


class Account(models.Model):
    bank_connection = models.ForeignKey(BankConnection, null=True, blank=True, on_delete=models.SET_NULL, related_name="accounts")
    bank_account_id = models.CharField(max_length=150, null=True, blank=True)
    bank_mask = models.CharField(max_length=8, blank=True)
    bank_balance_updated_at = models.DateTimeField(null=True, blank=True)

    @property
    def is_bank_linked(self):
        return bool(self.bank_account_id)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["bank_connection", "bank_account_id"], name="bank_connection_account")]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="accounts"
    )
    account_type = models.ForeignKey(
        AccountType, on_delete=models.PROTECT, related_name="accounts"
    )
    account_name = models.CharField(max_length=100)
    current_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default="USD")
    opened_date = models.DateField(auto_now_add=True)

    def __str__(self):
        return f"{self.account_name} ({self.user})"


class Category(models.Model):
    category_name = models.CharField(max_length=100)
    parent_category = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="subcategories",
    )

    class Meta:
        verbose_name_plural = "categories"

    def __str__(self):
        return self.category_name


class Payee(models.Model):
    payee_name = models.CharField(max_length=150, unique=True)

    def __str__(self):
        return self.payee_name


class Tag(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tags"
    )
    tag_name = models.CharField(max_length=50)

    class Meta:
        unique_together = ("user", "tag_name")

    def __str__(self):
        return self.tag_name


class Transaction(models.Model):
    bank_transaction_id = models.CharField(max_length=150, null=True, blank=True, db_index=True)
    bank_category_edited = models.BooleanField(default=False)
    bank_description_edited = models.BooleanField(default=False)
    is_transfer = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "bank_transaction_id"], name="bank_account_transaction")]

    class TransactionType(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="transactions"
    )
    category = models.ForeignKey(
        Category,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="transactions",
    )
    payee = models.ForeignKey(
        Payee,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="transactions",
    )
    transaction_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    transaction_type = models.CharField(max_length=6, choices=TransactionType.choices)
    description = models.CharField(max_length=255, blank=True)
    import_fingerprint = models.CharField(max_length=64, blank=True, null=True, unique=True)
    tags = models.ManyToManyField(
        Tag, through="TransactionTag", related_name="transactions"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.transaction_date} — {self.amount} ({self.account})"


class TransactionTag(models.Model):
    transaction = models.ForeignKey(Transaction, on_delete=models.CASCADE)
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE)

    class Meta:
        unique_together = ("transaction", "tag")


class Budget(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="budgets"
    )
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="budgets"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    period_start = models.DateField()
    period_end = models.DateField()
    alert_sent = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.category} budget {self.period_start}–{self.period_end}"


class Holding(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="holdings")
    symbol = models.CharField(max_length=15)
    name = models.CharField(max_length=160)
    shares = models.DecimalField(max_digits=18, decimal_places=6)
    cost_basis = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ["symbol"]
        constraints = [
            models.UniqueConstraint(fields=["user", "symbol"], name="holding_user_symbol"),
            models.CheckConstraint(condition=models.Q(shares__gt=0), name="holding_positive_shares"),
        ]

    def __str__(self):
        return f"{self.symbol}: {self.shares} shares"


class WatchlistEntry(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watchlist_entries")
    symbol = models.CharField(max_length=15)
    name = models.CharField(max_length=160)

    class Meta:
        ordering = ["symbol"]
        constraints = [models.UniqueConstraint(fields=["user", "symbol"], name="watch_user_symbol")]

    def __str__(self):
        return self.symbol


class MarketCache(models.Model):
    """Shared provider data and request leases, never private portfolio records."""
    key = models.CharField(max_length=100, unique=True)
    payload = models.JSONField(default=dict)
    fetched_at = models.DateTimeField(null=True, blank=True)
    refresh_after = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)


class RecurringTransaction(models.Model):
    class Frequency(models.TextChoices):
        WEEKLY = "weekly", "Weekly"
        BIWEEKLY = "biweekly", "Every two weeks"
        MONTHLY = "monthly", "Monthly"
        YEARLY = "yearly", "Yearly"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recurring_transactions",
    )
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="recurring_transactions")
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    transaction_type = models.CharField(max_length=6, choices=Transaction.TransactionType.choices)
    description = models.CharField(max_length=255)
    frequency = models.CharField(max_length=8, choices=Frequency.choices)
    next_date = models.DateField()
    anchor_day = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["next_date", "description"]

    def save(self, *args, **kwargs):
        if not self.anchor_day:
            self.anchor_day = self.next_date.day
        super().save(*args, **kwargs)


class NetWorthSnapshot(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="net_worth_snapshots",
    )
    snapshot_date = models.DateField()
    currency = models.CharField(max_length=3)
    account_total = models.DecimalField(max_digits=14, decimal_places=2)
    investment_total = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["-snapshot_date", "currency"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "snapshot_date", "currency"],
                name="snapshot_user_date_currency",
            )
        ]


class BrokerageConnection(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    environment = models.CharField(max_length=12)
    item_id = models.CharField(max_length=150)
    institution_id = models.CharField(max_length=100, blank=True)
    institution_name = models.CharField(max_length=150, blank=True)
    access_token_encrypted = models.TextField()
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["environment", "item_id"], name="brokerage_env_item"),
            models.UniqueConstraint(fields=["user", "environment", "institution_id"],
                                    condition=~models.Q(institution_id=""), name="brokerage_user_institution"),
        ]


class BrokeragePosition(models.Model):
    connection = models.ForeignKey(BrokerageConnection, on_delete=models.CASCADE, related_name="positions")
    account_id = models.CharField(max_length=150)
    security_id = models.CharField(max_length=150)
    account_name = models.CharField(max_length=160)
    name = models.CharField(max_length=160)
    symbol = models.CharField(max_length=30, blank=True)
    quote_symbol = models.CharField(max_length=15, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    shares = models.DecimalField(max_digits=24, decimal_places=10)
    reported_value = models.DecimalField(max_digits=24, decimal_places=6, null=True)
    reported_date = models.DateField(null=True)
    cost_basis = models.DecimalField(max_digits=24, decimal_places=6, null=True)

    class Meta:
        ordering = ["account_name", "symbol", "name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "account_id", "security_id"], name="brokerage_position_key"),
        ]
