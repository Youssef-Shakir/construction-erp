from django.db import migrations


def backfill(apps, schema_editor):
    """Expenses charged to an advance were paid from it; the rest came from the cash box."""
    Expense = apps.get_model('expenses', 'Expense')
    Expense.objects.filter(advance__isnull=False).update(paid_from='advance')


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0004_expense_paid_from_historicalexpense_paid_from'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
