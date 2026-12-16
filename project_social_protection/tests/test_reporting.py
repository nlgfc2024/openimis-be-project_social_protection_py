from datetime import date

from django.test import TestCase

from core.test_helpers import create_test_interactive_user
from individual.models import Group, GroupIndividual, Individual
from location.models import Catchment, Location, MicroCatchment, MicroCatchmentCatchment
from project_social_protection.models import (
    Activity, GroupBeneficiaryProjectEnrollment, GroupBeneficiaryProjectTimeEntry, Project,
)
from project_social_protection.reporting import enrolment_fields, project_fields, user_name
from social_protection.reporting import completed_years
from social_protection.models import BenefitPlan, GroupBeneficiary


class ProjectReportFieldsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username="reportsforeman")
        levels = {}
        location = None
        for location_type in ["R", "D", "W", "V"]:
            location = Location.objects.create(type=location_type, code=f"PRP-{location_type}",
                                               name=f"Project {location_type}", parent=location, audit_user_id=-1)
            levels[location_type] = location
        micro = MicroCatchment.objects.create(code="PMC", name="Micro P", district=levels["R"], audit_user_id=-1)
        catchment = Catchment.objects.create(code="PC", name="Catchment P", audit_user_id=-1)
        MicroCatchmentCatchment.objects.create(micro_catchment=micro, catchment=catchment, audit_user_id=-1)

        plan = BenefitPlan(code="PRP", name="Phase P", type="GROUP")
        plan.save(username=cls.user.username)
        sector = Activity(name="Soil and water conservation")
        sector.save(username=cls.user.username)
        cls.project = Project(code="P1", name="Terraces", benefit_plan=plan, activity=sector, location=levels["D"],
                              micro_catchment=micro, target_beneficiaries=10, working_days=12,
                              status="IN_PROGRESS", foreman=cls.user)
        cls.project.save(username=cls.user.username)

        group = Group(code="PHH", location=levels["V"])
        group.save(username=cls.user.username)
        worker = Individual(first_name="Ann", last_name="Phiri", dob=date(1960, 1, 1), json_ext={"gender": "Female"})
        worker.save(username=cls.user.username)
        GroupIndividual(group=group, individual=worker, json_ext={"primary_worker": True}).save(
            username=cls.user.username)
        # Adding a member rebuilds the household's json_ext from its head; set the validated state afterwards
        Group.objects.filter(pk=group.pk).update(json_ext={"validation_status": "VERIFIED", "form_number": "F-9"})
        group.refresh_from_db()
        group_beneficiary = GroupBeneficiary(group=group, benefit_plan=plan, status="ACTIVE")
        group_beneficiary.save(username=cls.user.username)
        cls.enrolment = GroupBeneficiaryProjectEnrollment(group_beneficiary=group_beneficiary, project=cls.project)
        cls.enrolment.save(username=cls.user.username)
        for day, percent in ((1, 100), (2, 0), (3, 50)):
            GroupBeneficiaryProjectTimeEntry(enrollment=cls.enrolment, day_number=day,
                                             percent_complete=percent).save(username=cls.user.username)

    def test_project_fields(self):
        fields = project_fields(self.project)

        self.assertEqual(fields["sector"], "Soil and water conservation")
        self.assertEqual((fields["location"]["district"]["code"], fields["location"]["ta"]["code"]),
                         ("PRP-R", "PRP-D"))
        self.assertIsNone(fields["location"]["gvh"])
        self.assertEqual(fields["location"]["micro_catchment"], {"code": "PMC", "name": "Micro P"})
        self.assertEqual(fields["location"]["catchments"], ["Catchment P"])
        self.assertEqual(fields["enrolled_households"], 1)
        self.assertEqual(fields["foreman"], user_name(self.user))
        self.assertIsNone(fields["supervisor"])

    def test_enrolment_fields_count_worked_days_and_capture_dates(self):
        fields = enrolment_fields(self.enrolment, on=date(2026, 12, 11))

        self.assertEqual(fields["project"]["sector"], "Soil and water conservation")
        self.assertEqual(fields["household"], {"code": "PHH", "form_number": "F-9"})
        self.assertEqual((fields["primary_worker"]["gender"], fields["primary_worker"]["age_group"]),
                         ("Female", "Elderly (above 60)"))
        self.assertEqual((fields["days_worked"], fields["paid_days"]), (2, 1.5))
        captured = GroupBeneficiaryProjectTimeEntry.objects.get(enrollment=self.enrolment, day_number=1).date_created
        self.assertEqual(fields["worklog_dates"], sorted({captured.date(), *[
            entry.date_created.date() for entry in GroupBeneficiaryProjectTimeEntry.objects.filter(
                enrollment=self.enrolment)]}))
        self.assertEqual(fields["last_worklog_date"], fields["worklog_dates"][-1])

    def test_a_user_without_names_is_shown_by_login(self):
        self.assertIsNone(user_name(None))
        self.assertTrue(user_name(self.user))

    def test_ages_default_to_the_enrolment_date(self):
        worker = enrolment_fields(self.enrolment)["primary_worker"]

        self.assertEqual(worker["age"], completed_years(date(1960, 1, 1), self.enrolment.date_created.date()))

