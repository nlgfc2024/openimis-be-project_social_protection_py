from decimal import Decimal

from django.db import models
from django.utils.translation import gettext as _
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator

from core import models as core_models
from core.models import UUIDModel, ObjectMutation, MutationLog
# BeneficiaryStatus is a value used in enrollment validation; the FK targets
# (BenefitPlan / Beneficiary / GroupBeneficiary) stay in social_protection and are
# referenced lazily by string so there is no import cycle.
from social_protection.models import BeneficiaryStatus
from social_protection.benefit_plan_access import filter_queryset_by_benefit_plan
from project_social_protection.scope import allowed_project_location_ids

DEFAULT_MINIMUM_ATTENDANCE_PERCENTAGE = Decimal('80')


# NOTE ON TABLE NAMES
# This module adopts the tables that used to belong to social_protection. Every model
# pins `db_table` to the original `social_protection_*` name so the app-label change
# moves ownership WITHOUT any DDL. The simple-history tables are pinned the same way at
# the bottom of this file: core's HistoryModel declares `HistoricalRecords(inherit=True)`,
# so redefining `history` on a subclass would raise MultipleRegistrationsError — instead
# we reassign the generated historical model's `db_table` after class definition.


class Activity(core_models.HistoryBusinessModel):
    name = models.CharField(max_length=255, null=False, db_index=True)
    abbreviation = models.CharField(max_length=16, blank=True, default='', db_index=True)
    benefit_plans = models.ManyToManyField('social_protection.BenefitPlan', blank=True,
                                         related_name='training_modules')
    # Training modules only: the attendance a participant needs in this module, as a
    # percentage of its topics, before the attendance-grant rule pays them.
    minimum_attendance_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=DEFAULT_MINIMUM_ATTENDANCE_PERCENTAGE,
        validators=[MinValueValidator(Decimal('0.01')), MaxValueValidator(Decimal('100'))])

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name"],
                condition=models.Q(is_deleted=False),
                name="uniq_live_activity_name",
            ),
            models.UniqueConstraint(
                fields=["abbreviation"],
                condition=models.Q(is_deleted=False) & ~models.Q(abbreviation=""),
                name="uniq_live_activity_abbreviation",
            ),
        ]
        db_table = "social_protection_activity"
        verbose_name = "Activity"
        verbose_name_plural = "Activities"


class ActivityTopic(core_models.HistoryBusinessModel):
    activity = models.ForeignKey(Activity, models.DO_NOTHING, related_name='topics')
    code = models.CharField(max_length=64)
    name = models.CharField(max_length=255)
    sequence = models.PositiveIntegerField()

    class Meta:
        ordering = ['sequence', 'id']
        constraints = [
            models.UniqueConstraint(fields=['code'], condition=models.Q(is_deleted=False),
                                    name='uniq_live_activity_topic_code'),
            models.UniqueConstraint(fields=['activity', 'sequence'], condition=models.Q(is_deleted=False),
                                    name='uniq_live_activity_topic_sequence'),
        ]


class ProjectStatus(models.TextChoices):
    INITIATED = "INITIATED", _("INITIATED")
    PREPARATION = "PREPARATION", _("PREPARATION")
    IN_PROGRESS = "IN_PROGRESS", _("IN PROGRESS")
    COMPLETED = "COMPLETED", _("COMPLETED")


class ProjectType(models.TextChoices):
    WORK = "WORK", _("WORK")
    TRAINING = "TRAINING", _("TRAINING")


