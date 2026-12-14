import uuid
from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Upper
from django.utils import timezone

from apps.core.models import TimestampedModel

# Money is rounded to whole pence everywhere.
PENNY = Decimal("0.01")


class DiscountType(models.TextChoices):
    PERCENTAGE = "percentage", "Percentage off"
    FIXED = "fixed", "Fixed amount off"


class PromoCode(TimestampedModel):
    """A discount a customer can type in at checkout."""

    code = models.CharField(max_length=50, unique=True, help_text="Stored in capitals; matching ignores case.")
    discount_type = models.CharField(max_length=10, choices=DiscountType.choices, default=DiscountType.PERCENTAGE)
    discount_value = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        validators=[MinValueValidator(PENNY)],
        help_text="A percentage (up to 100) or an amount in pounds, depending on the type.",
    )

    max_uses = models.PositiveIntegerField(null=True, blank=True, help_text="Leave blank for unlimited.")
    uses_count = models.PositiveIntegerField(default=0, editable=False)

    valid_from = models.DateTimeField(default=timezone.now)
    valid_until = models.DateTimeField(null=True, blank=True, help_text="Leave blank for no end date.")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        constraints = [
            # Matching ignores case, so two codes differing only in case would be the same code.
            models.UniqueConstraint(Upper("code"), name="promo_code_unique_case_insensitive"),
            # Enforced in the database, so a value can never get in through a bulk update or the shell.
            models.CheckConstraint(
                condition=models.Q(discount_value__gt=0),
                name="promo_code_discount_value_positive",
            ),
            models.CheckConstraint(
                condition=~models.Q(discount_type=DiscountType.PERCENTAGE) | models.Q(discount_value__lte=100),
                name="promo_code_percentage_at_most_100",
            ),
        ]

    def __str__(self) -> str:
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def is_within_window(self, at=None) -> bool:
        at = at or timezone.now()
        if not self.is_active:
            return False
        if self.valid_from > at:
            return False
        return not (self.valid_until and self.valid_until < at)

    def has_uses_left(self) -> bool:
        return self.max_uses is None or self.uses_count < self.max_uses

    def is_usable(self, at=None) -> bool:
        """Whether the code can be used at the given moment."""
        return self.is_within_window(at) and self.has_uses_left()

    def discount_for(self, price: Decimal) -> Decimal:
        """How much comes off this price. Never more than the price itself."""
        if self.discount_type == DiscountType.PERCENTAGE:
            discount = (price * self.discount_value / 100).quantize(PENNY)
        else:
            discount = self.discount_value
        return min(discount, price)


class OrderStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PAID = "paid", "Paid"
    FAILED = "failed", "Failed"
    REFUNDED = "refunded", "Refunded"


UNSETTLED_STATUSES = (OrderStatus.PENDING, OrderStatus.FAILED)


class OrderQuerySet(models.QuerySet):
    def embedded(self) -> "OrderQuerySet":
        return self.filter(stripe_session_id="", payment_intent_expires_at__isnull=False)

    def holding_a_live_payment(self) -> "OrderQuerySet":
        return self.embedded().filter(status__in=UNSETTLED_STATUSES, payment_intent_cancelled_at__isnull=True)

    def payment_cancellable(self) -> "OrderQuerySet":
        return self.holding_a_live_payment().filter(payment_intent_cancel_requested_at__isnull=False)

    def payment_expired(self, at=None) -> "OrderQuerySet":
        return self.holding_a_live_payment().filter(
            payment_intent_cancel_requested_at__isnull=True,
            payment_intent_expires_at__isnull=False,
            payment_intent_expires_at__lt=at or timezone.now(),
        )

    def safe_to_delete(self) -> "OrderQuerySet":
        return self.filter(status__in=UNSETTLED_STATUSES, subscription__isnull=True).filter(
            models.Q(stripe_payment_intent_id="") | models.Q(payment_intent_cancelled_at__isnull=False)
        )


