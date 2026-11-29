from django.db import migrations


def create_owner_account(apps, schema_editor):
    """3200 جاري المالك - credited by owner funding. Only when a chart exists."""
    AccountType = apps.get_model('accounting', 'AccountType')
    Account = apps.get_model('accounting', 'Account')
    equity = AccountType.objects.filter(code='equity').first()
    if equity is None or Account.objects.filter(code='3200').exists():
        return
    Account.objects.create(
        code='3200', name='جاري المالك', name_en="Owner's Current Account",
        account_type=equity, is_control=False, is_active=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0002_historicalownerfunding_ownerfunding'),
        ('accounting', '0006_fix_journal_type_choices'),
    ]

    operations = [
        migrations.RunPython(create_owner_account, migrations.RunPython.noop),
    ]
