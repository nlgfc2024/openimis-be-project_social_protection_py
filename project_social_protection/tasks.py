from celery import shared_task


@shared_task
def index_household_work(enrollment_ids):
    """Rebuild the household work report documents of these enrolments (after a logsheet save)."""
    from project_social_protection.report_sync import sync_enrolments, work_document_class

    document_class = work_document_class()
    if document_class is not None:
        sync_enrolments(enrollment_ids, document_class())
