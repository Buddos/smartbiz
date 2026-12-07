import uuid

from django.db import models
from django.utils import timezone

from accounts.models import User
from businesses.models import Business


AUTONOMY_LEVEL_CHOICES = [
    ("OFF", "Off"),
    ("SHADOW", "Shadow"),
    ("SUGGEST", "Suggest"),
    ("PREPARE", "Prepare"),
    ("AUTO", "Auto"),
]


class AIInsight(models.Model):
    INSIGHT_TYPES = [
        ("SALES", "Sales"),
        ("INVENTORY", "Inventory"),
        ("EXPENSE", "Expense"),
        ("CUSTOMER", "Customer"),
        ("PRODUCT", "Product"),
    ]
    SOURCE_CHOICES = [
        ("RULE", "Business rule"),
        ("STAT", "Statistical analysis"),
        ("ML", "Machine learning"),
        ("AI", "AI interpretation"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_insights")
    insight_type = models.CharField(max_length=20, choices=INSIGHT_TYPES)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="RULE")
    title = models.CharField(max_length=200)
    observation = models.TextField(help_text="What the data shows")
    interpretation = models.TextField(blank=True, help_text="AI-generated meaning")
    recommendation = models.TextField(blank=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    transaction_count = models.PositiveIntegerField(default=0)
    data_as_of = models.DateTimeField(null=True, blank=True)
    limitations = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    insight_kind = models.CharField(max_length=30, default="insight")
    source_model = models.CharField(max_length=80, default="rules.v1")
    severity_score = models.FloatField(default=0.5)
    confidence = models.FloatField(default=0.8)
    score = models.FloatField(default=0.5)
    related_entity_id = models.CharField(max_length=100, blank=True)
    dedupe_key = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, default="active")
    delivery_band = models.CharField(max_length=20, default="background")
    expires_at = models.DateTimeField(null=True, blank=True)
    remind_at = models.DateTimeField(null=True, blank=True)
    dismissed_reason = models.CharField(max_length=20, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_insights"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    def mark_feedback(self, action):
        self.status = action if action in {"dismissed", "actioned"} else self.status
        self.save(update_fields=["status"])


class AIRecommendation(models.Model):
    PRIORITY = [
        ("HIGH", "High"),
        ("MEDIUM", "Medium"),
        ("LOW", "Low"),
    ]
    STATUS = [
        ("OPEN", "Open"),
        ("ACCEPTED", "Accepted"),
        ("DISMISSED", "Dismissed"),
        ("DONE", "Done"),
    ]
    OUTCOMES = [
        ("YES", "Yes"),
        ("NO", "No"),
        ("NOT_SURE", "Not sure"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_recommendations")
    category = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    suggestion = models.TextField()
    priority = models.CharField(max_length=10, choices=PRIORITY, default="MEDIUM")
    status = models.CharField(max_length=12, choices=STATUS, default="OPEN")
    due_date = models.DateField(null=True, blank=True)
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_recommendations",
    )
    outcome = models.CharField(max_length=10, choices=OUTCOMES, blank=True)
    outcome_note = models.TextField(blank=True)
    action_key = models.CharField(max_length=80, blank=True)
    action_params = models.JSONField(default=dict, blank=True)
    impact_estimate = models.JSONField(default=dict, blank=True)
    baseline_metrics = models.JSONField(default=dict, blank=True)
    outcome_measurements = models.JSONField(default=dict, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    related_insight = models.ForeignKey(
        AIInsight, on_delete=models.SET_NULL, null=True, blank=True, related_name="recommendations"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_recommendations"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


class HeldIntakeItem(models.Model):
    STATUS_CHOICES = [
        ("HELD", "Held"),
        ("PROCESSED", "Processed"),
        ("DISMISSED", "Dismissed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="held_intake_items")
    source_key = models.CharField(max_length=120, blank=True)
    summary = models.CharField(max_length=500)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="HELD")
    held_at = models.DateTimeField(default=timezone.now)
    last_notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_held_intake_items"
        indexes = [
            models.Index(fields=["business", "status", "held_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "source_key"],
                condition=~models.Q(source_key=""),
                name="uniq_held_intake_source_per_business",
            )
        ]


class PlanRun(models.Model):
    TRIGGERS = [
        ("MANUAL", "Manual"),
        ("INTELLIGENCE", "Intelligence run"),
        ("SCHEDULED", "Scheduled"),
    ]
    STATUSES = [
        ("RUNNING", "Running"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_plan_runs")
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_plan_runs"
    )
    trigger = models.CharField(max_length=16, choices=TRIGGERS, default="MANUAL")
    status = models.CharField(max_length=12, choices=STATUSES, default="RUNNING")
    summary = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=100)
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ai_plan_runs"
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                name="uniq_ai_plan_run_idempotency",
            )
        ]


class PlanItem(models.Model):
    STATUSES = [
        ("SHADOW", "Shadow"),
        ("SUGGESTED", "Suggested"),
        ("PENDING_APPROVAL", "Pending approval"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("DENIED", "Denied"),
        ("EXECUTED", "Executed"),
        ("FAILED", "Failed"),
        ("UNDONE", "Undone"),
        ("EXPIRED", "Expired"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_plan_items")
    run = models.ForeignKey(PlanRun, on_delete=models.CASCADE, related_name="items")
    recommendation = models.ForeignKey(
        AIRecommendation, on_delete=models.SET_NULL, null=True, blank=True, related_name="plan_items"
    )
    action_key = models.CharField(max_length=80)
    params = models.JSONField(default=dict, blank=True)
    preview = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    estimated_impact = models.JSONField(default=dict, blank=True)
    estimated_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    minutes_saved = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUSES)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_plan_items"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["business", "status", "created_at"]),
            models.Index(fields=["business", "action_key", "created_at"]),
        ]


class AutopilotSettings(models.Model):
    business = models.OneToOneField(
        Business, on_delete=models.CASCADE, related_name="autopilot_settings"
    )
    autonomy = models.CharField(max_length=10, choices=AUTONOMY_LEVEL_CHOICES, default="SUGGEST")
    paused = models.BooleanField(default=True)
    pause_reason = models.CharField(max_length=250, blank=True)
    anomaly_paused = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="autopilot_settings_updated"
    )
    paused_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_autopilot_settings"


class ActionAutonomy(models.Model):
    LEVELS = AUTONOMY_LEVEL_CHOICES

    business = models.ForeignKey(
        Business, on_delete=models.CASCADE, related_name="ai_action_autonomy"
    )
    action_key = models.CharField(max_length=80)
    autonomy = models.CharField(max_length=10, choices=LEVELS, default="SUGGEST")
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_action_autonomy_updated"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_action_autonomy"
        constraints = [
            models.UniqueConstraint(
                fields=["business", "action_key"],
                name="uniq_ai_action_autonomy_per_business",
            )
        ]


class ApprovalRequest(models.Model):
    STATUSES = [
        ("PENDING", "Pending"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("EXPIRED", "Expired"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(
        Business, on_delete=models.CASCADE, related_name="ai_approval_requests"
    )
    plan_item = models.OneToOneField(
        PlanItem, on_delete=models.CASCADE, related_name="approval_request"
    )
    action_key = models.CharField(max_length=80)
    params = models.JSONField(default=dict, blank=True)
    dry_run_preview = models.JSONField(default=dict, blank=True)
    reason = models.TextField()
    estimated_impact = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField()
    approver_roles = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=12, choices=STATUSES, default="PENDING")
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_approval_requests_created"
    )
    approved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_approval_requests_approved"
    )
    rejected_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_approval_requests_rejected"
    )
    rejection_reason = models.TextField(blank=True)
    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_approval_requests"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["business", "status", "expires_at"]),
            models.Index(fields=["business", "action_key", "created_at"]),
        ]


class EngineActivity(models.Model):
    MODES = [
        ("shadow", "Shadow"),
        ("suggest", "Suggest"),
        ("prepare", "Prepare"),
        ("auto", "Auto"),
        ("approved", "Approved"),
    ]
    STATUSES = [
        ("SHADOW", "Shadow"),
        ("SUGGESTED", "Suggested"),
        ("PENDING_APPROVAL", "Pending approval"),
        ("EXECUTED", "Executed"),
        ("DENIED", "Denied"),
        ("FAILED", "Failed"),
        ("REJECTED", "Rejected"),
        ("UNDONE", "Undone"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_engine_activities")
    run = models.ForeignKey(
        PlanRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="activities"
    )
    plan_item = models.ForeignKey(
        PlanItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="activities"
    )
    approval_request = models.ForeignKey(
        ApprovalRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name="activities"
    )
    action_key = models.CharField(max_length=80)
    mode = models.CharField(max_length=10, choices=MODES)
    status = models.CharField(max_length=20, choices=STATUSES)
    params = models.JSONField(default=dict, blank=True)
    before_snapshot = models.JSONField(default=dict, blank=True)
    after_snapshot = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    reversible = models.BooleanField(default=False)
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_engine_activities_reversed"
    )
    undo_expires_at = models.DateTimeField(null=True, blank=True)
    expected_impact = models.JSONField(default=dict, blank=True)
    measured_impact = models.JSONField(default=dict, blank=True)
    estimated_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    minutes_saved = models.PositiveSmallIntegerField(default=0)
    idempotency_key = models.CharField(max_length=120)
    actor_user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_engine_activities_created"
    )
    actor_label = models.CharField(max_length=80, default="SmartBiz Autopilot")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_engine_activity"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "idempotency_key"],
                name="uniq_ai_engine_activity_idempotency",
            )
        ]
        indexes = [
            models.Index(fields=["business", "action_key", "created_at"]),
            models.Index(fields=["business", "status", "created_at"]),
        ]


class ForecastResult(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="forecast_results")
    metric = models.CharField(max_length=50, default="sales")
    horizon_days = models.PositiveIntegerField(default=7)
    model_name = models.CharField(max_length=80)
    predicted_value = models.DecimalField(max_digits=14, decimal_places=2)
    mae = models.FloatField(null=True, blank=True)
    rmse = models.FloatField(null=True, blank=True)
    mape = models.FloatField(null=True, blank=True)
    series = models.JSONField(default=list, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_forecast_results"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.metric} forecast ({self.horizon_days}d)"


class FeatureSnapshot(models.Model):
    """Cached, tenant-scoped features consumed by intelligence rules and models."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_feature_snapshots")
    product = models.ForeignKey(
        "products.Product", on_delete=models.CASCADE, null=True, blank=True,
        related_name="ai_feature_snapshots"
    )
    captured_at = models.DateTimeField(default=timezone.now)
    feature_date = models.DateField()
    features = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "ai_feature_snapshots"
        ordering = ["-captured_at"]
        indexes = [
            models.Index(fields=["business", "feature_date"]),
            models.Index(fields=["business", "product", "feature_date"]),
        ]


class AIInsightFeedback(models.Model):
    ACTIONS = [
        ("READ", "Read"),
        ("ACCEPTED", "Accepted"),
        ("DISMISSED", "Dismissed"),
        ("UNDONE", "Dismissal undone"),
        ("EDITED", "Edited"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    insight = models.ForeignKey(AIInsight, on_delete=models.CASCADE, related_name="feedback")
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_feedback")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_feedback")
    action = models.CharField(max_length=12, choices=ACTIONS)
    model_version = models.CharField(max_length=80)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_insight_feedback"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["business", "action", "created_at"]),
            models.Index(fields=["insight", "created_at"]),
        ]


class InsightDelivery(models.Model):
    CHANNELS = [("DASHBOARD", "Dashboard"), ("EMAIL", "Email"), ("SMS", "SMS")]
    STATUSES = [("PENDING", "Pending"), ("SENT", "Sent"), ("SKIPPED", "Skipped"), ("FAILED", "Failed")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    insight = models.ForeignKey(AIInsight, on_delete=models.CASCADE, related_name="deliveries")
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="ai_deliveries")
    channel = models.CharField(max_length=12, choices=CHANNELS)
    status = models.CharField(max_length=12, choices=STATUSES, default="PENDING")
    error_message = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_insight_deliveries"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["business", "channel", "created_at"]),
            models.Index(fields=["insight", "channel"]),
        ]
