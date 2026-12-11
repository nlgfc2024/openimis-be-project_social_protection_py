import graphene
import graphene_django_optimizer as gql_optimizer
import django_filters
from django.db.models import Count, Q
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _
from graphene_django import DjangoObjectType

from core import ExtendedConnection
from social_protection.models import Beneficiary, GroupBeneficiary
from social_protection.gql_queries import BenefitPlanGQLType

from project_social_protection.models import (
    Activity,
    ActivityTopic,
    Project,
    BeneficiaryProjectTimeEntry,
    GroupBeneficiaryProjectTimeEntry,
    BeneficiaryProjectEnrollment,
    GroupBeneficiaryProjectEnrollment,
)
from project_social_protection.apps import ProjectSocialProtectionConfig
from project_social_protection.training_topics import (
    has_training_attendance, training_modules, training_module_completion,
)


def require_project_read(info):
    user = info.context.user
    if user.is_anonymous or not user.has_perms(ProjectSocialProtectionConfig.gql_project_search_perms):
        raise PermissionDenied(_("unauthorized"))


class ProjectReadScopeMixin:
    @classmethod
    def get_queryset(cls, queryset, info):
        require_project_read(info)
        return cls._meta.model.get_queryset(queryset, info)


class BeneficiaryProjectTimeEntryGQLType(ProjectReadScopeMixin, DjangoObjectType):
    class Meta:
        model = BeneficiaryProjectTimeEntry
        fields = ("id", "day_number", "percent_complete")
        interfaces = (graphene.relay.Node,)


class GroupBeneficiaryProjectTimeEntryGQLType(ProjectReadScopeMixin, DjangoObjectType):
    class Meta:
        model = GroupBeneficiaryProjectTimeEntry
        fields = ("id", "day_number", "percent_complete")
        interfaces = (graphene.relay.Node,)


class ProjectTrainingModuleGQLType(graphene.ObjectType):
    id = graphene.UUID()
    name = graphene.String()
    topic_count = graphene.Int()


class ProjectTopicGQLType(graphene.ObjectType):
    id = graphene.UUID()
    sequence = graphene.Int()
    code = graphene.String()
    name = graphene.String()
    module = graphene.Field(ProjectTrainingModuleGQLType)

    def resolve_code(self, info):
        return self.topic.code

    def resolve_name(self, info):
        return self.topic.name

    def resolve_module(self, info):
        return {'id': self.topic.activity_id, 'name': self.topic.activity.name}


class TrainingModuleCompletionGQLType(graphene.ObjectType):
    module = graphene.Field(ProjectTrainingModuleGQLType)
    ticked_topics = graphene.Int()
    total_topics = graphene.Int()
    percentage = graphene.Float()


