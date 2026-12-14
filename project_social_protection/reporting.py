"""Report fields of sub-activities (projects) and household project enrolments, indexed for the OpenSearch
dashboards. Kept apart from documents.py so the rules can be tested.

Location, catchment and primary worker rules come from social_protection.reporting, so these reports group
households the same way as the household enrolment index.
"""
from django.apps import apps

from social_protection.reporting import catchments, location_levels, primary_worker, worker_fields

from project_social_protection.models import GroupBeneficiaryProjectEnrollment


def _named(item):
    return {"code": getattr(item, "code", None), "name": item.name} if item else None


def user_name(user):
    """A foreman's or supervisor's name: the interactive user's names, else the login."""
    if user is None:
        return None
    i_user = getattr(user, "i_user", None)
    names = " ".join(part for part in (getattr(i_user, "other_names", None), getattr(i_user, "last_name", None))
                     if part)
    return names or user.username


def project_location(project):
    micro = [project.micro_catchment] if project.micro_catchment_id else []
    return {
        **location_levels(project.location),
        "micro_catchment": _named(project.micro_catchment),
        "catchments": [item.name for item in catchments(micro)],
        "hotspot": _named(project.hotspot),
        "known_place": project.known_place,
    }


def project_summary(project):
    """What a household enrolment carries about its sub-activity."""
    return {
        "code": project.code,
        "name": project.name,
        "type": project.project_type,
        "status": project.status,
        "sector": project.activity.name if project.activity_id else None,
    }


def _form_number(group, worker):
    if not apps.is_installed("household_validation"):
        return None
    from household_validation.identity import get_household_form_number

    return get_household_form_number(group, worker)


def enrolled_households(project):
    return GroupBeneficiaryProjectEnrollment.objects.filter(project=project, is_deleted=False).count()


def project_fields(project):
    """Everything the project document indexes besides its own columns."""
    return {
        "sector": project.activity.name if project.activity_id else None,
        "location": project_location(project),
        "enrolled_households": enrolled_households(project),
        "foreman": user_name(project.foreman),
        "supervisor": user_name(project.supervisor),
    }


def enrolment_fields(enrolment, on=None):
    """A household's work on a sub-activity: who, where, how many days, and when worklogs were captured.

    Worklogs have a day number but no worked date, so the capture dates stand in for when the household worked;
    a dashboard counts a household as working in a payment cycle when a worklog was captured within its dates.
    ``days_worked`` counts days with any attendance; ``paid_days`` adds up the completion (3 days at 50% = 1.5),
    which is what the timesheet pays. Ages are taken on ``on``, by default the enrolment date.
    """
    on = on or (enrolment.date_created.date() if enrolment.date_created else None)
    project = enrolment.project
    group = enrolment.group_beneficiary.group
    worker = primary_worker(group)
    entries = enrolment.time_entries.filter(is_deleted=False)
    dates = sorted({entry.date_created.date() for entry in entries if entry.date_created})
    return {
        "project": project_summary(project),
        "location": project_location(project),
        "household": {"code": group.code, "form_number": _form_number(group, worker) or group.code},
        "primary_worker": worker_fields(worker, on),
        "days_worked": sum(1 for entry in entries if entry.percent_complete > 0),
        "paid_days": sum(entry.percent_complete for entry in entries) / 100,
        "worklog_dates": dates,
        "last_worklog_date": dates[-1] if dates else None,
    }
