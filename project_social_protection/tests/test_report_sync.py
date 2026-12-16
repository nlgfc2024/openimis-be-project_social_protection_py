from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import MagicMock, patch

from django.test import TestCase

from project_social_protection.models import (
    BeneficiaryProjectTimeEntry, GroupBeneficiaryProjectEnrollment, GroupBeneficiaryProjectTimeEntry,
)
from project_social_protection.report_sync import (
    logsheet_enrolments, on_logsheet_saved, queue_enrolments, sync_enrolments,
)

GROUP_SERVICE = SimpleNamespace(config={'time_entry_model': GroupBeneficiaryProjectTimeEntry})
LOGSHEET = {'time_entries': [{'enrollment_id': 'e2', 'day_number': 1, 'percent_complete': 50},
                             {'enrollment_id': 'e1', 'day_number': 2, 'clear': True},
                             {'enrollment_id': 'e2', 'day_number': 3, 'percent_complete': 100}]}


class LogsheetReportSyncTest(TestCase):
    def test_households_touched_by_a_group_logsheet(self):
        self.assertEqual(logsheet_enrolments(GROUP_SERVICE, LOGSHEET), ['e1', 'e2'])
        individual = SimpleNamespace(config={'time_entry_model': BeneficiaryProjectTimeEntry})
        self.assertEqual(logsheet_enrolments(individual, LOGSHEET), [])
        self.assertEqual(logsheet_enrolments(GROUP_SERVICE, None), [])

    @patch('project_social_protection.report_sync.queue_enrolments')
    @patch('project_social_protection.report_sync.work_document_class', return_value=object)
    def test_a_saved_logsheet_queues_its_households(self, _, queue):
        on_logsheet_saved(cls_=GROUP_SERVICE, data=[(LOGSHEET,), {}], result=None)
        queue.assert_called_once_with(['e1', 'e2'])

    @patch('project_social_protection.report_sync.queue_enrolments')
    @patch('project_social_protection.report_sync.work_document_class', return_value=None)
    def test_nothing_is_queued_without_the_reports_module(self, _, queue):
        on_logsheet_saved(cls_=GROUP_SERVICE, data=[(LOGSHEET,), {}], result=None)
        queue.assert_not_called()

    def test_the_rebuild_is_queued_after_the_commit(self):
        with patch('project_social_protection.tasks.index_household_work.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                queue_enrolments(['e1'])
                delay.assert_not_called()
        delay.assert_called_once_with(['e1'])

    def test_a_broker_failure_does_not_fail_the_save(self):
        with patch('project_social_protection.tasks.index_household_work.delay', side_effect=OSError("broker down")):
            with self.captureOnCommitCallbacks(execute=True):
                queue_enrolments(['e1'])

    def test_the_worker_rebuilds_the_enrolments(self):
        document = MagicMock()
        document.is_sync_disabled.return_value = False
        document.get_queryset.return_value = GroupBeneficiaryProjectEnrollment.objects.all()
        ids = [str(uuid4())]
        sync_enrolments(ids, document)

        queryset, action = document.update.call_args.args
        self.assertIn(ids[0].replace('-', ''), str(queryset.query).replace('-', ''))
        self.assertEqual(action, 'index')
        self.assertTrue(document.update.call_args.kwargs['from_celery'])

        document.reset_mock()
        document.is_sync_disabled.return_value = True
        sync_enrolments(ids, document)
        document.update.assert_not_called()
