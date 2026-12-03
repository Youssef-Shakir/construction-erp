"""
Codia fix list (Dec 2026): attachments on every document type, persistent
sessions, fixed assets, cost splitting, project transfers, DataEntry
ownership, the standard Excel sheet import, projects list paging.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from apps.accounting.models import Account
from apps.advances.models import CashAdvance
from apps.core.attachments import attachments_for
from apps.core.money import clear_cache
from apps.expenses.models import Expense
from apps.invoicing.models import Bill, Invoice
from apps.payments.models import OwnerFunding
from apps.projects.models import Project

D = Decimal
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


@pytest.fixture(autouse=True)
def _money_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def books(db, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / 'media'
    call_command('seed_demo', stdout=StringIO())
    return {
        'cash': Account.objects.get(code='1000'),
        'materials': Account.objects.get(code='5000'),
        'labor': Account.objects.get(code='5100'),
        'project': Project.objects.get(code='PRJ001'),
        'project2': Project.objects.get(code='PRJ002'),
    }


def make_user(django_user_model, email, group=None, superuser=False):
    if superuser:
        return django_user_model.objects.create_superuser(email=email, password='x', first_name='صاحب', last_name='الشركة')
    user = django_user_model.objects.create_user(email=email, password='x', first_name='موظف', last_name=email[:3])
    if group:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


@pytest.fixture
def owner(django_user_model, books):
    return make_user(django_user_model, 'owner@example.com', 'BusinessManager')


@pytest.fixture
def clerk(django_user_model, books):
    return make_user(django_user_model, 'clerk@example.com', 'DataEntry')


@pytest.fixture
def clerk2(django_user_model, books):
    return make_user(django_user_model, 'other@example.com', 'DataEntry')


def pdf_file(name='contract.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n', content_type='application/pdf')


def xlsx_file(name='boq.xlsx'):
    wb = Workbook()
    wb.active.append(['بند', 'كمية'])
    out = BytesIO()
    wb.save(out)
    return SimpleUploadedFile(name, out.getvalue(), content_type=XLSX)


def upload(client, obj, *files):
    return client.post(reverse('core:attachment_upload'), {
        'content_type_id': ContentType.objects.get_for_model(type(obj)).pk,
        'object_id': obj.pk, 'file': list(files)})


# ===========================================================================
# 1. Bugs
# ===========================================================================
class TestAttachmentTargets:
    def test_project_accepts_pdf_and_xlsx(self, client, books, owner):
        client.force_login(owner)
        resp = upload(client, books['project'], pdf_file(), xlsx_file())
        assert resp.status_code == 200
        names = sorted(a.original_filename for a in attachments_for(books['project']))
        assert names == ['boq.xlsx', 'contract.pdf']
        page = client.get(reverse('projects:detail', args=[books['project'].pk]))
        assert 'boq.xlsx' in page.content.decode()

    @pytest.mark.parametrize('kind', ['invoice', 'bill', 'advance', 'funding'])
    def test_every_document_with_an_attachments_tab(self, client, books, owner, kind):
        today = timezone.localdate()
        if kind == 'invoice':
            obj = Invoice.objects.first()
        elif kind == 'bill':
            obj = Bill.objects.first()
        elif kind == 'advance':
            from apps.core.models import Partner
            obj = CashAdvance.objects.create(project=books['project'], recipient=Partner.objects.get(code='EMP001'),
                                             date=today, purpose='x', amount=D('10'), amount_base=D('10'))
        else:
            obj = OwnerFunding.objects.create(date=today, account=books['cash'], amount=D('10'), amount_base=D('10'))
        client.force_login(owner)
        assert upload(client, obj, pdf_file()).status_code == 200
        assert len(list(attachments_for(obj))) == 1

    def test_unknown_models_still_refused(self, client, books, owner):
        client.force_login(owner)
        resp = client.post(reverse('core:attachment_upload'), {
            'content_type_id': ContentType.objects.get_for_model(Account).pk,
            'object_id': books['cash'].pk, 'file': pdf_file()})
        assert resp.status_code == 404


class TestSessions:
    def test_sessions_are_stored_in_the_database(self, client, owner):
        from django.contrib.sessions.models import Session
        assert django_settings.SESSION_ENGINE == 'django.contrib.sessions.backends.db'
        client.force_login(owner)
        key = client.cookies[django_settings.SESSION_COOKIE_NAME].value
        assert Session.objects.filter(session_key=key).exists()
        # a "restart": a brand-new client process with only the browser cookie
        from django.test import Client
        fresh = Client()
        fresh.cookies[django_settings.SESSION_COOKIE_NAME] = key
        assert fresh.get(reverse('dashboard:home')).status_code == 200

    def test_placeholder_secret_key_refused_in_production(self):
        import subprocess, sys, os
        env = {**os.environ, 'DEBUG': 'False', 'SECRET_KEY': 'change-me-long-random-string',
               'DJANGO_SETTINGS_MODULE': 'config.settings'}
        out = subprocess.run([sys.executable, '-c', 'import django; django.setup()'], env=env,
                             capture_output=True, text=True, cwd=django_settings.BASE_DIR)
        assert out.returncode != 0 and 'SECRET_KEY' in out.stderr


class TestDates:
    def test_baghdad(self):
        assert django_settings.TIME_ZONE == 'Asia/Baghdad' and django_settings.USE_TZ
