from core.service_signals import ServiceSignalBindType
from core.signals import bind_service_signal


def bind_service_signals():
    from project_social_protection.report_sync import on_logsheet_saved

    # The logsheet grid saves worklogs in bulk, without save signals: keep the household work index in step
    bind_service_signal(
        'project_enrollment_service.bulk_update_time_entries',
        on_logsheet_saved,
        bind_type=ServiceSignalBindType.AFTER,
    )
