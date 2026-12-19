from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def own_charges(apps, schema_editor):
    """What was billed before belonged to the task's owner: it was the only user of the cards."""
    TaskCharge = apps.get_model("cabinet", "TaskCharge")
    for charge in TaskCharge.objects.filter(owner__isnull=True).select_related("attempt__job__owner"):
        charge.owner = charge.attempt.job.owner
        charge.save(update_fields=["owner"])


class Migration(migrations.Migration):

    dependencies = [
        ('cabinet', '0030_taskjob_billing_alter_taskattempt_stop_reason_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='taskjob',
            name='woke_by',
            field=models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='modelusage',
            name='users',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.CreateModel(
            name='ModelKey',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('digest', models.CharField(max_length=64, unique=True)),
                ('hint', models.CharField(max_length=16)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('owner', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='model_key', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddField(
            model_name='taskcharge',
            name='owner',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='task_charges', to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(own_charges, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='taskcharge',
            name='owner',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='task_charges', to=settings.AUTH_USER_MODEL),
        ),
        migrations.RemoveConstraint(
            model_name='taskcharge',
            name='cabinet_task_charge_period',
        ),
        migrations.RemoveIndex(
            model_name='taskcharge',
            name='cabinet_tas_period_5034d1_idx',
        ),
        migrations.AddIndex(
            model_name='taskcharge',
            index=models.Index(fields=['owner', 'period'], name='cabinet_tas_owner_i_90a6ef_idx'),
        ),
        migrations.AddConstraint(
            model_name='taskcharge',
            constraint=models.UniqueConstraint(fields=('attempt', 'period', 'owner'), name='cabinet_task_charge_period'),
        ),
    ]
