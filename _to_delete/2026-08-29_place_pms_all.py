"""ONE-COMMAND placement of PMS Phases A+B+C into the repo.

Put these two files in the repo root (C:\\Users\\Lenovo\\Documents\\GitHub\\attendance):

    2026-08-29_pms_phase_a_b_c_bundle.zip
    2026-08-29_place_pms_all.py            (this file)

Then, from the repo root:

    python 2026-08-29_place_pms_all.py            # dry run — shows the full plan, writes NOTHING
    python 2026-08-29_place_pms_all.py --apply    # does everything

WHAT --apply DOES, in order
---------------------------
1. Extracts every payroll/* file from the zip into place (all NEW files —
   if one already exists with different content it is listed and only
   overwritten because the bundle is the tested, later version).
2. Appends the PMS models block to the END of payroll/models.py
   (skipped automatically if the block is already there; line endings
   matched to models.py).
3. Patches payroll/urls.py — import + all 24 pms routes before the final ].
4. Patches attendance/templates/attendance/base.html — one "Sales PMS"
   sidebar link after Team Performance (fallback: after Payslip History).

Safe to run twice: every step detects its own marker and reports
"already done" instead of duplicating. Anchor-matched patches REFUSE
loudly rather than guess. Nothing is written on a refusal.

After this, the server steps (run on 172.16.6.104 after commit+push):
    git pull
    python manage.py makemigrations --check --dry-run   # must be silent
    python manage.py migrate payroll                    # 0039_pms + 0040_pms_portal
    python manage.py seed_pms                           # review, then --apply
    sudo systemctl restart attendance-staging
"""
import argparse
import difflib
import io
import os
import re
import sys
import zipfile

ZIP = '2026-08-29_pms_phase_a_b_c_bundle.zip'
MODELS = os.path.join('payroll', 'models.py')
URLS = os.path.join('payroll', 'urls.py')
BASE = os.path.join('attendance', 'templates', 'attendance', 'base.html')

MODELS_MARKER = 'class PmsTeam(models.Model)'

URL_IMPORT = 'from . import views_pms, views_pms_portal'

URL_BLOCK = """
    # PMS — Remote Sales Performance (Phases B + C). Views live in
    # views_pms.py / views_pms_portal.py, never in the views.py monolith
    # (standing rule). Names and paths match the sandbox URLConf the test
    # suites ran against — change one, change both.
    path('pms/', views_pms.pms_cycles, name='pms_cycles'),
    path('pms/create/', views_pms.pms_cycle_create, name='pms_cycle_create'),
    path('pms/<int:cycle_id>/advance/', views_pms.pms_cycle_advance, name='pms_cycle_advance'),
    path('pms/<int:cycle_id>/targets/', views_pms.pms_targets, name='pms_targets'),
    path('pms/<int:cycle_id>/targets/save/', views_pms.pms_target_save, name='pms_target_save'),
    path('pms/<int:cycle_id>/targets/suggest/', views_pms.pms_targets_suggest, name='pms_targets_suggest'),
    path('pms/<int:cycle_id>/targets/approve/', views_pms.pms_targets_approve, name='pms_targets_approve'),
    path('pms/<int:cycle_id>/input/', views_pms.pms_input, name='pms_input'),
    path('pms/<int:cycle_id>/input/save/', views_pms.pms_actual_save, name='pms_actual_save'),
    path('pms/<int:cycle_id>/scorecard/<int:profile_id>/', views_pms.pms_scorecard, name='pms_scorecard'),
    path('pms/<int:cycle_id>/calibration/', views_pms.pms_calibration, name='pms_calibration'),
    path('pms/<int:cycle_id>/calibration/move/', views_pms.pms_calibrate_move, name='pms_calibrate_move'),
    path('pms/<int:cycle_id>/dashboard/', views_pms.pms_dashboard, name='pms_dashboard'),
    path('pms/<int:cycle_id>/import/', views_pms.pms_import, name='pms_import'),
    path('pms/<int:cycle_id>/import/preview/', views_pms.pms_import_preview, name='pms_import_preview'),
    path('pms/<int:cycle_id>/import/apply/', views_pms.pms_import_apply, name='pms_import_apply'),
    path('pms/actions/', views_pms.pms_actions, name='pms_actions'),
    path('pms/actions/<int:action_id>/update/', views_pms.pms_action_update, name='pms_action_update'),
    path('pms/checkpoints/<int:checkpoint_id>/save/', views_pms.pms_checkpoint_save, name='pms_checkpoint_save'),
    path('pms/link-user/', views_pms.pms_link_user, name='pms_link_user'),
    # PMS Phase C — TL portal. DIFFERENT gate on purpose: these views check the
    # portal_user link on PmsProfile, not the payroll section grant. A TL login
    # sees exactly one team — its own.
    path('pms/my-team/', views_pms_portal.portal_home, name='pms_portal_home'),
    path('pms/my-team/<int:cycle_id>/', views_pms_portal.portal_input, name='pms_portal_input'),
    path('pms/my-team/<int:cycle_id>/save/', views_pms_portal.portal_actual_save, name='pms_portal_actual_save'),
    path('pms/my-team/<int:cycle_id>/scorecard/<int:profile_id>/', views_pms_portal.portal_scorecard, name='pms_portal_scorecard'),
"""

