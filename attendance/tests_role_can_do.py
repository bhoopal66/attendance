"""Item 7 of "Build 1 to 9": one written list of what each role can do."""
from django.contrib.auth.models import User
from django.test import TestCase

from attendance.models import UserProfile
from attendance.role_can_do import ROLE_CAN_DO


class RoleCanDoTests(TestCase):
    def test_every_business_role_is_listed(self):
        listed = {key for key, *_ in ROLE_CAN_DO}
        real = {k for k, _ in UserProfile.ROLE_CHOICES if k}
        self.assertEqual(real - listed, set(), 'a role has no "can do" entry')

    def test_user_management_shows_the_table(self):
        u = User.objects.create_superuser('it', 'it@x.com', 'pw')
        UserProfile.objects.update_or_create(user=u, defaults={'is_it_admin': True})
        self.client.force_login(u)
        r = self.client.get('/user-management/')
        self.assertContains(r, 'What each role can do')
        self.assertContains(r, 'Confirms or queries each recorded payment')
