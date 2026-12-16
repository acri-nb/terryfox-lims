from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0045_specimen_sequencing_centre"),
    ]

    operations = [
        migrations.AddField(
            model_name="specimen",
            name="consented_know_my_genes",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="Has this sample been consented to KnowMyGenes?",
                verbose_name="Consented to KnowMyGenes",
            ),
        ),
    ]
