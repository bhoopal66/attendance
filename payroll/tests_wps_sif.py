"""WPS SIF from the sealed figures (bhoopal, 13 Dec 2026)."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from attendance.models import AuditLog, Employee, RemoteEmployee, UserProfile
from payroll.models import PayrollRun

EST = '1000000000001'
JUMBO_EST = '2000000000002'


@override_settings(WPS_EMPLOYER_ID=EST, WPS_EMPLOYER_BANK_ROUTING='803320101',
                   WPS_JUMBO_EMPLOYER_ID=JUMBO_EST, WPS_JUMBO_BANK_ROUTING='602620101')
class WpsSifTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'b@x.com', 'pw')
        self.hr = User.objects.create_superuser('hr', 'h@x.com', 'pw')
        UserProfile.objects.update_or_create(user=self.hr, defaults={
            'sections_restricted': True, 'allowed_sections': ['payroll'], 'role': 'hr_admin'})
        base = dict(joining_date=datetime.date(2025, 1, 1), currency='AED', salary_cycle_start_day=1,
                    bank_routing_code='803320101', bank_account_number='AE070331234567890123456')
        self.a = Employee.objects.create(person_id='1', name='Alpha', salary=Decimal('5000'),
                                         mohre_person_number='10000000000001', **base)
        self.b = Employee.objects.create(person_id='2', name='Bravo', salary=Decimal('4000'),
                                         mohre_person_number='10000000000002', **base)
        self.j = Employee.objects.create(person_id='3', name='Jumbo Staff', salary=Decimal('3000'),
                                         visa_provider='Jumbo', mohre_person_number='10000000000003',
                                         **base)
        self.r = RemoteEmployee.objects.create(extension_id='9', name='Rem', salary=Decimal('100000'),
                                               currency='INR', joining_date=datetime.date(2025, 1, 1))
        self.run = PayrollRun.objects.create(
            year=2026, month=11, status='approved', sealed_at=timezone.now(), sealed_figures={
                f'inhouse:{self.a.pk}': 5250.0,     # 250 of incentive on top
                f'inhouse:{self.b.pk}': 3900.0,     # absence deducted
                f'inhouse:{self.j.pk}': 3000.0,
                f'remote:{self.r.pk}': 100000.0})

    def test_file_built_from_sealed_figures(self):
        from payroll import services_wps_sif as sif
        now = timezone.make_aware(datetime.datetime(2026, 12, 1, 9, 30, 5))
        data = sif.build(self.run, now=now)
        self.assertEqual((data['errors'], data['problems']), ([], []))
        f = data['files'][EST]
        self.assertEqual(f['filename'], f'{EST}261201093005.SIF')
        lines = f['content'].strip().split('\r\n')
        self.assertEqual(lines[0], 'EDR,10000000000001,803320101,AE070331234567890123456,'
                                   '2026-11-01,2026-11-30,30,5000.00,250.00,0')
        self.assertEqual(lines[1].split(',')[7:9], ['3900.00', '0.00'])
        self.assertEqual(lines[-1], f'SCR,{EST},803320101,2026-12-01,0930,112026,2,9150.00,AED,'
                                    'PAYROLL 2026-11')
        self.assertEqual(len(lines), 3)   # the Jumbo visa is in its own file, the remote contractor out
        self.assertEqual(len(data['left_out']), 1)
        # Separate file for Jumbo visa staff (bhoopal, 13 Dec 2026), under
        # Jumbo's establishment and sending bank, never Taamul's.
        j = data['files'][f'Jumbo-{JUMBO_EST}']
        jl = j['content'].strip().split('\r\n')
        self.assertEqual(len(jl), 2)
        self.assertTrue(jl[0].startswith('EDR,10000000000003,'))
        self.assertEqual(jl[-1].split(',')[1:3], [JUMBO_EST, '602620101'])
        self.assertEqual(jl[-1].split(',')[6:8], ['1', '3000.00'])
        self.assertEqual(j['filename'], f'{JUMBO_EST}261201093005.SIF')

    @override_settings(WPS_JUMBO_BANK_ROUTING='', WPS_JUMBO_EMPLOYER_ID='')
    def test_provider_file_problems_do_not_block_taamuls_file(self):
        from payroll import services_wps_sif as sif
        data = sif.build(self.run)
        self.assertEqual(data['blocked_groups'], {'Jumbo'})
        self.assertIn('Jumbo Staff (Jumbo visa file): missing or invalid establishment ID',
                      ' '.join(data['problems']))
        self.client.force_login(self.boss)
        self.assertEqual(self.client.get('/payroll/wps/2026/11/', {'establishment': EST}).status_code, 200)

    @override_settings(WPS_JUMBO_BANK_ROUTING='')
    def test_provider_file_needs_its_own_sending_bank(self):
        from payroll import services_wps_sif as sif
        data = sif.build(self.run)
        self.assertIn('WPS_JUMBO_BANK_ROUTING', ' '.join(data['problems']))
        self.client.force_login(self.boss)
        r = self.client.get('/payroll/wps/2026/11/', {'establishment': f'Jumbo-{JUMBO_EST}'})
        self.assertEqual(r.status_code, 400)

    def test_missing_person_id_blocks_the_download(self):
        self.b.mohre_person_number = ''
        self.b.save()
        self.client.force_login(self.boss)
        page = self.client.get('/payroll/wps/2026/11/')
        self.assertContains(page, 'Bravo: missing or invalid MOHRE person ID')
        r = self.client.get('/payroll/wps/2026/11/', {'establishment': EST})
        self.assertEqual(r.status_code, 400)

    def test_unapproved_or_unsealed_month_has_no_file(self):
        from payroll import services_wps_sif as sif
        self.run.status = 'checked'
        self.run.save()
        self.assertTrue(sif.build(self.run)['errors'])
        self.run.status, self.run.sealed_figures = 'approved', {}
        self.run.save()
        self.assertIn('before figures were sealed', sif.build(self.run)['errors'][0])

    @override_settings(WPS_EMPLOYER_BANK_ROUTING='')
    def test_employer_routing_code_required(self):
        from payroll import services_wps_sif as sif
        self.assertIn('WPS_EMPLOYER_BANK_ROUTING', sif.build(self.run)['errors'][0])

    def test_download_is_accounts_only_and_audited(self):
        self.client.force_login(self.hr)
        self.assertEqual(self.client.get('/payroll/wps/2026/11/', {'establishment': EST}).status_code, 403)
        self.client.force_login(self.boss)
        r = self.client.get('/payroll/wps/2026/11/', {'establishment': EST})
        self.assertEqual(r.status_code, 200)
        self.assertIn('.SIF', r['Content-Disposition'])
        self.assertTrue(r.content.decode().startswith('EDR,'))
        self.assertTrue(AuditLog.objects.filter(note__startswith='WPS file').exists())
