from copy import copy
import logging
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from core.services import BaseService
from core.services.utils import output_exception
from core.signals import register_service_signal
from location.models import Location
from social_protection.models import (
    Beneficiary,
    GroupBeneficiary,
    BeneficiaryStatus,
    BenefitPlan,
)
from project_social_protection.models import (
    Project,
    ProjectStatus,
    BeneficiaryProjectTimeEntry,
    GroupBeneficiaryProjectTimeEntry,
    BeneficiaryProjectEnrollment,
    GroupBeneficiaryProjectEnrollment,
)
from project_social_protection.validation import ProjectValidation
from project_social_protection.apps import ProjectSocialProtectionConfig
from project_social_protection.training_topics import prepare_training_topics, save_training_topics
from project_social_protection.training_disqualification import disqualify_participants, is_disqualifying_training
from project_social_protection.training_form import apply_training_creation_defaults
from project_social_protection.creation import generate_project_code, _resolve_malawi_fields
from project_social_protection.mutation_scope import (
    authorized_project, require_authenticated, validate_destination,
)

logger = logging.getLogger(__name__)


class ProjectService(BaseService):
    OBJECT_TYPE = Project

    def __init__(self, user, validation_class=ProjectValidation):
        super().__init__(user, validation_class)

    @register_service_signal("project_service.create")
    @transaction.atomic
    def create(self, obj_data):
        obj_data = {**obj_data, 'project_type': ProjectSocialProtectionConfig.project_type}
        if obj_data['project_type'] == 'TRAINING':
            if not obj_data.get('benefit_plan') and obj_data.get('benefit_plan_id'):
                obj_data['benefit_plan'] = BenefitPlan.objects.get(pk=obj_data.pop('benefit_plan_id'))
            apply_training_creation_defaults(obj_data)
            if not obj_data.get('location') and obj_data.get('location_id'):
                location_id = obj_data.pop('location_id')
                try:
                    location_uuid = uuid.UUID(str(location_id))
                except (ValueError, TypeError, AttributeError):
                    obj_data['location'] = Location.objects.get(pk=location_id)
                else:
                    obj_data['location'] = Location.objects.get(uuid=location_uuid)
            _resolve_malawi_fields(obj_data)
        validate_destination(self.user, obj_data)
        if obj_data['project_type'] == 'TRAINING' and ProjectSocialProtectionConfig.project_code_enabled:
            for _attempt in range(5):
                try:
                    code = generate_project_code(obj_data['location'], allow_district=True)
                except ValidationError as error:
                    return output_exception(model_name='Project', method='create', exception=error)
                if code is None:
                    return {'success': False, 'message': _('Project code sequence limit reached for this location.'), 'data': ''}
                # The save derives working_days; each retry must start from the
                # same prepared inputs without applying defaults a second time.
                result = self._save_project({**obj_data, 'code': code})
                if result['success'] or 'uniq_project_code' not in str(result.get('detail', '')):
                    return result
            return {'success': False, 'message': _('Failed to generate a unique project code. Please retry.'), 'data': ''}
        return self._save_project(obj_data)

    @register_service_signal("project_service.update")
    @transaction.atomic
    def update(self, obj_data):
        obj_data = dict(obj_data)
        obj_data.pop('project_type', None)
        project = authorized_project(self.user, obj_data['id'])
        validate_destination(self.user, obj_data, project)

        destination_plan = obj_data.get('benefit_plan')
        destination_plan_id = getattr(
            destination_plan,
            'pk',
            obj_data.get('benefit_plan_id'),
        )
        is_plan_transfer = (
            destination_plan_id is not None
            and str(destination_plan_id) != str(project.benefit_plan_id)
        )
        if is_plan_transfer and (
            BeneficiaryProjectEnrollment.objects.filter(
                project=project,
                is_deleted=False,
            ).exists()
            or GroupBeneficiaryProjectEnrollment.objects.filter(
                project=project,
                is_deleted=False,
            ).exists()
        ):
            raise ValidationError(_(
                "A Project with individual or group enrolments cannot be moved "
                "to another Benefit Plan."
            ))

        status = obj_data.get('status', project.status)
        completing = disqualifying = False
        # The programme's percentage is read only when the status changes, so an
        # invalid one never blocks other edits.
        if project.project_type == 'TRAINING' and status != project.status:
            disqualifying = is_disqualifying_training(project)
            if disqualifying and project.status == ProjectStatus.COMPLETED and status != ProjectStatus.COMPLETED:
                raise ValidationError(_(
                    "A completed training of a programme that disqualifies participants cannot be reopened."
                ))
            allowed_transitions = {
                (ProjectStatus.IN_PROGRESS, ProjectStatus.COMPLETED),
                (ProjectStatus.COMPLETED, ProjectStatus.IN_PROGRESS),
            }
            if (project.status, status) not in allowed_transitions:
                raise ValidationError(_('A training can only be completed manually after attendance has started.'))
            completing = disqualifying and project.status != ProjectStatus.COMPLETED \
                and status == ProjectStatus.COMPLETED
        if project.project_type == 'TRAINING':
            proposed = copy(project)
            date_fields = ('session_start_date', 'session_end_date')
            for field_name in date_fields:
                if field_name in obj_data:
                    setattr(proposed, field_name, Project._meta.get_field(field_name).to_python(obj_data[field_name]))
            if any(getattr(project, name) != getattr(proposed, name) for name in date_fields):
                BenefitPlan.objects.select_for_update().only('pk').get(pk=project.benefit_plan_id)
                for enrollment_type in (ProjectEnrollmentService.INDIVIDUAL, ProjectEnrollmentService.GROUP):
                    service = ProjectEnrollmentService(self.user, enrollment_type)
                    assigned = service.config['enrollment_model'].objects.filter(
                        project=project, is_deleted=False,
                    ).values(service.config['fk_field'])
                    if service.assignment_conflicts(proposed, assigned).exists():
                        raise ValidationError(_(
                            'These dates conflict with another training assignment for an enrolled beneficiary in this programme.'
                        ))

        return self._save_project(obj_data, project, disqualify=completing)

    def _save_project(self, data, project=None, disqualify=False):
        operation = 'update' if project else 'create'
        try:
            with transaction.atomic():
                topics = prepare_training_topics(data, project)
                if project is None and data.get('project_type') == 'TRAINING':
                    data['status'] = ProjectStatus.INITIATED
                result = getattr(super(), operation)(data)
                if result['success']:
                    saved = Project.objects.get(pk=result['data']['id'])
                    save_training_topics(saved, topics, self.user)
                    if disqualify:
                        # In the completion's transaction: either both happen or neither.
                        result['data']['suspended_participants'] = disqualify_participants(saved, self.user)
                return result
        except Exception as error:
            return output_exception(model_name='Project', method=operation, exception=error)

    @register_service_signal("project_service.delete")
    @transaction.atomic
    def delete(self, obj_data):
        authorized_project(self.user, obj_data['id'])
        return super().delete(obj_data)

    @register_service_signal('project_service.undo_delete')
    @transaction.atomic
    def undo_delete(self, obj_data):
        obj_ = authorized_project(self.user, obj_data['id'], deleted=True)
        validate_destination(self.user, {}, obj_)
        self.validation_class.validate_undo_delete(obj_data)
        obj_.is_deleted = False
        if obj_.project_type == 'TRAINING' and obj_.status == ProjectStatus.PREPARATION:
            obj_.status = ProjectStatus.INITIATED
        obj_.save(user=self.user)
        return {
            "success": True,
            "message": "Ok",
            "detail": "Undo Delete",
        }

    @transaction.atomic
    def change_deleted(self, ids, restore=False):
        # Preflight the entire batch before the first write. Lock in stable order.
        ids = sorted(set(ids), key=str)
        for project_id in ids:
            authorized_project(self.user, project_id, deleted=restore)
        for project_id in ids:
            result = (self.undo_delete if restore else self.delete)({'id': project_id})
            if not result['success']:
                # BaseService reports validation/save failures rather than raising.
                transaction.set_rollback(True)
                return result