class BeneficiaryProjectEnrollmentGQLType(ProjectReadScopeMixin, DjangoObjectType):
    module_completion = graphene.List(TrainingModuleCompletionGQLType)

    def resolve_module_completion(self, info):
        require_project_read(info)
        return training_module_completion(self)

    uuid = graphene.String(source='uuid')
    time_entries = graphene.List(BeneficiaryProjectTimeEntryGQLType)

    class Meta:
        model = BeneficiaryProjectEnrollment
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "project__id": ["exact"],
            "beneficiary__id": ["exact"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_time_entries(self, info, **kwargs):
        require_project_read(info)
        qs = BeneficiaryProjectTimeEntry.get_queryset(None, info).filter(
            enrollment=self, is_deleted=False)
        return gql_optimizer.query(qs, info)


class GroupBeneficiaryProjectEnrollmentGQLType(ProjectReadScopeMixin, DjangoObjectType):
    module_completion = graphene.List(TrainingModuleCompletionGQLType)

    def resolve_module_completion(self, info):
        require_project_read(info)
        return training_module_completion(self)

    uuid = graphene.String(source='uuid')
    time_entries = graphene.List(GroupBeneficiaryProjectTimeEntryGQLType)

    class Meta:
        model = GroupBeneficiaryProjectEnrollment
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "project__id": ["exact"],
            "group_beneficiary__id": ["exact"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_time_entries(self, info, **kwargs):
        require_project_read(info)
        qs = GroupBeneficiaryProjectTimeEntry.get_queryset(None, info).filter(
            enrollment=self, is_deleted=False)
        return gql_optimizer.query(qs, info)


class ActivityFilter(django_filters.FilterSet):
    search = django_filters.CharFilter(method='filter_search')

    def filter_search(self, queryset, name, value):
        return queryset.filter(Q(name__icontains=value) | Q(abbreviation__icontains=value))

    class Meta:
        model = Activity
        fields = {
            "id": ["exact"],
            "benefit_plans__id": ["exact"],
            "abbreviation": ["exact", "iexact", "startswith", "istartswith",
                             "contains", "icontains"],
            "name": ["exact", "iexact", "startswith", "istartswith",
                     "contains", "icontains"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
        }


class ActivityTopicGQLType(DjangoObjectType):
    class Meta:
        model = ActivityTopic
        fields = ('id', 'code', 'name', 'sequence')


class ActivityGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    programmes = graphene.List(BenefitPlanGQLType)
    topics = graphene.List(ActivityTopicGQLType)

    def resolve_programmes(self, info):
        from project_social_protection.training_catalogue import require_catalogue_permission
        require_catalogue_permission(info.context.user, 'search')
        from social_protection.benefit_plan_access import filter_queryset_by_benefit_plan
        return filter_queryset_by_benefit_plan(self.benefit_plans.filter(is_deleted=False),
                                             info.context.user, 'pk').order_by('name', 'id')

    def resolve_topics(self, info):
        from project_social_protection.training_catalogue import require_catalogue_permission
        require_catalogue_permission(info.context.user, 'search')
        from project_social_protection.training_catalogue import scoped_training_modules
        if not scoped_training_modules(info.context.user).filter(pk=self.pk).exists():
            raise PermissionDenied(_('unauthorized'))
        return self.topics.filter(is_deleted=False).order_by('sequence', 'id')

    class Meta:
        model = Activity
        interfaces = (graphene.relay.Node,)
        filterset_class = ActivityFilter
        connection_class = ExtendedConnection


class ProjectFilter(django_filters.FilterSet):
    class Meta:
        model = Project
        fields = {
            "id": ["exact"],
            "code": ["exact", "iexact", "startswith", "istartswith",
                     "contains", "icontains"],
            "name": ["exact", "iexact", "startswith", "istartswith",
                     "contains", "icontains"],
            'status': ['exact', 'icontains'],
            'benefit_plan__id': ['exact'],
            'activity__id': ['exact'],
            'location__id': ['exact'],
            'target_beneficiaries': ['exact', 'gte', 'lte'],
            'working_days': ['exact', 'gte', 'lte'],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            "micro_catchment__id": ["exact"],
            "hotspot__id": ["exact"],
        }


class ProjectGQLType(ProjectReadScopeMixin, DjangoObjectType):
    training_topics = graphene.List(ProjectTopicGQLType)
    training_modules = graphene.List(ProjectTrainingModuleGQLType)
    training_modules_locked = graphene.Boolean()

    def resolve_training_topics(self, info):
        require_project_read(info)
        return self.training_topics.filter(is_deleted=False).select_related('topic__activity')

    def resolve_training_modules(self, info):
        require_project_read(info)
        return training_modules(self)

    def resolve_training_modules_locked(self, info):
        require_project_read(info)
        return self.project_type == 'TRAINING' and has_training_attendance(self)

    project_type = graphene.String()
    uuid = graphene.String(source='uuid')
    code = graphene.String()
    assigned_beneficiaries_count = graphene.Int()

    def resolve_assigned_beneficiaries_count(self, info):
        annotated_count = getattr(self, 'assigned_beneficiaries_count', None)
        if annotated_count is not None:
            return annotated_count
        # Keep count aligned with visible assignments by excluding deleted rows.
        return (
            self.beneficiary_enrollments.filter(is_deleted=False).count()
            + self.group_beneficiary_enrollments.filter(is_deleted=False).count()
        )

    @staticmethod
    def with_assigned_beneficiaries_count(queryset):
        return queryset.annotate(
            assigned_beneficiaries_count=(
                Count(
                    'beneficiary_enrollments',
                    filter=Q(beneficiary_enrollments__is_deleted=False),
                    distinct=True,
                )
                + Count(
                    'group_beneficiary_enrollments',
                    filter=Q(group_beneficiary_enrollments__is_deleted=False),
                    distinct=True,
                )
            )
        )

    class Meta:
        model = Project
        fields = (
            'id',
            'uuid',
            'code',
            'name',
            'status',
            'project_type',
            'session_start_date',
            'session_end_date',
            'benefit_plan',
            'activity',
            'location',
            'target_beneficiaries',
            'working_days',
            'allows_multiple_enrollments',
            'micro_catchment',
            'hotspot',
            'known_place',
            'foreman',
            'supervisor',
            'is_deleted',
            'user_updated',
            'version',
            'date_created',
            'date_updated',
        )
        interfaces = (graphene.relay.Node,)
        filterset_class = ProjectFilter
        connection_class = ExtendedConnection


class ProjectHistoryGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    def resolve_user_updated(self, info):
        return self.user_updated

    @classmethod
    def get_queryset(cls, queryset, info):
        require_project_read(info)
        return Project.get_history_queryset(queryset, info)

    class Meta:
        model = Project.history.model
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "code": ["exact", "iexact", "startswith", "istartswith",
                     "contains", "icontains"],
            "name": ["exact", "iexact", "startswith", "istartswith",
                     "contains", "icontains"],
            'status': ['exact', 'icontains'],
            'benefit_plan__id': ['exact'],
            'activity__id': ['exact'],
            'location__id': ['exact'],
            'target_beneficiaries': ['exact', 'gte', 'lte'],
            'working_days': ['exact', 'gte', 'lte'],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
        }
        connection_class = ExtendedConnection


# --- Project-aware beneficiary eligibility ------------------------------------
# These filters used to live on social_protection's BeneficiaryFilter. They are
# project concerns, so they move here. They are applied against social_protection's
# Beneficiary / GroupBeneficiary querysets (allowed dependency direction) and used
# by the project module's own beneficiary queries (see schema.py), so
# social_protection no longer references the project domain.

class ProjectEligibilityFilterMixin:
    def _authorized_project(self, value):
        user = getattr(self.request, "user", None)
        return Project.get_queryset(None, user).filter(id=value, is_deleted=False).first()

    def filter_eligible_for_project(self, queryset, name, value):
        if not value:
            return queryset

        project = self._authorized_project(value)
        if project is None:
            return queryset.none()
        enrollment_model = self._get_enrollment_model()
        beneficiary_field = self._get_beneficiary_field()

        # Keep the "enrolled elsewhere" lookup a lazy queryset so it compiles to a
        # correlated subquery instead of materializing every id into a Python set.
        if project.allows_multiple_enrollments:
            enrolled_in_exclusive = enrollment_model.objects.filter(
                project__allows_multiple_enrollments=False,
                is_deleted=False,
            ).exclude(
                project_id=project.id
            ).values_list(f'{beneficiary_field}_id', flat=True)
            return queryset.exclude(id__in=enrolled_in_exclusive)
        enrolled_elsewhere = enrollment_model.objects.filter(
            is_deleted=False,
        ).exclude(
            project_id=project.id
        ).values_list(f'{beneficiary_field}_id', flat=True)
        return queryset.exclude(id__in=enrolled_elsewhere)

    def filter_enrolled_in_project(self, queryset, name, value):
        if not value:
            return queryset
        if self._authorized_project(value) is None:
            return queryset.none()
        enrollment_model = self._get_enrollment_model()
        beneficiary_field = self._get_beneficiary_field()
        enrolled_ids = enrollment_model.objects.filter(
            project_id=value,
            is_deleted=False
        ).values_list(f'{beneficiary_field}_id', flat=True)
        return queryset.filter(id__in=enrolled_ids)

    def _get_enrollment_model(self):
        raise NotImplementedError

    def _get_beneficiary_field(self):
        raise NotImplementedError


class ProjectEligibleBeneficiaryFilter(
    django_filters.FilterSet, ProjectEligibilityFilterMixin
):
    eligible_for_project = django_filters.CharFilter(
        method='filter_eligible_for_project')
    enrolled_in_project = django_filters.CharFilter(
        method='filter_enrolled_in_project')

    class Meta:
        model = Beneficiary
        fields = {
            "id": ["exact"],
            "status": ["exact"],
            **{f"benefit_plan__{k}": v
               for k, v in BenefitPlanGQLType._meta.filter_fields.items()
               if k in ("id",)},
            "is_deleted": ["exact"],
        }

    def _get_enrollment_model(self):
        return BeneficiaryProjectEnrollment

    def _get_beneficiary_field(self):
        return 'beneficiary'


class ProjectEligibleGroupBeneficiaryFilter(
    django_filters.FilterSet, ProjectEligibilityFilterMixin
):
    eligible_for_project = django_filters.CharFilter(
        method='filter_eligible_for_project')
    enrolled_in_project = django_filters.CharFilter(
        method='filter_enrolled_in_project')

    class Meta:
        model = GroupBeneficiary
        fields = {
            "id": ["exact"],
            "status": ["exact"],
            "benefit_plan__id": ["exact"],
            "is_deleted": ["exact"],
        }

    def _get_enrollment_model(self):
        return GroupBeneficiaryProjectEnrollment

    def _get_beneficiary_field(self):
        return 'group_beneficiary'
