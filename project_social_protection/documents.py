import logging

from django.apps import apps
from django.conf import settings

logger = logging.getLogger(__name__)

is_unit_test_env = getattr(settings, 'IS_UNIT_TEST_ENV', False)

# Sub-activities and household work on them, for the PWP reports (only when opensearch_reports is installed)
if 'opensearch_reports' in apps.app_configs and not is_unit_test_env:
    from kombu.exceptions import OperationalError as BrokerOperationalError
    from opensearchpy.exceptions import OpenSearchException
    from opensearch_reports.service import BaseSyncDocument
    from django_opensearch_dsl import fields as opensearch_fields
    from django_opensearch_dsl.registries import registry
    from individual.models import Group, GroupIndividual, Individual
    from social_protection.models import BenefitPlan, GroupBeneficiary
    from project_social_protection.models import (
        Activity, GroupBeneficiaryProjectEnrollment, GroupBeneficiaryProjectTimeEntry, Project,
    )
    from project_social_protection.reporting import enrolment_fields, project_fields

    INDEXING_ERRORS = (BrokerOperationalError, OpenSearchException, ConnectionError, TimeoutError, OSError)

    def _named():
        return opensearch_fields.ObjectField(properties={
            'code': opensearch_fields.KeywordField(), 'name': opensearch_fields.KeywordField(),
        })

    def _location():
        return opensearch_fields.ObjectField(properties={
            'district': _named(), 'ta': _named(), 'gvh': _named(), 'village': _named(),
            'micro_catchment': _named(), 'catchments': opensearch_fields.KeywordField(),
            'hotspot': _named(), 'known_place': opensearch_fields.KeywordField(),
        })

    class _ReportDocument(BaseSyncDocument):
        def bulk(self, actions, using=None, from_celery=False, **kwargs):
            try:
                return super().bulk(actions, using=using, from_celery=from_celery, **kwargs)
            except INDEXING_ERRORS:
                # Indexing must not roll back the database change
                logger.warning("Unable to queue %s OpenSearch synchronization; the database change will still "
                               "be committed.", self.Index.name, exc_info=True)
                return None

        def _report_fields(self, instance):
            # One computation per document, shared by its prepare_* methods
            cached = getattr(instance, '_report_fields', None)
            if cached is None:
                cached = instance._report_fields = self.compute_report_fields(instance)
            return cached

    @registry.register_document
    class ProjectDocument(_ReportDocument):
        """A sub-activity (WORK project) or training, with its sector, place, staff and enrolled households."""
        DASHBOARD_NAME = 'Sub-activities'

        code = opensearch_fields.KeywordField()
        name = opensearch_fields.KeywordField()
        project_type = opensearch_fields.KeywordField()
        status = opensearch_fields.KeywordField()
        target_beneficiaries = opensearch_fields.IntegerField()
        working_days = opensearch_fields.IntegerField()
        date_created = opensearch_fields.DateField()
        benefit_plan = _named()
        sector = opensearch_fields.KeywordField()
        location = _location()
        enrolled_households = opensearch_fields.IntegerField()
        foreman = opensearch_fields.KeywordField()
        supervisor = opensearch_fields.KeywordField()

        class Index:
            name = 'project'
            settings = {'number_of_shards': 1, 'number_of_replicas': 0}
            auto_refresh = True

        class Django:
            model = Project
            related_models = [Activity, BenefitPlan, GroupBeneficiaryProjectEnrollment]
            fields = ['id']
            queryset_pagination = 5000

        def get_queryset(self, *args, **kwargs):
            return super().get_queryset(*args, **kwargs).filter(is_deleted=False).select_related(
                'benefit_plan', 'activity', 'micro_catchment', 'hotspot', 'foreman', 'supervisor',
                'location__parent__parent__parent',
            )

        def get_instances_from_related(self, related_instance):
            if isinstance(related_instance, Activity):
                return Project.objects.filter(activity=related_instance)
            if isinstance(related_instance, BenefitPlan):
                return Project.objects.filter(benefit_plan=related_instance)
            if isinstance(related_instance, GroupBeneficiaryProjectEnrollment):
                return Project.objects.filter(pk=related_instance.project_id)

        def compute_report_fields(self, instance):
            return project_fields(instance)

        def prepare_sector(self, instance):
            return self._report_fields(instance)['sector']

        def prepare_location(self, instance):
            return self._report_fields(instance)['location']

        def prepare_enrolled_households(self, instance):
            return self._report_fields(instance)['enrolled_households']

        def prepare_foreman(self, instance):
            return self._report_fields(instance)['foreman']

        def prepare_supervisor(self, instance):
            return self._report_fields(instance)['supervisor']

    @registry.register_document
    class GroupProjectEnrollmentDocument(_ReportDocument):
        """A household working on a sub-activity: its primary worker, days worked, paid days and worklog dates."""
        DASHBOARD_NAME = 'Household work'

        date_created = opensearch_fields.DateField()
        benefit_plan = _named()
        project = opensearch_fields.ObjectField(properties={
            'code': opensearch_fields.KeywordField(), 'name': opensearch_fields.KeywordField(),
            'type': opensearch_fields.KeywordField(), 'status': opensearch_fields.KeywordField(),
            'sector': opensearch_fields.KeywordField(),
        })
        location = _location()
        household = opensearch_fields.ObjectField(properties={
            'code': opensearch_fields.KeywordField(), 'form_number': opensearch_fields.KeywordField(),
        })
        primary_worker = opensearch_fields.ObjectField(properties={
            'first_name': opensearch_fields.KeywordField(),
            'last_name': opensearch_fields.KeywordField(),
            'gender': opensearch_fields.KeywordField(),
            'dob': opensearch_fields.DateField(),
            'age': opensearch_fields.IntegerField(),
            'age_group': opensearch_fields.KeywordField(),
            'national_id': opensearch_fields.KeywordField(),
            'has_kyc': opensearch_fields.BooleanField(),
            'payment_provider_code': opensearch_fields.KeywordField(),
        })
        days_worked = opensearch_fields.IntegerField()
        paid_days = opensearch_fields.FloatField()
        worklog_dates = opensearch_fields.DateField()
        last_worklog_date = opensearch_fields.DateField()

        class Index:
            name = 'group_project_enrollment'
            settings = {'number_of_shards': 1, 'number_of_replicas': 0}
            auto_refresh = True

        class Django:
            model = GroupBeneficiaryProjectEnrollment
            # The household's members and primary worker too, as for the group_beneficiary index
            related_models = [Project, GroupBeneficiary, GroupBeneficiaryProjectTimeEntry, Group, GroupIndividual,
                              Individual]
            fields = ['id']
            queryset_pagination = 5000

        def get_queryset(self, *args, **kwargs):
            return super().get_queryset(*args, **kwargs).filter(is_deleted=False).select_related(
                'project__activity', 'project__benefit_plan', 'project__micro_catchment', 'project__hotspot',
                'project__location__parent__parent__parent', 'group_beneficiary__group',
            )

        def get_instances_from_related(self, related_instance):
            if isinstance(related_instance, Project):
                return GroupBeneficiaryProjectEnrollment.objects.filter(project=related_instance)
            if isinstance(related_instance, GroupBeneficiary):
                return GroupBeneficiaryProjectEnrollment.objects.filter(group_beneficiary=related_instance)
            if isinstance(related_instance, GroupBeneficiaryProjectTimeEntry):
                return GroupBeneficiaryProjectEnrollment.objects.filter(pk=related_instance.enrollment_id)
            if isinstance(related_instance, Group):
                return GroupBeneficiaryProjectEnrollment.objects.filter(group_beneficiary__group=related_instance)
            if isinstance(related_instance, GroupIndividual):
                return GroupBeneficiaryProjectEnrollment.objects.filter(
                    group_beneficiary__group_id=related_instance.group_id)
            if isinstance(related_instance, Individual):
                return GroupBeneficiaryProjectEnrollment.objects.filter(
                    group_beneficiary__group__groupindividuals__individual=related_instance)

        def compute_report_fields(self, instance):
            return enrolment_fields(instance)

        def prepare_benefit_plan(self, instance):
            plan = instance.project.benefit_plan
            return {'code': plan.code, 'name': plan.name}

        def prepare_project(self, instance):
            return self._report_fields(instance)['project']

        def prepare_location(self, instance):
            return self._report_fields(instance)['location']

        def prepare_household(self, instance):
            return self._report_fields(instance)['household']

        def prepare_primary_worker(self, instance):
            return self._report_fields(instance)['primary_worker']

        def prepare_days_worked(self, instance):
            return self._report_fields(instance)['days_worked']

        def prepare_paid_days(self, instance):
            return self._report_fields(instance)['paid_days']

        def prepare_worklog_dates(self, instance):
            return self._report_fields(instance)['worklog_dates']

        def prepare_last_worklog_date(self, instance):
            return self._report_fields(instance)['last_worklog_date']
