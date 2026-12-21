from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class User(AbstractUser):
    ssh_public_key = models.CharField(max_length=4096, blank=True)
    model_auto_start = models.BooleanField(
        "разрешить автозапуск сессии по запросу", default=False,
    )


class Invitation(models.Model):
    account = models.OneToOneField(User, on_delete=models.CASCADE, related_name="invitation")
    token_hash = models.CharField(max_length=64, unique=True, null=True, editable=False)
    expires_at = models.DateTimeField()
    quota_days = models.PositiveSmallIntegerField()
    accepted_at = models.DateTimeField(blank=True, null=True, editable=False)

    @property
    def status_label(self):
        if self.accepted_at:
            return "Принято"
        if not self.token_hash:
            return "Отозвано"
        if self.expires_at <= timezone.now():
            return "Срок истёк"
        return "Ожидает активации"

    def can_accept(self):
        return bool(self.token_hash and not self.accepted_at and self.expires_at > timezone.now())
