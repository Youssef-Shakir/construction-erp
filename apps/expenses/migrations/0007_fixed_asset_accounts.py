from django.db import migrations

ASSETS = [
    ('1530', 'المعدات والآليات', 'Machinery & Equipment'),
    ('1560', 'الأجهزة والكاميرات', 'Devices & Cameras'),
]


def create_asset_accounts(apps, schema_editor):
    """Fixed-asset accounts for equipment bought from the expense form. Only when a chart exists."""
    AccountType = apps.get_model('accounting', 'AccountType')
    Account = apps.get_model('accounting', 'Account')
    asset = AccountType.objects.filter(code='asset').first()
    if asset is None:
        return
    for code, name, name_en in ASSETS:
        if not Account.objects.filter(code=code).exists():
            Account.objects.create(code=code, name=name, name_en=name_en, account_type=asset,
                                   is_control=False, is_active=True)


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0006_expense_split_ref_historicalexpense_split_ref_and_more'),
        ('accounting', '0006_fix_journal_type_choices'),
    ]

    operations = [
        migrations.RunPython(create_asset_accounts, migrations.RunPython.noop),
    ]
