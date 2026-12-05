"""The admin login leads back to the employee portal, the portal never advertises the admin
login, and each side says which one it is."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from attendance.models import Employee


class LoginPageLinkTests(TestCase):
    def test_admin_login_links_back_to_employee_portal(self):
        response = self.client.get(reverse('login'))
        self.assertContains(response, f'href="{reverse("employee_login")}"')
        self.assertContains(response, 'Back to employee portal')

    def test_employee_login_does_not_advertise_admin_login(self):
        response = self.client.get(reverse('employee_login'))
        self.assertNotContains(response, f'href="{reverse("login")}"')
        self.assertNotContains(response, 'dministrator')

    def test_way_back_survives_a_failed_admin_login(self):
        response = self.client.post(reverse('login'), {'username': 'x', 'password': 'y'})
        self.assertContains(response, 'Back to employee portal')


class PortalIdentityTests(TestCase):
    def test_employee_pages_are_marked_as_employee_portal(self):
        employee = Employee.objects.create(person_id='9001', name='Test Person')
        session = self.client.session
        session.update({'employee_id': employee.id, 'employee_type': 'inhouse', 'employee_name': employee.name})
        session.save()
        for name in ('employee_portal', 'employee_change_password'):
            response = self.client.get(reverse(name))
            self.assertContains(response, '<body class="portal-employee">')
            self.assertNotContains(response, 'Administrator Console')

    def test_admin_pages_are_marked_as_administrator_console(self):
        self.client.force_login(User.objects.create_superuser('boss', password='x'))
        response = self.client.get(reverse('report'))
        self.assertContains(response, 'Administrator Console')
        self.assertNotContains(response, 'portal-employee')