SIDEBAR_ITEM = """                    <a href="{% url 'pms_cycles' %}"
                        class="sidebar-item {% if request.resolver_match.url_name in 'pms_cycles,pms_targets,pms_input' %}active{% endif %}"
                        title="Sales PMS — monthly performance cycles">
                        <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z"/></svg>
                        <span class="sidebar-item-text">Sales PMS</span>
                    </a>
"""


def read(path):
    raw = open(path, 'rb').read()
    return raw.decode('utf-8').replace('\r\n', '\n'), b'\r\n' in raw


def write(path, text, crlf):
    out = text.replace('\n', '\r\n') if crlf else text
    with io.open(path, 'wb') as fh:
        fh.write(out.encode('utf-8'))


def show_diff(path, before, after):
    print('')
    sys.stdout.writelines(difflib.unified_diff(
        before.splitlines(True), after.splitlines(True),
        fromfile=path, tofile=path + ' (patched)', n=2))
    print('')


# ── step 1: files from the zip ───────────────────────────────────────────────

def plan_extract(zf):
    """[(member, dest, state)] for payroll/* members; state in new/same/differs."""
    plan = []
    for m in zf.namelist():
        if not m.startswith('payroll/') or m.endswith('/'):
            continue
        dest = m.replace('/', os.sep)
        if not os.path.exists(dest):
            plan.append((m, dest, 'new'))
        elif open(dest, 'rb').read() == zf.read(m):
            plan.append((m, dest, 'same'))
        else:
            plan.append((m, dest, 'DIFFERS -> will be replaced by the tested bundle version'))
    return plan


# ── step 2: models block append ──────────────────────────────────────────────

def plan_models(zf):
    src, crlf = read(MODELS)
    if MODELS_MARKER in src:
        return None, crlf, 'already done — the PMS models block is in models.py'
    block = zf.read('pms_models_block.py').decode('utf-8').replace('\r\n', '\n')
    if not src.endswith('\n'):
        src += '\n'
    return src + '\n' + block, crlf, None


# ── step 3: urls patch ───────────────────────────────────────────────────────

def patch_urls(src):
    if 'views_pms' in src:
        return None, 'already done'
    lines = src.split('\n')
    imp_idx = None
    for i, line in enumerate(lines):
        if re.match(r'^from \. import \w', line):
            imp_idx = i
        if line.startswith('urlpatterns'):
            break
    if imp_idx is None:
        return None, 'no `from . import ...` line found before urlpatterns'
    close_idx = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == ']':
            close_idx = i
            break
    if close_idx is None or close_idx <= imp_idx:
        return None, 'closing `]` of urlpatterns not found'
    lines.insert(close_idx, URL_BLOCK.strip('\n'))
    lines.insert(imp_idx + 1, URL_IMPORT)
    return '\n'.join(lines), None


