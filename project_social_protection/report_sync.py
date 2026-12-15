"""Keeps the household work index in step with logsheet saves. The logsheet grid writes worklogs in bulk, which
fires no save signals, so the households it touched are rebuilt in a Celery worker after the commit."""
import logging

from django.db import transaction

from project_social_protection.models import GroupBeneficiaryProjectTimeEntry

logger = logging.getLogger(__name__)


def work_document_class():
    """The household work document; None when opensearch_reports isn't installed."""
    from project_social_protection import documents
    return getattr(documents, 'GroupProjectEnrollmentDocument', None)


def logsheet_enrolments(service, obj_data):
    """Ids of the household enrolments a group logsheet save touched; none for individual logsheets."""
    if getattr(service, 'config', {}).get('time_entry_model') is not GroupBeneficiaryProjectTimeEntry:
        return []
    return sorted({str(dict(entry)['enrollment_id']) for entry in (obj_data or {}).get('time_entries', [])})


def on_logsheet_saved(**kwargs):
    """After a logsheet save (service signal), queue the rebuild of the households it touched."""
    from django_opensearch_dsl.apps import DODConfig

    if work_document_class() is None or not DODConfig.autosync_enabled():
        return
    args = (kwargs.get('data') or [[]])[0]
    ids = logsheet_enrolments(kwargs.get('cls_'), args[0] if args else None)
    if ids:
        queue_enrolments(ids)


def queue_enrolments(ids):
    def send():
        from project_social_protection.tasks import index_household_work
        try:
            index_household_work.delay(ids)
        except Exception:  # noqa: BLE001 - indexing must not fail the request
            logger.warning("Unable to queue the household work sync of %s enrolments.", len(ids), exc_info=True)

    transaction.on_commit(send)


def sync_enrolments(ids, document):
    """Rebuild the household work documents of these enrolments."""
    if document.is_sync_disabled():
        return
    document.update(document.get_queryset().filter(id__in=ids), 'index', from_celery=True)
