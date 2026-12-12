"""Upload register (phase 4, 12 Dec 2026). `register()` never raises: a
failed register write must not undo an upload that already saved."""
import hashlib
import logging

logger = logging.getLogger('attendance')


def fingerprint(files):
    """(names, total size, sha256 over all files in order)."""
    h = hashlib.sha256()
    names, size = [], 0
    for f in files:
        if f is None:
            continue
        names.append(getattr(f, 'name', '') or '')
        try:
            f.seek(0)
            for chunk in f.chunks():
                h.update(chunk)
                size += len(chunk)
            f.seek(0)
        except Exception:  # noqa: BLE001 - best effort
            logger.exception('Could not fingerprint upload %s', names[-1])
    return ' + '.join(names), size, (h.hexdigest() if size else '')


def earlier_copy(kind, sha256):
    """The last successful upload of the very same file, if any."""
    from .models import UploadRecord
    if not sha256:
        return None
    return (UploadRecord.objects.filter(kind=kind, sha256=sha256, status=UploadRecord.STATUS_OK)
            .order_by('-uploaded_at').first())


def register(user, kind, files, *, period='', rows_saved=0, rows_held=0, ok=True, note=''):
    from .models import UploadRecord
    try:
        name, size, digest = fingerprint(files if isinstance(files, (list, tuple)) else [files])
        before = earlier_copy(kind, digest) if ok else None
        if before:
            note = (note + ' ' if note else '') + (
                f'Same file as upload #{before.pk} on {before.uploaded_at:%d %b %Y %H:%M} by {before.uploaded_by}.')
        return UploadRecord.objects.create(
            kind=kind, status=UploadRecord.STATUS_OK if ok else UploadRecord.STATUS_FAILED,
            file_name=name[:255], file_size=size, sha256=digest, period=str(period)[:40],
            rows_saved=rows_saved or 0, rows_held=rows_held or 0, note=note or '',
            uploaded_by=getattr(user, 'username', None) or str(user))
    except Exception:  # noqa: BLE001
        logger.exception('Upload register write failed')
        return None
