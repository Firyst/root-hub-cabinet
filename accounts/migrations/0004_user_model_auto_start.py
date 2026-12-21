from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_user_ssh_public_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="model_auto_start",
            field=models.BooleanField(
                default=False,
                verbose_name="разрешить автозапуск сессии по запросу",
            ),
        ),
    ]