class Project(core_models.HistoryBusinessModel):
    project_type = models.CharField(max_length=8, choices=ProjectType.choices, default=ProjectType.WORK)
    session_start_date = models.DateField(null=True, blank=True)
    session_end_date = models.DateField(null=True, blank=True)
    benefit_plan = models.ForeignKey('social_protection.BenefitPlan', models.DO_NOTHING, null=False)
    name = models.CharField(max_length=255, null=False)
    code = models.CharField(max_length=32, null=True, blank=True)
    status = models.CharField(
        max_length=100,
        choices=ProjectStatus.choices,
        default=ProjectStatus.PREPARATION,
        null=False
    )
    activity = models.ForeignKey(Activity, models.DO_NOTHING, null=True, blank=True)
    location = models.ForeignKey('location.Location', models.DO_NOTHING, null=False)
    target_beneficiaries = models.IntegerField(null=True, blank=True)
    working_days = models.SmallIntegerField(null=False)
    allows_multiple_enrollments = models.BooleanField(default=False)

    # --- Malawi (sprint) fields. All nullable so pre-existing rows stay valid. ---
    # District / Traditional Authority are NOT stored: they are derived from `location`
    # by walking the parent chain (District=type R, TA=type D).
    micro_catchment = models.ForeignKey(
        'location.MicroCatchment', models.DO_NOTHING, null=True, blank=True,
        related_name='projects',
    )
    hotspot = models.ForeignKey(
        'location.Hotspot', models.DO_NOTHING, null=True, blank=True,
        related_name='projects',
    )
    known_place = models.CharField(max_length=255, null=True, blank=True)
    foreman = models.ForeignKey(
        'core.User', models.DO_NOTHING, null=True, blank=True,
        related_name='foreman_projects',
    )
    supervisor = models.ForeignKey(
        'core.User', models.DO_NOTHING, null=True, blank=True,
        related_name='supervisor_projects',
    )

    @classmethod
    def get_queryset(cls, queryset, user):
        # Graphene's Relay node loader supplies the model manager, while list
        # resolvers and service callers normally supply a QuerySet.  Normalize
        # both forms before applying helpers that operate on QuerySet.query.
        queryset = queryset.all() if queryset is not None else cls.objects.all()
        # Benefit Plan assignment scope is independent of geographic row
        # security.  In particular it must remain active when ROW_SECURITY is
        # disabled, while the shared helper remains a no-op when its own feature
        # flag is disabled.
        # GraphQL callers pass ResolveInfo so district scope can cache on the
        # request; the shared Benefit Plan service expects the authenticated
        # user itself.
        benefit_plan_user = getattr(getattr(user, "context", None), "user", user)
        queryset = filter_queryset_by_benefit_plan(queryset, benefit_plan_user)
        location_ids = allowed_project_location_ids(user)
        if location_ids is None:
            return queryset
        if not location_ids:
            return queryset.none()
        return queryset.filter(location_id__in=location_ids)

    @classmethod
    def scope_related_queryset(cls, queryset, user, project_field="project_id"):
        # Always derive related visibility from Project.get_queryset.  Returning
        # early merely because district scope is unrestricted would bypass the
        # independent Benefit Plan assignment scope.
        projects = cls.get_queryset(None, user)
        return queryset.filter(**{f"{project_field}__in": projects.values("pk")})

    @classmethod
    def get_history_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.history.all()
        # History belongs to the current project, including a soft-deleted one.
        return cls.scope_related_queryset(queryset, user, project_field="id")

    class Meta:
        db_table = "social_protection_project"
        constraints = [
            # Project names are auto-generated; guarantee uniqueness among live rows
            # per program so a concurrent-create race can't silently duplicate a name.
            models.UniqueConstraint(
                fields=['name', 'benefit_plan'],
                condition=models.Q(is_deleted=False),
                name='uniq_live_project_name_per_plan',
            ),
            # Codes are permanent MIS-generated identifiers. They are globally unique
            # and deliberately never reused after soft deletion, so exports, paper
            # forms, and undo-delete operations always refer to one project.
            models.UniqueConstraint(
                fields=['code'],
                name='uniq_project_code',
            ),
        ]


