"""Attendance reports and downloads are admin-only (bhoopal, 6 Dec 2026).

They were behind login_required alone, so any staff login could read and
download every employee's attendance.
"""
from django.contrib.auth.models import User
from django.test import TestCase

URLS = [
    '/report/',
    '/report/download/',
    '/report/download/employee/1/',
    '/report/remote/',
    '/report/remote/download/',
    '/report/remote/download/employee/1/',
    '/report/remote/download/employee/1/talktime/',
]


class ReportAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('staff', password='pw-12345')
        self.admin = User.objects.create_superuser('boss', password='pw-12345')

    def test_staff_refused_on_every_report_and_download(self):
        self.client.login(username='staff', password='pw-12345')
        for url in URLS:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 403)
                self.assertContains(r, 'administrators only', status_code=403)

    def test_staff_refusal_is_not_a_redirect_loop(self):
        self.client.login(username='staff', password='pw-12345')
        r = self.client.get('/report/', follow=True)
        self.assertEqual(r.redirect_chain, [])

    def test_admin_can_open_reports(self):
        self.client.login(username='boss', password='pw-12345')
        self.assertEqual(self.client.get('/report/').status_code, 200)
        self.assertEqual(self.client.get('/report/remote/', follow=True).status_code, 200)

    def test_anonymous_still_sent_to_login(self):
        r = self.client.get('/report/')
        self.assertEqual(r.status_code, 302)
        self.assertIn('/login/', r['Location'])
