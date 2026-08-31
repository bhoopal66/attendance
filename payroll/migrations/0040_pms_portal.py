# Phase C: link a login to a PMS profile so a Team Leader can sign in and see
# exactly one team — their own. The link is the permission: every portal read
# and write resolves the team through it, and no link means no portal.
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("payroll", "0039_pms"),
    ]

    operations = [
        migrations.AddField(
            model_name="pmsprofile",
            name="portal_user",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="pms_profile",
                to=settings.AUTH_USER_MODEL,
                help_text=(
                    "Phase C: the login this person signs in with. Set only for "
                    "Team Leaders today — the TL portal scopes every read and "
                    "every write to the team of the profile this link names, so "
                    "the link IS the permission. SET_NULL, because deleting a "
                    "login must never delete a scoring history."
                ),
            ),
        ),
    ]