class ProjectTopic(core_models.HistoryBusinessModel):
    project = models.ForeignKey(Project, models.DO_NOTHING, related_name='training_topics')
    topic = models.ForeignKey(ActivityTopic, models.DO_NOTHING, related_name='training_snapshots')
    sequence = models.PositiveIntegerField()

    class Meta:
        ordering = ['sequence', 'id']
        constraints = [
            models.UniqueConstraint(fields=['project', 'sequence'], condition=models.Q(is_deleted=False),
                                    name='uniq_live_project_topic_sequence'),
            models.UniqueConstraint(fields=['project', 'topic'], condition=models.Q(is_deleted=False),
                                    name='uniq_live_project_topic'),
        ]


class ProjectMutation(UUIDModel, ObjectMutation):
    project = models.ForeignKey(Project, models.DO_NOTHING, related_name='mutations')
    mutation = models.ForeignKey(MutationLog, models.DO_NOTHING, related_name='project')

    class Meta:
        db_table = "social_protection_projectmutation"


class BeneficiaryProjectEnrollment(core_models.HistoryBusinessModel):
    beneficiary = models.ForeignKey(
        'social_protection.Beneficiary',
        models.DO_NOTHING,
        related_name='project_enrollments',
        null=False,
    )
    project = models.ForeignKey(
        Project,
        models.DO_NOTHING,
        related_name='beneficiary_enrollments',
        null=False,
    )

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects.all()
        return Project.scope_related_queryset(queryset, user)

    class Meta:
        db_table = "social_protection_beneficiaryprojectenrollment"
        unique_together = ('beneficiary', 'project')
        verbose_name = _("Beneficiary Project Enrollment")
        verbose_name_plural = _("Beneficiary Project Enrollments")

    def clean(self):
        if self.beneficiary.status != BeneficiaryStatus.ACTIVE:
            raise ValidationError(_("Only ACTIVE beneficiaries can be enrolled in a project."))
        if self.project.benefit_plan_id != self.beneficiary.benefit_plan_id:
            raise ValidationError(_("Beneficiary and project must belong to the same program."))
        super().clean()

    def __str__(self):
        return f"{self.beneficiary} - {self.project.name}"


class GroupBeneficiaryProjectEnrollment(core_models.HistoryBusinessModel):
    group_beneficiary = models.ForeignKey(
        'social_protection.GroupBeneficiary',
        models.DO_NOTHING,
        related_name='project_enrollments',
        null=False,
    )
    project = models.ForeignKey(
        Project,
        models.DO_NOTHING,
        related_name='group_beneficiary_enrollments',
        null=False,
    )

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects.all()
        return Project.scope_related_queryset(queryset, user)

    class Meta:
        db_table = "social_protection_groupbeneficiaryprojectenrollment"
        unique_together = ('group_beneficiary', 'project')
        verbose_name = _("Group Beneficiary Project Enrollment")
        verbose_name_plural = _("Group Beneficiary Project Enrollments")

    def clean(self):
        if self.group_beneficiary.status != BeneficiaryStatus.ACTIVE:
            raise ValidationError(_("Only ACTIVE group beneficiaries can be enrolled in a project."))
        if self.project.benefit_plan_id != self.group_beneficiary.benefit_plan_id:
            raise ValidationError(_("Group beneficiary and project must belong to the same program."))
        super().clean()

    def __str__(self):
        return f"{self.group_beneficiary.group.code} - {self.project.name}"


