"""
Write the uploaded files (attachments + company logo) as a .tar.gz to stdout,
from whatever storage is configured (MinIO/S3 or MEDIA_ROOT):

    docker compose exec -T erp python manage.py export_media > media.tar.gz
    docker compose exec -T erp python manage.py export_media --since 2026-12-01 > media-new.tar.gz

Only files the database knows about are exported, so a bucket shared with
other apps is not copied. Used by scripts/backup.sh. Restore: unpack the
archive and copy the files back to the same paths in the storage.
"""
import io
import sys
import tarfile
from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date


class Command(BaseCommand):
    help = 'Export uploaded files as a tar.gz on stdout (for backups).'

    def add_arguments(self, parser):
        parser.add_argument('--since', help='Only attachments uploaded on or after this date (YYYY-MM-DD).')

    def handle(self, *args, **opts):
        from apps.core.models import Attachment, CompanySettings

        attachments = Attachment.objects.order_by('pk')
        since = opts.get('since')
        if since:
            day = parse_date(since)
            if day is None:
                raise CommandError('--since must be YYYY-MM-DD')
            attachments = attachments.filter(uploaded_at__gte=timezone.make_aware(datetime.combine(day, time.min)))
        names = [(a.file.storage, a.file.name) for a in attachments if a.file]
        company = CompanySettings.objects.filter(pk=1).first()
        if company and company.logo:
            names.append((company.logo.storage, company.logo.name))

        missing = 0
        out = sys.stdout.buffer
        now = int(timezone.now().timestamp())
        with tarfile.open(fileobj=out, mode='w|gz') as tar:
            for storage, name in names:
                try:
                    with storage.open(name, 'rb') as fh:
                        data = fh.read()
                except Exception as exc:  # one missing file must not stop the backup
                    missing += 1
                    self.stderr.write(f'missing: {name} ({exc.__class__.__name__})')
                    continue
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = now
                tar.addfile(info, io.BytesIO(data))
        self.stderr.write(f'exported {len(names) - missing} file(s), {missing} missing')
