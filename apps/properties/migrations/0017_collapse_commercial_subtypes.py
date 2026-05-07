# Per spec the commercial subtype enum is reduced to {retail, office}.
# Migrate any pre-existing `warehouse` / `other` values so the column
# only holds valid choices going forward.
#
# Mapping rationale:
#   - "warehouse" was conceptually closer to retail/commercial space in
#     the seed data the QA tester used → coerce to RETAIL.
#   - "other" is a generic catch-all → also coerce to RETAIL (the more
#     common business case for the catalog).
# If the team later wants warehouse to stay distinct, that's a separate
# product decision; here we only collapse the enum cleanly.

from django.db import migrations


def collapse_subtypes(apps, schema_editor):
    Property = apps.get_model("properties", "Property")
    Property.objects.filter(commercial_subtype="warehouse").update(
        commercial_subtype="retail"
    )
    Property.objects.filter(commercial_subtype="other").update(
        commercial_subtype="retail"
    )


def restore_subtypes(apps, schema_editor):
    # Reverse migration is intentionally a no-op: we cannot tell which
    # rows used to be warehouse / other after the collapse. A backwards
    # data migration would be lossy in either direction.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("properties", "0016_property_show_price_to_brokers_and_choices"),
    ]

    operations = [
        migrations.RunPython(collapse_subtypes, restore_subtypes),
    ]
