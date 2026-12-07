import uuid

from django.db import models
from django.utils import timezone
from django.core.validators import MinValueValidator
from decimal import Decimal

from businesses.models import Business


class Customer(models.Model):
    LANGUAGE_CHOICES = [
        ("en", "English"),
        ("sw", "Kiswahili"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="customers")
    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    customer_tier = models.CharField(max_length=80, blank=True)
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    message_consent = models.BooleanField(
        default=False,
        help_text="Customer agrees to receive messages.",
    )
    preferred_language = models.CharField(max_length=5, choices=LANGUAGE_CHOICES, default="en")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "customers_customer"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["business", "name"]),
            models.Index(fields=["business", "phone"]),
        ]

    def __str__(self):
        return self.name


class CustomerFeedback(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="feedback")
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="customer_feedback")
    rating = models.PositiveSmallIntegerField(default=5)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "customers_feedback"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.customer.name} ({self.rating})"