class ProjectEnrollmentService:
    INDIVIDUAL = 'INDIVIDUAL'
    GROUP = 'GROUP'

    CONFIGS = {
        INDIVIDUAL: {
            'enrollment_model': BeneficiaryProjectEnrollment,
            'time_entry_model': BeneficiaryProjectTimeEntry,
            'beneficiary_model': Beneficiary,
            'fk_field': 'beneficiary_id',
            'error_label': 'Beneficiaries',
            'select_related': ('beneficiary__individual',),
        },
        GROUP: {
            'enrollment_model': GroupBeneficiaryProjectEnrollment,
            'time_entry_model': GroupBeneficiaryProjectTimeEntry,
            'beneficiary_model': GroupBeneficiary,
            'fk_field': 'group_beneficiary_id',
            'error_label': 'Group beneficiaries',
            'select_related': ('group_beneficiary__group',),
        },
    }

    def _validate_enrollable(self, project, beneficiary_ids):
        """Enforce the invariants that BeneficiaryProjectEnrollment.clean() would —
        clean() is bypassed because enroll persists via bulk_save. A beneficiary must
        exist, be ACTIVE, and belong to the same benefit plan (program) as the project."""
        if not beneficiary_ids:
            return
        beneficiary_model = self.config['beneficiary_model']
        rows = {
            b['id']: b
            for b in beneficiary_model.objects.filter(
                id__in=beneficiary_ids, is_deleted=False
            ).values('id', 'status', 'benefit_plan_id')
        }
        bad = []
        for bid in beneficiary_ids:
            b = rows.get(bid)
            if (b is None
                    or b['status'] != BeneficiaryStatus.ACTIVE
                    or b['benefit_plan_id'] != project.benefit_plan_id):
                bad.append(str(bid))
        if bad:
            raise ValueError(
                _("%(label)s %(ids)s cannot be enrolled: they must exist, be "
                  "ACTIVE and belong to the project's program.")
                % {'label': self.config['error_label'], 'ids': ', '.join(bad)}
            )

    def __init__(self, user, enrollment_type):
        self.user = user
        self.enrollment_type = enrollment_type
        self.config = self.CONFIGS[enrollment_type]

    def assignment_conflicts(self, project, beneficiary_ids):
        conflicts = self.config['enrollment_model'].objects.filter(
            **{f"{self.config['fk_field']}__in": beneficiary_ids},
            is_deleted=False,
            project__is_deleted=False,
            project__project_type=project.project_type,
            project__benefit_plan_id=project.benefit_plan_id,
        ).exclude(project_id=project.pk)

        if project.project_type == 'TRAINING' and project.session_start_date and project.session_end_date:
            # Endpoints are inclusive. Undated trainings cannot be confirmed as separate.
            conflicts = conflicts.filter(
                Q(project__session_start_date__isnull=True)
                | Q(project__session_end_date__isnull=True)
                | Q(
                    project__session_start_date__lte=project.session_end_date,
                    project__session_end_date__gte=project.session_start_date,
                )
            )
        return conflicts

    def blocked_assignments(self, project, beneficiary_ids):
        candidates = self.config['beneficiary_model'].get_queryset(None, self.user).filter(
            pk__in=beneficiary_ids,
            is_deleted=False,
            status=BeneficiaryStatus.ACTIVE,
            benefit_plan_id=project.benefit_plan_id,
        ).values('pk')
        fk_field = self.config['fk_field']
        assigned_here = self.config['enrollment_model'].objects.filter(
            project=project, is_deleted=False,
        ).values(fk_field)
        return self.assignment_conflicts(project, candidates).exclude(
            **{f'{fk_field}__in': assigned_here},
        )

    def _describe_enrollment_conflict(self, enrollment):
        """Return a user-facing description without exposing internal UUIDs."""
        if self.enrollment_type == self.INDIVIDUAL:
            individual = enrollment.beneficiary.individual
            beneficiary_name = ' '.join(
                part for part in (individual.first_name, individual.last_name) if part
            ) or _('Unnamed beneficiary')
        else:
            beneficiary_name = enrollment.group_beneficiary.group.code or _(
                'Unnamed group beneficiary'
            )

        return _('%(beneficiary)s (project: %(project)s)') % {
            'beneficiary': beneficiary_name,
            'project': enrollment.project.name,
        }

    @register_service_signal('project_enrollment_service.enroll_project')
    @transaction.atomic
    def enroll_project(self, obj_data):
        project_id = obj_data['project_id']
        beneficiary_ids = {
            uuid.UUID(str(bid)) for bid in obj_data.get('ids', [])
        }

        # Lock the project row for the duration so concurrent enrolls of the same
        # project serialize (avoids the read-then-write race on the exclusive-enroll check).
        project = authorized_project(self.user, project_id)
        if project.project_type == 'TRAINING' and project.status not in (
            ProjectStatus.INITIATED, ProjectStatus.IN_PROGRESS,
        ):
            raise ValidationError(_('Beneficiaries can only be assigned to an initiated or in-progress training.'))
        # Serialize assignment checks across projects in this Benefit Plan.
        BenefitPlan.objects.select_for_update().only('pk').get(pk=project.benefit_plan_id)
        enrollment_model = self.config['enrollment_model']
        fk_field = self.config['fk_field']

        # including deleted
        all_enrollments = {
            getattr(e, fk_field): e
            for e in enrollment_model.objects.filter(project_id=project_id)
        }

        currently_enrolled = {
            bid for bid, e in all_enrollments.items() if not e.is_deleted
        }

        to_enroll = beneficiary_ids - currently_enrolled
        to_unenroll = currently_enrolled - beneficiary_ids

        changed_ids = to_enroll | to_unenroll
        visible_ids = set(self.config['beneficiary_model'].get_queryset(None, self.user).filter(
            pk__in=changed_ids,
        ).values_list('pk', flat=True))
        if changed_ids - visible_ids:
            raise PermissionDenied(_("unauthorized"))

        # clean() is skipped under bulk_save; enforce ACTIVE + same-program here.
        self._validate_enrollable(project, to_enroll)

        active_individual_count = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project_id,
            is_deleted=False,
        ).count()
        active_group_count = GroupBeneficiaryProjectEnrollment.objects.filter(
            project_id=project_id,
            is_deleted=False,
        ).count()

        # Compute total assigned count after applying this mutation's delta.
        # This keeps server-side cap enforcement independent from client behavior.
        total_assigned_before_change = active_individual_count + active_group_count
        current_type_delta = len(to_enroll) - len(to_unenroll)
        total_assigned_after_change = (
            total_assigned_before_change + current_type_delta
        )

        # If a project is already over target, allow mutations that reduce
        # assigned beneficiaries so users can recover back under the cap.
        if (
            project.target_beneficiaries is not None
            and total_assigned_after_change > project.target_beneficiaries
            and total_assigned_after_change > total_assigned_before_change
        ):
            msg = _(
                "This change would bring the project to %(count)s assigned "
                "beneficiaries, exceeding the target of %(target)s."
            ) % {
                'count': total_assigned_after_change,
                'target': project.target_beneficiaries,
            }
            raise ValueError(msg)

        if to_enroll:
            conflicts = self.assignment_conflicts(project, to_enroll)
            already_enrolled_elsewhere = conflicts.select_related(
                'project', *self.config['select_related'],
            ).order_by('project__name')
            if already_enrolled_elsewhere:
                visible_projects = set(Project.get_queryset(None, self.user).filter(
                    pk__in=already_enrolled_elsewhere.values('project_id'),
                ).values_list('pk', flat=True))
                if any(row.project_id not in visible_projects for row in already_enrolled_elsewhere):
                    raise ValueError(_("Cannot assign beneficiaries: an existing project assignment conflicts."))
                if project.project_type == 'TRAINING':
                    message = _(
                        "Cannot assign %(label)s because they are already assigned to another "
                        "training in this programme with overlapping or incomplete session dates: %(conflicts)s."
                    )
                else:
                    message = _(
                        "Cannot assign %(label)s because they are already attached "
                        "to another project in this phase: %(conflicts)s."
                    )
                msg = message % {
                    'label': self.config['error_label'],
                    'conflicts': '; '.join(
                        self._describe_enrollment_conflict(enrollment)
                        for enrollment in already_enrolled_elsewhere
                    ),
                }
                raise ValueError(msg)

        data_list = []

        for beneficiary_id in to_unenroll:
            enrollment = all_enrollments[beneficiary_id]
            data_list.append({'id': enrollment.id, 'is_deleted': True})

        for beneficiary_id in to_enroll:
            if beneficiary_id in all_enrollments:
                enrollment = all_enrollments[beneficiary_id]
                data_list.append({'id': enrollment.id, 'is_deleted': False})
            else:
                data_list.append(
                    {fk_field: beneficiary_id, 'project_id': project_id}
                )

        enrollment_model.bulk_save(
            data_list, self.user, include_deleted=True
        )

    @register_service_signal(
        'project_enrollment_service.bulk_update_time_entries'
    )
    @transaction.atomic
    def bulk_update_time_entries(self, obj_data):
        require_authenticated(self.user)
        time_entries_data = [dict(entry) for entry in obj_data.get('time_entries', [])]
        fields = {'id', 'enrollment_id', 'day_number', 'percent_complete', 'clear'}
        if any(set(entry) - fields for entry in time_entries_data):
            raise ValidationError(_("Invalid time-entry fields."))

        if not time_entries_data:
            return

        enrollment_model = self.config['enrollment_model']
        time_entry_model = self.config['time_entry_model']

        enrollment_ids = {str(e['enrollment_id']) for e in time_entries_data}
        project_ids = set(enrollment_model.objects.filter(
            pk__in=enrollment_ids, is_deleted=False,
        ).values_list('project_id', flat=True))
        locked_projects = set(Project.get_queryset(Project.objects.select_for_update(), self.user).filter(
            pk__in=project_ids, is_deleted=False,
        ).order_by('pk').values_list('pk', flat=True))
        if project_ids - locked_projects:
            raise PermissionDenied(_("unauthorized"))
        enrollments = enrollment_model.objects.select_for_update().filter(
            id__in=enrollment_ids, is_deleted=False, project_id__in=locked_projects,
        ).select_related('project')

        enrollment_map = {str(e.id): e for e in enrollments}
        valid_enrollment_ids = set(enrollment_map.keys())

        if enrollment_ids - valid_enrollment_ids:
            raise PermissionDenied(_("unauthorized"))

        if any(enrollment.project.project_type == 'TRAINING' and enrollment.project.status not in (
                   ProjectStatus.INITIATED, ProjectStatus.IN_PROGRESS,
               )
               for enrollment in enrollment_map.values()):
            raise ValidationError(_('Training attendance can only be recorded while IN_PROGRESS or INITIATED.'))

        supplied_ids = {entry['id'] for entry in time_entries_data if entry.get('id')}
        existing_entries = {
            str(row.pk): row for row in time_entry_model.objects.select_for_update().filter(pk__in=supplied_ids)
        }
        for entry in time_entries_data:
            if entry.get('id'):
                stored = existing_entries.get(str(entry['id']))
                if (stored is None or str(stored.enrollment_id) != str(entry['enrollment_id'])
                        or stored.day_number != entry['day_number']):
                    raise PermissionDenied(_("unauthorized"))
                entry['id'] = stored.pk

        # Reject duplicate (enrollment, day) pairs within the batch — they would
        # otherwise fight over the same unique row.
        seen = set()
        for entry in time_entries_data:
            key = (str(entry['enrollment_id']), entry['day_number'])
            if key in seen:
                raise ValidationError(
                    _('Duplicate time entry for enrollment %(e)s day %(d)s.')
                    % {'e': entry['enrollment_id'], 'd': entry['day_number']}
                )
            seen.add(key)

        for entry in time_entries_data:
            enrollment = enrollment_map[str(entry['enrollment_id'])]
            project = enrollment.project

            day = entry['day_number']
            if not 1 <= day <= project.working_days:
                raise ValidationError(
                    _('Day number must be between 1 and %(working_days)s.')
                    % {'working_days': project.working_days}
                )

            if entry.get('clear'):
                continue

            percent = entry.get('percent_complete')
            if percent is None:
                raise ValidationError(
                    _('Percent complete is required unless clearing an attendance entry.')
                )
            if project.project_type == 'TRAINING' and percent not in (0, 100):
                raise ValidationError(_('Training topic attendance must be 0 or 100.'))
            if not 0 <= percent <= 100:
                raise ValidationError(
                    _('Percent complete must be between 0 and 100.')
                )

        # `clear` is an API-only instruction, not a time-entry model field. Split
        # it out before bulk_save so `clear: false` cannot be passed to the ORM.
        clear_entries = []
        entries_to_save = []
        for entry in time_entries_data:
            if entry.pop('clear', False):
                clear_entries.append(entry)
            else:
                entries_to_save.append(entry)

        # A cleared cell returns to "not recorded". Remove its active time entry
        # so the absence/presence value is not retained in the database.
        for entry in clear_entries:
            existing_entry = time_entry_model.objects.filter(
                enrollment_id=entry['enrollment_id'],
                day_number=entry['day_number'],
                is_deleted=False,
            ).first()
            if existing_entry:
                existing_entry.delete(user=self.user)

        time_entries_data = entries_to_save
        if not time_entries_data:
            return

        # Upsert: include soft-deleted rows in the lookup. A cleared day retains
        # its unique (enrollment, day_number) row, so recording that day again must
        # revive the old row rather than attempting a duplicate insert.
        entries_without_id = [e for e in time_entries_data if not e.get('id')]
        if entries_without_id:
            lookup = Q()
            for e in entries_without_id:
                lookup |= Q(
                    enrollment_id=e['enrollment_id'],
                    day_number=e['day_number'],
                )
            existing = {
                (str(te.enrollment_id), te.day_number): te
                for te in time_entry_model.objects.filter(lookup)
            }
            for e in entries_without_id:
                match = existing.get((str(e['enrollment_id']), e['day_number']))
                if match:
                    e['id'] = match.id
                    if match.is_deleted:
                        e['is_deleted'] = False

        time_entry_model.bulk_save(
            data_list=time_entries_data,
            user=self.user,
            include_deleted=True,
        )
        started_projects = {}
        for entry in time_entries_data:
            project = enrollment_map[str(entry['enrollment_id'])].project
            if project.project_type == 'TRAINING' and project.status == ProjectStatus.INITIATED:
                started_projects[project.pk] = project
        for project in started_projects.values():
            project.status = ProjectStatus.IN_PROGRESS
            project.save(user=self.user)