class AbstractProjectTimeEntry(core_models.HistoryBusinessModel):
    """
    Base model for recording daily percent completion for enrollments in projects.
    Subclasses must implement `_get_enrollment_instance()`.
    """
    # Sequential workday number within the project (1..working_days).
    day_number = models.PositiveSmallIntegerField(validators=[MinValueValidator(1)])
    # Percentage of work completed for this day (0–100).
    percent_complete = models.IntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )

    class Meta:
        abstract = True

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects.all()
        return Project.scope_related_queryset(queryset, user, "enrollment__project_id")

    def _get_enrollment_instance(self):
        """
        Subclasses must override this to return the enrollment object.
        """
        raise NotImplementedError("_get_enrollment_instance() must be implemented in subclass")

    def clean(self):
        enrollment = self._get_enrollment_instance()
        project = enrollment.project

        if project.project_type == ProjectType.TRAINING and project.status != ProjectStatus.IN_PROGRESS:
            raise ValidationError(_('Training attendance can only be recorded while IN_PROGRESS.'))

        if project.project_type == ProjectType.TRAINING and self.percent_complete not in (0, 100):
            raise ValidationError(_("Training topic attendance must be 0 or 100."))

        if not 1 <= self.day_number <= project.working_days:
            raise ValidationError(
                _("Day number must be between 1 and %(working_days)s.") % {"working_days": project.working_days}
            )

        super().clean()

    def __str__(self):
        enrollment = self._get_enrollment_instance()
        return f"{enrollment} - Day {self.day_number}: {self.percent_complete}%"


class BeneficiaryProjectTimeEntry(AbstractProjectTimeEntry):
    enrollment = models.ForeignKey(
        'BeneficiaryProjectEnrollment',
        models.DO_NOTHING,
        related_name='time_entries',
        null=False,
    )

    class Meta:
        db_table = "social_protection_beneficiaryprojecttimeentry"
        unique_together = ('enrollment', 'day_number')
        verbose_name = _("Beneficiary Project Time Entry")
        verbose_name_plural = _("Beneficiary Project Time Entries")

    def _get_enrollment_instance(self):
        return self.enrollment


class GroupBeneficiaryProjectTimeEntry(AbstractProjectTimeEntry):
    enrollment = models.ForeignKey(
        'GroupBeneficiaryProjectEnrollment',
        models.DO_NOTHING,
        related_name='time_entries',
        null=False,
    )

    class Meta:
        db_table = "social_protection_groupbeneficiaryprojecttimeentry"
        unique_together = ('enrollment', 'day_number')
        verbose_name = _("Group Beneficiary Project Time Entry")
        verbose_name_plural = _("Group Beneficiary Project Time Entries")

    def _get_enrollment_instance(self):
        return self.enrollment


# --- Pin the simple-history tables to their original social_protection_* names. ---
# core.HistoryModel uses HistoricalRecords(inherit=True); overriding `history` on the
# subclass would double-register it, so we reassign the generated historical model's
# db_table here instead. We set BOTH `_meta.db_table` (used by the ORM at runtime) and
# `_meta.original_attrs['db_table']` (read by makemigrations' ModelState.from_model) so
# the migration state matches runtime and no DDL is generated for these tables.
def _pin_history_table(model, table_name):
    hist_meta = model.history.model._meta
    hist_meta.db_table = table_name
    hist_meta.original_attrs['db_table'] = table_name
    # Fail loudly at import if a Django / simple-history upgrade ever makes this
    # reassignment a no-op — otherwise the next makemigrations would silently emit an
    # AlterModelTable renaming a production history table. Pair with a CI job running
    # `manage.py makemigrations --check --dry-run` as a second guard.
    assert hist_meta.db_table == table_name, (
        f"history table pin failed for {model.__name__}: {hist_meta.db_table}"
    )


_pin_history_table(Activity, "social_protection_historicalactivity")
_pin_history_table(Project, "social_protection_historicalproject")
_pin_history_table(
    BeneficiaryProjectEnrollment,
    "social_protection_historicalbeneficiaryprojectenrollment",
)
_pin_history_table(
    GroupBeneficiaryProjectEnrollment,
    "social_protection_historicalgroupbeneficiaryprojectenrollment",
)
_pin_history_table(
    BeneficiaryProjectTimeEntry,
    "social_protection_historicalbeneficiaryprojecttimeentry",
)
_pin_history_table(
    GroupBeneficiaryProjectTimeEntry,
    "social_protection_historicalgroupbeneficiaryprojecttimeentry",
)