# ── step 4: sidebar patch ────────────────────────────────────────────────────

def patch_base(src):
    if 'pms_cycles' in src:
        return None, 'already done'
    lines = src.split('\n')

    def find_item(label):
        for i, line in enumerate(lines):
            if ('<span class="sidebar-item-text">%s</span>' % label) in line:
                for j in range(i + 1, min(i + 4, len(lines))):
                    if lines[j].strip() == '</a>':
                        return j
        return None

    at = find_item('Team Performance')
    used = 'after Team Performance'
    if at is None:
        at = find_item('Payslip History')
        used = 'after Payslip History'
    if at is None:
        return None, 'neither the Team Performance nor the Payslip History sidebar item was found'
    lines.insert(at + 1, SIDEBAR_ITEM.rstrip('\n'))
    print('  sidebar anchor: %s (line %d)' % (used, at + 1))
    return '\n'.join(lines), None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    opts = ap.parse_args()

    for path in (MODELS, URLS, BASE):
        if not os.path.exists(path):
            print('ERROR: run this from the repo root — %s not found here.' % path)
            return 1
    if not os.path.exists(ZIP):
        print('ERROR: %s not found here. Put the bundle zip next to this script.' % ZIP)
        return 1

    zf = zipfile.ZipFile(ZIP)

    print('STEP 1 — files from the bundle')
    extract_plan = plan_extract(zf)
    for _, dest, state in extract_plan:
        print('  %-58s %s' % (dest, state))

    print('')
    print('STEP 2 — append PMS models block to %s' % MODELS)
    models_new, models_crlf, models_note = plan_models(zf)
    if models_note:
        print('  ' + models_note)
    else:
        n = len(zf.read('pms_models_block.py').decode('utf-8').splitlines())
        print('  will append %d lines at the end (14 Pms* models, incl. portal_user)' % n)

    print('')
    print('STEP 3 — routes into %s' % URLS)
    urls_src, urls_crlf = read(URLS)
    urls_new, urls_note = patch_urls(urls_src)
    if urls_note == 'already done':
        print('  already done')
    elif urls_note:
        print('  ERROR: %s. NOTHING was written to ANY file.' % urls_note)
        print('  Send me the file and I will re-cut the patch.')
        return 1
    else:
        show_diff(URLS, urls_src, urls_new)

    print('STEP 4 — sidebar link into %s' % BASE)
    base_src, base_crlf = read(BASE)
    base_new, base_note = patch_base(base_src)
    if base_note == 'already done':
        print('  already done')
    elif base_note:
        print('  ERROR: %s. NOTHING was written to ANY file.' % base_note)
        return 1
    else:
        show_diff(BASE, base_src, base_new)

    if not opts.apply:
        print('')
        print('DRY RUN — nothing was written. Re-run with --apply to do all of the above.')
        return 0

    # ── write everything ────────────────────────────────────────────────────
    for m, dest, state in extract_plan:
        if state == 'same':
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'wb') as fh:
            fh.write(zf.read(m))
        print('WROTE   %s' % dest)
    if models_new is not None:
        write(MODELS, models_new, models_crlf)
        print('APPENDED PMS models block to %s' % MODELS)
    if urls_new is not None:
        write(URLS, urls_new, urls_crlf)
        print('PATCHED %s' % URLS)
    if base_new is not None:
        write(BASE, base_new, base_crlf)
        print('PATCHED %s' % BASE)

    print('')
    print('DONE. Laptop side is complete. Now commit and push:')
    print('    git add payroll attendance')
    print('    git commit -m "PMS phases A-C: engine, screens, calibration, TL portal"')
    print('    git push')
    print('Then on the server (172.16.6.104):')
    print('    git pull')
    print('    python manage.py makemigrations --check --dry-run   # must be silent')
    print('    python manage.py migrate payroll        # 0039_pms + 0040_pms_portal')
    print('    python manage.py seed_pms          # review, then: seed_pms --apply')
    print('    sudo systemctl restart attendance-staging')
    return 0


if __name__ == '__main__':
    sys.exit(main())