class Order(TimestampedModel):
    """One purchase attempt.

    Orders are created before payment and before the customer has an account: people buy as
    guests, and the account is created afterwards from the email address captured here. The
    prices are copied in rather than read from the package, so a later price change cannot
    rewrite what somebody was charged.
    """

    # A UUID, because the id appears in URLs the customer sees and in Stripe's metadata. Sequential
    # ids would let anyone read other people's orders by counting.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
        help_text="Linked once the account exists. Blank for a guest checkout that was never paid.",
    )
    package = models.ForeignKey("catalog.Package", on_delete=models.PROTECT, related_name="orders")

    email = models.EmailField(help_text="Captured at checkout and stored lowercased.")
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)

    status = models.CharField(max_length=20, choices=OrderStatus.choices, default=OrderStatus.PENDING)

    # Historical orders have no consent evidence; never infer acceptance for those purchases.
    terms_accepted = models.BooleanField(null=True, blank=True)
    immediate_access_accepted = models.BooleanField(null=True, blank=True)
    consent_version = models.CharField(max_length=32, blank=True)
    consent_recorded_at = models.DateTimeField(null=True, blank=True)
    terms_wording = models.TextField(blank=True)
    immediate_access_wording = models.TextField(blank=True)
    terms_version = models.CharField(max_length=128, blank=True)
    privacy_policy_version = models.CharField(max_length=128, blank=True)
    # The exact texts accepted. Blank where no document was published yet and the version string
    # came from the purchase consent version instead.
    terms_document = models.ForeignKey(
        "legal.LegalDocument", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    privacy_document = models.ForeignKey(
        "legal.LegalDocument", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    stripe_session_id = models.CharField(max_length=255, blank=True)
    stripe_payment_intent_id = models.CharField(max_length=255, blank=True)
    # Stripe's payment id. Unique, so one payment can never be credited to two orders.
    transaction_id = models.CharField(max_length=255, unique=True, null=True, blank=True)

    original_price = models.DecimalField(max_digits=8, decimal_places=2)
    discount_amount = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    final_price = models.DecimalField(max_digits=8, decimal_places=2)

    promo_code = models.ForeignKey(PromoCode, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")

    paid_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)

    payment_intent_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the embedded payment stops being offered and is swept up.",
    )
    payment_intent_cancel_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when this payment should be cancelled at Stripe. The sweeper keeps trying until it is.",
    )
    payment_intent_cancelled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set only once Stripe confirms the payment can no longer be completed.",
    )
    ga_client_id = models.CharField(
        max_length=64,
        blank=True,
        help_text="The GA4 client id the browser sent when payment started. Blank if it sent none.",
    )
    ga_session_id = models.CharField(
        max_length=32,
        blank=True,
        help_text="The GA4 session id the browser sent when payment started. Blank if it sent none.",
    )
    analytics_consent = models.BooleanField(
        null=True,
        blank=True,
        help_text="Cookiebot Statistics consent at the moment of payment. Only true allows GA4 tracking.",
    )
    ga4_purchase_queued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the GA4 purchase event was claimed for delivery. Not proof that it was sent.",
    )
    ga4_purchase_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the purchase event was last put on the wire. Cleared only if GA4 certainly missed it.",
    )
    ga4_purchase_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When GA4 accepted the purchase event. Set only after a successful delivery.",
    )

    failure_code = models.CharField(max_length=100, blank=True, help_text="Stripe's decline or error code.")
    failure_message = models.CharField(
        max_length=255,
        blank=True,
        help_text="The message shown to the learner when a payment is refused.",
    )
    # Set when this purchase created the account, so a retry still knows a welcome email is owed
    # even though the account exists by then.
    welcome_email_required = models.BooleanField(default=False)
    welcome_email_sent_at = models.DateTimeField(null=True, blank=True)
    verification_email_queued_at = models.DateTimeField(null=True, blank=True)
    confirmation_email_queued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the receipt was handed to a worker. Not proof that it was sent.",
    )
    confirmation_email_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the mail provider accepted the receipt. Acceptance is not proof of delivery.",
    )
    manager_notified_at = models.DateTimeField(null=True, blank=True)

    objects = OrderQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["email"]),
            models.Index(fields=["stripe_payment_intent_id"]),
            models.Index(
                fields=["payment_intent_expires_at"],
                condition=models.Q(payment_intent_cancelled_at__isnull=True),
                name="order_live_payment_expiry_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                "stripe_payment_intent_id",
                condition=~models.Q(stripe_payment_intent_id=""),
                name="order_unique_stripe_payment_intent",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.email} | {self.package.name} | {self.get_status_display()}"


class PurchaseConsentVersion(TimestampedModel):
    consent_version = models.CharField(max_length=32, unique=True, help_text="The version sent by checkout.")
    terms_wording = models.TextField()
    immediate_access_wording = models.TextField()
    terms_version = models.CharField(max_length=128)
    privacy_policy_version = models.CharField(max_length=128)
    is_active = models.BooleanField(default=True, help_text="Allow checkout to submit this version.")

    class Meta:
        ordering = ["consent_version"]

    def __str__(self) -> str:
        return self.consent_version


class StripeEvent(models.Model):
    """A webhook Stripe has already delivered.

    Stripe retries deliveries and can send the same event more than once. Recording each event id
    is what makes handling them exactly-once, so a customer is never charged twice over or sent
    two confirmation emails.
    """

    event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]

    def __str__(self) -> str:
        return f"{self.event_type} ({self.event_id})"
