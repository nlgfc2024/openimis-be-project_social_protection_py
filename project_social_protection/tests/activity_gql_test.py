import json
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase, BaseTestContext
from core.test_helpers import create_test_interactive_user, create_test_role
from project_social_protection.models import Activity
from project_social_protection.tests.test_helpers import find_or_create_activity


class ActivitiesGQLTest(openIMISGraphQLTestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username='Admin')
        cls.user_token = BaseTestContext(user=cls.user).get_jwt()
        username = cls.user.username

        cls.med_enroll_officer = create_test_interactive_user(
            username="noRight", roles=[create_test_role().id])
        cls.med_enroll_officer_token = BaseTestContext(user=cls.med_enroll_officer).get_jwt()

        cls.activity_1 = find_or_create_activity("Nutrition Outreach", username)
        cls.activity_2 = find_or_create_activity("School Enrollment Drive", username)
        cls.activity_2.abbreviation = "SED"
        cls.activity_2.save(username=username)
        cls.activity_3 = find_or_create_activity("Public Health Training", username)

    def test_activity_query(self):
        response = self.query(
            """
            query {
              activity(first: 10) {
                totalCount
                edges {
                  node {
                    id
                    name
                    abbreviation
                  }
                }
              }
            }
            """,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.user_token}"}
        )
        self.assertResponseNoErrors(response)

        data = json.loads(response.content)['data']['activity']
        self.assertEqual(data['totalCount'], 3)

        names_returned = [edge['node']['name'] for edge in data['edges']]
        self.assertIn("Nutrition Outreach", names_returned)
        self.assertIn("School Enrollment Drive", names_returned)
        self.assertIn("Public Health Training", names_returned)
        school_enrolment = next(
            edge['node'] for edge in data['edges']
            if edge['node']['name'] == "School Enrollment Drive"
        )
        self.assertEqual(school_enrolment['abbreviation'], "SED")

    def test_activity_search_matches_abbreviation(self):
        response = self.query(
            """
            query {
              activity(first: 10, search: "SED") {
                edges { node { name abbreviation } }
              }
            }
            """,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.user_token}"},
        )
        self.assertResponseNoErrors(response)
        nodes = json.loads(response.content)['data']['activity']['edges']
        self.assertEqual(
            [(edge['node']['name'], edge['node']['abbreviation']) for edge in nodes],
            [("School Enrollment Drive", "SED")],
        )

    def test_live_activity_abbreviation_is_unique(self):
        duplicate = Activity(name="Duplicate School Activity", abbreviation="SED")

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                duplicate.save(username=self.user.username)

    def test_activity_query_permission(self):
        query_str = '''
            query {
              activity(first: 10) {
                totalCount
                edges {
                  node {
                    id
                    name
                  }
                }
              }
            }
        '''

        # Anonymous User sees nothing
        response = self.query(query_str)

        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], _('unauthorized'))

        # Health Enrollment Officier (role=1) sees nothing
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.med_enroll_officer_token}"}
        )
        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], _('unauthorized'))
