from datetime import date
import uuid as uuid_lib
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from core.test_helpers import LogInHelper
from social_protection.services import BeneficiaryService, GroupBeneficiaryService
from social_protection.tests.test_helpers import (
    create_benefit_plan,
    create_individual,
    add_individual_to_benefit_plan,
    add_group_to_benefit_plan,
    add_individual_to_group,
    create_group_with_individual,
)
from project_social_protection.models import (
    BeneficiaryProjectEnrollment,
    BeneficiaryProjectTimeEntry,
    GroupBeneficiaryProjectEnrollment,
    Project,
)
from project_social_protection.schema import Query
from project_social_protection.services import ProjectEnrollmentService, ProjectService
from project_social_protection.tests.test_helpers import create_project


class ProjectEnrollmentTargetBeneficiariesTest(TestCase):
    """Individual enrollment respects Project.target_beneficiaries."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = LogInHelper().get_or_create_user_api()
        cls.benefit_plan = create_benefit_plan(
            cls.user.username,
            payload_override={
                'code': 'TGTCAP',
                'type': 'INDIVIDUAL',
                'max_beneficiaries': None,
            }
        )
        beneficiary_service = BeneficiaryService(cls.user)
        individuals = [
            create_individual(cls.user.username, {'first_name': f'Ind{i}'})
            for i in range(3)
        ]
        cls.beneficiary_uuids = [
            add_individual_to_benefit_plan(
                beneficiary_service,
                individual,
                cls.benefit_plan,
                {'status': 'ACTIVE'},
            )
            for individual in individuals
        ]

    def _make_project(self, target_beneficiaries, **kwargs):
        return create_project(
            f'Cap test project {uuid_lib.uuid4()}',
            self.benefit_plan,
            self.user.username,
            target_beneficiaries=target_beneficiaries,
            **kwargs,
        )

    def test_work_assignment_is_blocked_by_another_work_project_in_the_phase(self):
        current = self._make_project(2, project_type='WORK', allows_multiple_enrollments=True)
        other = self._make_project(2, project_type='WORK')
        service = ProjectEnrollmentService(self.user, ProjectEnrollmentService.INDIVIDUAL)
        beneficiary_id = self.beneficiary_uuids[0]
        service.enroll_project({'ids': [beneficiary_id], 'project_id': str(other.pk)})

        self.assertEqual(
            [
                str(pk) for pk in service.blocked_assignments(
                    current, self.beneficiary_uuids,
                ).values_list('beneficiary_id', flat=True)
            ],
            [str(beneficiary_id)],
        )
        self.assertFalse(service.blocked_assignments(other, self.beneficiary_uuids))
        with self.assertRaisesRegex(ValueError, 'already attached to another project'):
            service.enroll_project({'ids': [beneficiary_id], 'project_id': str(current.pk)})

        other.project_type = 'TRAINING'
        type(other).objects.filter(pk=other.pk).update(project_type=other.project_type)
        self.assertFalse(service.blocked_assignments(current, self.beneficiary_uuids))
        service.enroll_project({'ids': [beneficiary_id], 'project_id': str(current.pk)})

    def test_training_assignments_require_separate_session_dates(self):
        first = self._make_project(
            2, project_type='TRAINING', status='INITIATED',
            session_start_date=date(2026, 12, 1), session_end_date=date(2026, 12, 15),
        )
        overlapping = self._make_project(
            2, project_type='TRAINING', status='INITIATED', allows_multiple_enrollments=True,
            session_start_date=date(2026, 12, 15), session_end_date=date(2026, 12, 20),
        )
        later = self._make_project(
            2, project_type='TRAINING', status='INITIATED',
            session_start_date=date(2026, 12, 16), session_end_date=date(2026, 12, 20),
        )
        undated = self._make_project(2, project_type='TRAINING', status='INITIATED')
        service = ProjectEnrollmentService(self.user, ProjectEnrollmentService.INDIVIDUAL)
        beneficiary_id = self.beneficiary_uuids[0]
        service.enroll_project({'ids': [beneficiary_id], 'project_id': str(first.pk)})

        self.assertFalse(service.blocked_assignments(first, [beneficiary_id]))
        for project in (overlapping, undated):
            self.assertTrue(service.blocked_assignments(project, [beneficiary_id]))
            with self.assertRaisesRegex(ValueError, 'overlapping or incomplete session dates'):
                service.enroll_project({'ids': [beneficiary_id], 'project_id': str(project.pk)})

        self.assertFalse(service.blocked_assignments(later, [beneficiary_id]))
        service.enroll_project({'ids': [beneficiary_id], 'project_id': str(later.pk)})

        with self.assertRaisesRegex(ValidationError, 'dates conflict with another training'):
            ProjectService(self.user).update({'id': later.pk, 'session_start_date': date(2026, 12, 15)})
        later.refresh_from_db()
        self.assertEqual(later.session_start_date, date(2026, 12, 16))

    def test_enroll_exactly_at_target_succeeds(self):
        project = self._make_project(target_beneficiaries=2)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': self.beneficiary_uuids[:2],
            'project_id': str(project.id),
        })
        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 2)

    def test_enroll_one_over_target_raises_and_writes_nothing(self):
        project = self._make_project(target_beneficiaries=2)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        with self.assertRaises(ValueError):
            service.enroll_project({
                'ids': self.beneficiary_uuids[:3],
                'project_id': str(project.id),
            })
        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 0)

    def test_unenroll_only_never_trips_cap(self):
        project = self._make_project(target_beneficiaries=2)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': self.beneficiary_uuids[:2],
            'project_id': str(project.id),
        })
        service.enroll_project({
            'ids': [],
            'project_id': str(project.id),
        })
        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 0)

    def test_mixed_enroll_unenroll_nets_under_cap_succeeds(self):
        project = self._make_project(target_beneficiaries=2)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': self.beneficiary_uuids[:2],
            'project_id': str(project.id),
        })
        # Swap one enrolled beneficiary for another - net submitted count
        # stays 2, so it must not trip the cap even though a beneficiary
        # not previously enrolled is being added.
        service.enroll_project({
            'ids': [self.beneficiary_uuids[0], self.beneficiary_uuids[2]],
            'project_id': str(project.id),
        })
        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 2)
        enrolled_ids = {str(e.beneficiary_id) for e in enrollments}
        self.assertEqual(
            enrolled_ids,
            {self.beneficiary_uuids[0], self.beneficiary_uuids[2]},
        )

    def test_additional_enroll_over_existing_cap_raises(self):
        project = self._make_project(target_beneficiaries=2)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': self.beneficiary_uuids[:2],
            'project_id': str(project.id),
        })

        with self.assertRaises(ValueError):
            service.enroll_project({
                'ids': self.beneficiary_uuids[:3],
                'project_id': str(project.id),
            })

        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id,
            is_deleted=False,
        )
        self.assertEqual(enrollments.count(), 2)

    def test_enrollment_conflict_names_beneficiary_and_existing_project(self):
        assigned_project = self._make_project(target_beneficiaries=2)
        target_project = self._make_project(target_beneficiaries=2)

        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': [self.beneficiary_uuids[0]],
            'project_id': str(assigned_project.id),
        })

        with self.assertRaises(ValueError) as context:
            service.enroll_project({
                'ids': [self.beneficiary_uuids[0]],
                'project_id': str(target_project.id),
            })

        message = str(context.exception)
        self.assertIn('already attached to another project in this phase', message)
        self.assertIn('Ind0', message)
        self.assertIn(assigned_project.name, message)

    def test_assignment_conflict_query_only_returns_visible_project_names(self):
        assigned_project = self._make_project(
            target_beneficiaries=2,
            allows_multiple_enrollments=False,
        )
        target_project = self._make_project(
            target_beneficiaries=2,
            allows_multiple_enrollments=True,
        )
        ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        ).enroll_project({
            'ids': [self.beneficiary_uuids[0]],
            'project_id': str(assigned_project.id),
        })
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))

        with patch("project_social_protection.schema.Query._check_permissions"), \
                patch.object(
                    Project,
                    "get_queryset",
                    return_value=Project.objects.filter(pk=target_project.pk),
                ):
            conflicts = Query().resolve_project_assignment_conflicts(
                info,
                target_project.pk,
                [self.beneficiary_uuids[0]],
            )

        self.assertEqual(len(conflicts), 1)
        self.assertIsNone(conflicts[0]["project_name"])

        visible_projects = Project.objects.filter(
            pk__in=[target_project.pk, assigned_project.pk],
        )
        with patch("project_social_protection.schema.Query._check_permissions"), \
                patch.object(
                    Project,
                    "get_queryset",
                    return_value=visible_projects,
                ):
            conflicts = Query().resolve_project_assignment_conflicts(
                info,
                target_project.pk,
                [self.beneficiary_uuids[0]],
            )

        self.assertEqual(conflicts[0]["project_name"], assigned_project.name)

    def test_assignment_conflict_query_rejects_invisible_target_project(self):
        target_project = self._make_project(target_beneficiaries=2)
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))

        with patch("project_social_protection.schema.Query._check_permissions"), \
                patch.object(Project, "get_queryset", return_value=Project.objects.none()):
            with self.assertRaises(PermissionDenied):
                Query().resolve_project_assignment_conflicts(
                    info,
                    target_project.pk,
                    [self.beneficiary_uuids[0]],
                )

    def test_cleared_time_entry_can_be_recorded_again(self):
        project = self._make_project(target_beneficiaries=1)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )
        service.enroll_project({
            'ids': [self.beneficiary_uuids[0]],
            'project_id': str(project.id),
        })
        enrollment = BeneficiaryProjectEnrollment.objects.get(
            project_id=project.id,
            beneficiary_id=self.beneficiary_uuids[0],
            is_deleted=False,
        )

        service.bulk_update_time_entries({'time_entries': [{
            'enrollment_id': str(enrollment.id),
            'day_number': 1,
            'percent_complete': 100,
            'clear': False,
        }]})
        original_entry = BeneficiaryProjectTimeEntry.objects.get(
            enrollment_id=enrollment.id,
            day_number=1,
        )

        service.bulk_update_time_entries({'time_entries': [{
            'enrollment_id': str(enrollment.id),
            'day_number': 1,
            'clear': True,
        }]})
        original_entry.refresh_from_db()
        self.assertTrue(original_entry.is_deleted)

        service.bulk_update_time_entries({'time_entries': [{
            'enrollment_id': str(enrollment.id),
            'day_number': 1,
            'percent_complete': 0,
            'clear': False,
        }]})

        entries = BeneficiaryProjectTimeEntry.objects.filter(
            enrollment_id=enrollment.id,
            day_number=1,
        )
        self.assertEqual(entries.count(), 1)
        revived_entry = entries.get()
        self.assertEqual(revived_entry.id, original_entry.id)
        self.assertFalse(revived_entry.is_deleted)
        self.assertEqual(revived_entry.percent_complete, 0)

    def test_unenroll_allowed_when_project_is_already_over_target(self):
        project = self._make_project(target_beneficiaries=3)
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.INDIVIDUAL
        )

        service.enroll_project({
            'ids': self.beneficiary_uuids[:3],
            'project_id': str(project.id),
        })

        # Simulate an admin lowering the target below current assigned count.
        project.target_beneficiaries = 1
        project.save(user=self.user, update_fields=['target_beneficiaries'])

        # Keep two beneficiaries assigned: this reduces total from 3 -> 2,
        # which is still over target. This must succeed because it's a
        # reducing change from an already-over-target state.
        service.enroll_project({
            'ids': [self.beneficiary_uuids[0], self.beneficiary_uuids[1]],
            'project_id': str(project.id),
        })

        enrollments = BeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id,
            is_deleted=False,
        )
        self.assertEqual(enrollments.count(), 2)
        enrolled_ids = {str(e.beneficiary_id) for e in enrollments}
        self.assertEqual(
            enrolled_ids,
            {self.beneficiary_uuids[0], self.beneficiary_uuids[1]},
        )


class ProjectGroupEnrollmentTargetBeneficiariesTest(TestCase):
    """Group enrollment counts enrolled rows, not member headcount."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = LogInHelper().get_or_create_user_api()
        cls.benefit_plan = create_benefit_plan(
            cls.user.username,
            payload_override={
                'code': 'TGTCAPG',
                'type': 'GROUP',
                'max_beneficiaries': None,
            }
        )
        group_beneficiary_service = GroupBeneficiaryService(cls.user)

        # Group 1 has two members, group 2 has one - three individuals in
        # total across two group rows.
        individual1, group1, _ = create_group_with_individual(
            cls.user.username, {'code': 'GRP1'}
        )
        extra_individual = create_individual(
            cls.user.username, {'first_name': 'Extra'}
        )
        add_individual_to_group(
            cls.user.username, extra_individual, group1, is_head=False
        )
        _, group2, _ = create_group_with_individual(
            cls.user.username, {'code': 'GRP2'}
        )

        cls.group_beneficiary_uuids = [
            add_group_to_benefit_plan(
                group_beneficiary_service, group, cls.benefit_plan,
                {'status': 'ACTIVE'},
            )
            for group in (group1, group2)
        ]

    def test_group_enrollment_cap_counts_rows_not_members(self):
        project = create_project(
            'Group cap test project',
            self.benefit_plan,
            self.user.username,
            target_beneficiaries=2,
        )
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.GROUP
        )
        # Two group rows (three individuals total) enrolled against a
        # target of 2 - must succeed, since the cap counts rows.
        service.enroll_project({
            'ids': self.group_beneficiary_uuids,
            'project_id': str(project.id),
        })
        enrollments = GroupBeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 2)

    def test_group_enrollment_over_target_row_count_raises(self):
        project = create_project(
            'Group cap test project 2',
            self.benefit_plan,
            self.user.username,
            target_beneficiaries=1,
        )
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.GROUP
        )
        with self.assertRaises(ValueError):
            service.enroll_project({
                'ids': self.group_beneficiary_uuids,
                'project_id': str(project.id),
            })
        enrollments = GroupBeneficiaryProjectEnrollment.objects.filter(
            project_id=project.id, is_deleted=False
        )
        self.assertEqual(enrollments.count(), 0)

    def test_group_enrollment_conflict_names_group_and_existing_project(self):
        assigned_project = create_project(
            f'Assigned group project {uuid_lib.uuid4()}',
            self.benefit_plan,
            self.user.username,
            target_beneficiaries=2,
        )
        target_project = create_project(
            f'Target group project {uuid_lib.uuid4()}',
            self.benefit_plan,
            self.user.username,
            target_beneficiaries=2,
        )
        service = ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.GROUP
        )
        service.enroll_project({
            'ids': [self.group_beneficiary_uuids[0]],
            'project_id': str(assigned_project.id),
        })

        with self.assertRaises(ValueError) as context:
            service.enroll_project({
                'ids': [self.group_beneficiary_uuids[0]],
                'project_id': str(target_project.id),
            })

        message = str(context.exception)
        self.assertIn('already attached to another project in this phase', message)
        self.assertIn('GRP1', message)
        self.assertIn(assigned_project.name, message)

    def test_group_assignment_conflict_query_uses_group_candidates(self):
        assigned_project = create_project(
            f'Assigned group project {uuid_lib.uuid4()}',
            self.benefit_plan,
            self.user.username,
            allows_multiple_enrollments=False,
        )
        target_project = create_project(
            f'Target group project {uuid_lib.uuid4()}',
            self.benefit_plan,
            self.user.username,
            allows_multiple_enrollments=True,
        )
        ProjectEnrollmentService(
            self.user, ProjectEnrollmentService.GROUP
        ).enroll_project({
            'ids': [self.group_beneficiary_uuids[0]],
            'project_id': str(assigned_project.id),
        })
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))

        with patch("project_social_protection.schema.Query._check_permissions"), \
                patch.object(
                    Project,
                    "get_queryset",
                    return_value=Project.objects.filter(pk=target_project.pk),
                ):
            conflicts = Query().resolve_project_assignment_conflicts(
                info,
                target_project.pk,
                [self.group_beneficiary_uuids[0]],
                group=True,
            )

        self.assertEqual(len(conflicts), 1)
        self.assertIsNone(conflicts[0]["project_name"])
