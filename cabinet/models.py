from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

MIN_VMID = 100
MAX_VMID = 999_999_999


class VirtualMachine(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="virtual_machines",
        verbose_name="владелец",
    )
    name = models.CharField("название", max_length=150)
    vmid = models.PositiveIntegerField(
        "VMID",
        unique=True,
        validators=[MinValueValidator(MIN_VMID), MaxValueValidator(MAX_VMID)],
    )

    class Meta:
        ordering = ("vmid",)
        verbose_name = "виртуальная машина"
        verbose_name_plural = "виртуальные машины"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(vmid__range=(MIN_VMID, MAX_VMID)),
                name="cabinet_virtualmachine_valid_vmid",
            ),
        ]

    def __str__(self):
        return f"{self.name} (VMID {self.vmid})"
