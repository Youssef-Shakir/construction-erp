"""
Diagnose attachment uploads on a running server.

    docker compose exec erp python manage.py check_uploads
    docker compose exec erp python manage.py check_uploads --test-upload

Prints the storage setup (backend, MEDIA_ROOT or bucket, process user,
folder owner/permissions, free space), then checks everything an upload
touches and prints each error with its traceback:
  1. unapplied migrations
  2. temp directory writable (uploads + PDF compression use it)
  3. ghostscript (PDF compression; optional)
  4. the default storage (MinIO/S3 or MEDIA_ROOT): write, read back, delete

--test-upload then runs the real upload flow (the same view the "رفع"
button posts to) for a small PDF and an XLSX on a project and an expense,
checks both appear in the attachments list, and deletes them again.
"""
import os
import shutil
import stat
import tempfile
import traceback
import uuid
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Check that attachment uploads work (storage, temp dir, migrations); optionally test-upload and clean up.'

    def add_arguments(self, parser):
        parser.add_argument('--test-upload', action='store_true',
                            help='Upload a test PDF and XLSX to a project and an expense, then delete them.')
        parser.add_argument('--storage-only', action='store_true',
                            help='Only print the storage setup and test a write (used at container start).')
        parser.add_argument('--project', type=int, default=1, help='Project id for --test-upload (default 1).')
        parser.add_argument('--expense', type=int, default=1, help='Expense id for --test-upload (default 1).')

    # ------------------------------------------------------------------ utils
    def ok(self, msg):
        self.stdout.write(self.style.SUCCESS('OK    ') + msg)

    def fail(self, msg, exc=None):
        self.stdout.write(self.style.ERROR('FAIL  ') + msg)
        if exc is not None:
            self.stdout.write(''.join(traceback.format_exception(exc)))
        self.failed = True

    # ------------------------------------------------------------------ checks
    def handle(self, *args, **opts):
        self.failed = False
        self.report_setup()
        if opts['storage_only']:
            self.check_storage()
            if self.failed:
                raise CommandError('Storage write failed - attachment uploads will not work.')
            return
        self.check_migrations()
        self.check_tempdir()
        self.check_ghostscript()
        self.check_storage()
        if opts['test_upload'] and not self.failed:
            self.test_upload(opts['project'], opts['expense'])
        if self.failed:
            raise CommandError('Upload check failed - see FAIL lines above.')
        self.stdout.write(self.style.SUCCESS('All upload checks passed.'))

    def report_setup(self):
        """What the user would otherwise collect with shell, ls -ld, ps and df."""
        backend = settings.STORAGES['default']['BACKEND']
        uid = os.getuid() if hasattr(os, 'getuid') else '?'
        try:
            import pwd
            user = pwd.getpwuid(uid).pw_name
        except Exception:
            user = '?'
        self.stdout.write(f'INFO  storage backend: {backend}')
        self.stdout.write(f'INFO  process user: {user} (uid {uid})')
        if 's3' in backend.lower():
            opts = settings.STORAGES['default'].get('OPTIONS', {})
            self.stdout.write(
                f"INFO  bucket={opts.get('bucket_name')} endpoint={opts.get('endpoint_url')} "
                f"prefix={opts.get('location') or '-'} key={'set' if opts.get('access_key') else 'MISSING'} "
                f"checksums={os.environ.get('AWS_REQUEST_CHECKSUM_CALCULATION', 'boto3 default')}")
            return
        root = str(settings.MEDIA_ROOT)
        self.stdout.write(f'INFO  MEDIA_ROOT: {root}')
        for path in (os.path.dirname(root.rstrip('/')), root):
            try:
                st = os.stat(path)
                try:
                    import pwd
                    owner = pwd.getpwuid(st.st_uid).pw_name
                except Exception:
                    owner = st.st_uid
                self.stdout.write(f'INFO  {stat.filemode(st.st_mode)} owner={owner} {path}  '
                                  f'(writable by this user: {os.access(path, os.W_OK)})')
            except FileNotFoundError:
                self.stdout.write(f'INFO  {path} does not exist')
        try:
            du = shutil.disk_usage(root if os.path.exists(root) else os.path.dirname(root.rstrip('/')))
            self.stdout.write(f'INFO  free space: {du.free // 2**20} MB of {du.total // 2**20} MB')
        except OSError:
            pass

    def check_migrations(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        try:
            executor = MigrationExecutor(connection)
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        except Exception as exc:
            return self.fail('could not read migrations', exc)
        if plan:
            names = ', '.join(f'{m.app_label}.{m.name}' for m, _backwards in plan)
            self.fail(f'unapplied migrations: {names}  ->  run: python manage.py migrate')
        else:
            self.ok('all migrations applied')

    def check_tempdir(self):
        try:
            with tempfile.NamedTemporaryFile() as fh:
                fh.write(b'x')
            self.ok(f'temp dir writable ({tempfile.gettempdir()})')
        except Exception as exc:
            self.fail(f'temp dir not writable ({tempfile.gettempdir()})', exc)

    def check_ghostscript(self):
        preset = getattr(settings, 'ATTACHMENT_PDF_COMPRESSION', 'ebook')
        gs = shutil.which('gs')
        if gs:
            self.ok(f'ghostscript found ({gs}), PDF compression: {preset}')
        else:
            self.stdout.write('INFO  ghostscript not installed - PDFs are stored uncompressed')

    def check_storage(self):
        backend = settings.STORAGES['default']['BACKEND']
        where = getattr(default_storage, 'bucket_name', None) or getattr(default_storage, 'location', '')
        # A brand-new nested folder, like a real attachment of a new document
        # (<app>/<model>/<id>/<uuid>.ext): MinIO behind Cloudflare answers 403 on
        # HEAD there, which a one-level path does not reveal.
        name = f'_healthcheck/{uuid.uuid4().hex}/{uuid.uuid4().hex}.txt'
        payload = b'codia upload check'
        try:
            saved = default_storage.save(name, ContentFile(payload))
        except Exception as exc:
            return self.fail(f'storage WRITE failed ({backend}, {where})', exc)
        try:
            with default_storage.open(saved, 'rb') as fh:
                if fh.read() != payload:
                    raise RuntimeError('read back different bytes')
            self.ok(f'storage write/read ({backend}, {where})')
        except Exception as exc:
            self.fail(f'storage READ failed ({backend}, {where})', exc)
        finally:
            try:
                default_storage.delete(saved)
            except Exception as exc:
                self.fail(f'storage DELETE failed for {saved}', exc)

    # ------------------------------------------------------------ real upload
    def test_upload(self, project_id, expense_id):
        from django.contrib.contenttypes.models import ContentType
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import Client
        from django.urls import reverse
        from openpyxl import Workbook

        from apps.accounts.models import User
        from apps.core.models import Attachment
        from apps.expenses.models import Expense
        from apps.projects.models import Project

        admin = User.objects.filter(is_superuser=True, is_active=True).order_by('pk').first()
        if admin is None:
            return self.fail('no active superuser to upload as')
        targets = []
        for model, pk in ((Project, project_id), (Expense, expense_id)):
            obj = model.objects.filter(pk=pk).first()
            if obj is None:
                self.fail(f'{model.__name__} #{pk} not found (use --project / --expense)')
            else:
                targets.append(obj)
        if not targets:
            return

        wb = Workbook()
        wb.active.append(['codia upload check'])
        xlsx = BytesIO()
        wb.save(xlsx)
        pdf = (b'%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n'
               b'2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n')
        tag = uuid.uuid4().hex[:8]
        files = [(f'upload-check-{tag}.pdf', pdf), (f'upload-check-{tag}.xlsx', xlsx.getvalue())]

        client = Client(raise_request_exception=False, HTTP_HX_REQUEST='true')
        client.force_login(admin)
        host = (settings.ALLOWED_HOSTS or ['localhost'])[0].lstrip('.')
        created_ids = []
        try:
            for obj in targets:
                ct = ContentType.objects.get_for_model(type(obj))
                label = f'{type(obj).__name__} #{obj.pk}'
                for fname, content in files:
                    resp = client.post(
                        reverse('core:attachment_upload'),
                        {'content_type_id': ct.pk, 'object_id': obj.pk,
                         'file': SimpleUploadedFile(fname, content)},
                        HTTP_HOST=host, secure=True,
                    )
                    att = Attachment.objects.filter(content_type=ct, object_id=obj.pk,
                                                    original_filename=fname).first()
                    if att:
                        created_ids.append(att.pk)
                    listed = fname in resp.content.decode('utf-8', 'replace')
                    if resp.status_code == 200 and att and listed:
                        self.ok(f'{label}: uploaded {fname} and it is in the attachments list')
                    else:
                        self.fail(f'{label}: upload of {fname} -> HTTP {resp.status_code}, '
                                  f'saved={bool(att)}, listed={listed} (see the log lines above for the traceback)')
        finally:
            for att in Attachment.objects.filter(pk__in=created_ids):
                storage, name = att.file.storage, att.file.name
                att.delete()
                try:
                    storage.delete(name)
                except Exception as exc:
                    self.fail(f'could not delete test file {name}', exc)
            if created_ids:
                self.ok(f'deleted {len(created_ids)} test attachment(s)')
