"""Atomic, permission-checked administration of programme training modules."""
import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from social_protection.models import BenefitPlan
from social_protection.benefit_plan_access import require_benefit_plan_access, filter_queryset_by_benefit_plan
from project_social_protection.apps import ProjectSocialProtectionConfig
from project_social_protection.models import Activity, ActivityTopic, Project, ProjectTopic


def require_catalogue_permission(user, operation):
    perms = getattr(ProjectSocialProtectionConfig, f'gql_activity_{operation}_perms')
    if not user or not user.is_authenticated or not user.has_perms(perms):
        raise PermissionDenied(_('unauthorized'))


def _text(value, label, max_length):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_length:
        raise ValidationError(_('%(field)s is required and must not exceed %(length)s characters.') % {
            'field': label, 'length': max_length})
    return value.strip()


def _minimum_attendance(value):
    """A percentage above 0 and at most 100, with at most two decimals."""
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        number = None
    if isinstance(value, bool) or number is None or not number.is_finite() or not 0 < number <= 100 \
            or number != number.quantize(Decimal('0.01')):
        raise ValidationError(_('Minimum attendance must be a percentage above 0 and at most 100.'))
    return number


def _new_topic_codes(module, name):
    words = re.findall(r'[^\W\d_]+', name)
    prefix = (''.join(word[0] for word in words).upper() or 'T')[:48]
    used_codes = set(ActivityTopic.objects.filter(
        is_deleted=False, code__startswith=prefix,
    ).values_list('code', flat=True))
    number = 0
    if module is not None:
        pattern = re.compile(re.escape(prefix) + r'([0-9]+)')
        for code in module.topics.filter(code__startswith=prefix).values_list('code', flat=True):
            match = pattern.fullmatch(code)
            if match:
                number = max(number, int(match[1]))
    while True:
        number += 1
        code = f'{prefix}{number:02d}'
        if code not in used_codes:
            yield code


class TrainingModuleService:
    def __init__(self, user):
        self.user = user

    def save(self, name, programme_ids, topics, module_id=None, minimum_attendance_percentage=None):
        """Create or update a module. A blank minimum attendance keeps the module's
        current value (the default for a new module)."""
        require_catalogue_permission(self.user, 'update' if module_id else 'create')
        for attempt in range(3):
            try:
                with transaction.atomic():
                    return self._save(name, programme_ids, topics, module_id, minimum_attendance_percentage)
            except IntegrityError as error:
                constraint = getattr(getattr(error.__cause__, 'diag', None), 'constraint_name', None)
                if constraint != 'uniq_live_activity_topic_code' or attempt == 2:
                    raise ValidationError(_('A module name or topic code already exists. Reload and try again.')) from error

    def _save(self, name, programme_ids, topics, module_id, minimum_attendance_percentage):
        name = _text(name, _('Module name'), 255)
        if minimum_attendance_percentage is not None:
            minimum_attendance_percentage = _minimum_attendance(minimum_attendance_percentage)
        module = None
        if module_id:
            module = Activity.objects.select_for_update().filter(pk=module_id, is_deleted=False).first()
            if not module or not module.topics.filter(is_deleted=False).exists() or not module.benefit_plans.filter(is_deleted=False).exists():
                raise ValidationError(_('Training module does not exist.'))
        if module is not None:
            for plan_id in module.benefit_plans.filter(is_deleted=False).values_list('pk', flat=True):
                require_benefit_plan_access(self.user, plan_id)
        if Activity.objects.filter(name=name, is_deleted=False).exclude(pk=module_id).exists():
            raise ValidationError(_('A module with this name already exists.'))
        if not programme_ids:
            raise ValidationError(_('Select at least one programme.'))
        programme_ids = set(map(str, programme_ids))
        for plan_id in programme_ids:
            require_benefit_plan_access(self.user, plan_id)
        programmes = list(BenefitPlan.objects.filter(pk__in=programme_ids, is_deleted=False))
        if {str(plan.pk) for plan in programmes} != programme_ids:
            raise ValidationError(_('One or more programmes do not exist.'))
        if not topics:
            raise ValidationError(_('A training module must contain at least one topic.'))
        existing = {str(topic.pk): topic for topic in ActivityTopic.objects.select_for_update().filter(
            activity=module, is_deleted=False)} if module else {}
        prepared, ids = [], set()
        for row in topics:
            topic_name = _text(row.get('name'), _('Topic name'), 255)
            topic_id = str(row['id']) if row.get('id') else None
            if topic_id and (topic_id not in existing or topic_id in ids):
                raise ValidationError(_('Invalid or repeated topic ID for this module.'))
            if topic_id:
                ids.add(topic_id)
            prepared.append((existing.get(topic_id), topic_name))

        if module is None:
            module = Activity(name=name)
        module.name = name
        if minimum_attendance_percentage is not None:
            module.minimum_attendance_percentage = minimum_attendance_percentage
        module.save(user=self.user)
        module.benefit_plans.set(programmes)

        # Vacate all live positions before reordering, retaining IDs and history.
        maximum = max((topic.sequence for topic in existing.values()), default=0)
        for offset, topic in enumerate(existing.values(), start=maximum + 1):
            if str(topic.pk) not in ids:
                topic.is_deleted = True
            else:
                topic.sequence = offset
            topic.save(user=self.user)
        codes = _new_topic_codes(module, name)
        for sequence, (topic, topic_name) in enumerate(prepared, start=1):
            topic = topic or ActivityTopic(activity=module, code=next(codes))
            topic.name, topic.sequence = topic_name, sequence
            topic.save(user=self.user)
        # HistoryBusinessModel's inherited history does not track plain M2M links.
        # Keep an audited snapshot so programme links and full list edits are visible.
        module.json_ext = {**(module.json_ext or {}), 'training_catalogue': {
            'programme_ids': sorted(programme_ids),
            'topics': list(module.topics.filter(is_deleted=False).values('code', 'name', 'sequence')),
        }}
        module.save(user=self.user)
        return module

    @transaction.atomic
    def delete(self, module_id):
        require_catalogue_permission(self.user, 'delete')
        module = Activity.objects.select_for_update().filter(pk=module_id, is_deleted=False).first()
        if not module:
            raise ValidationError(_('Training module does not exist.'))
        for plan_id in module.benefit_plans.filter(is_deleted=False).values_list('pk', flat=True):
            require_benefit_plan_access(self.user, plan_id)
        if Project.objects.filter(activity=module, is_deleted=False).exists() or ProjectTopic.objects.filter(
                topic__activity=module, is_deleted=False, project__is_deleted=False).exists():
            raise ValidationError(_('Cannot delete an Activity used by a live project.'))
        if not module.topics.filter(is_deleted=False).exists() or not module.benefit_plans.filter(is_deleted=False).exists():
            raise ValidationError(_('Training module does not exist.'))
        for topic in module.topics.select_for_update().filter(is_deleted=False):
            topic.is_deleted = True
            topic.save(user=self.user)
        module.is_deleted = True
        module.save(user=self.user)
        return module


def scoped_training_modules(user):
    return filter_queryset_by_benefit_plan(Activity.objects.filter(
        is_deleted=False, benefit_plans__is_deleted=False), user, 'benefit_plans__id').distinct()
