from django.db import models
from django.utils import timezone

from pyracast.db import choices_check, lease_check


class SlotStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    RETRY = "retry", "Retry"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    STALE = "stale", "Stale"


class MethodSlotJob(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    slot_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=SlotStatus, default=SlotStatus.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    available_at = models.DateTimeField()
    last_error = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (models.Index(fields=("status", "available_at"), name="methodslotjob_due_idx"),)
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "slot_at"), name="methodslotjob_plant_slot_uniq"
            ),
            choices_check("status", SlotStatus),
            lease_check((SlotStatus.RUNNING,)),
        )
