/* Attendance Report page JavaScript — unified in-house + remote report */

// ============================================
// Live Search (client-side, no page reload)
// ============================================

document.addEventListener('DOMContentLoaded', function () {
    const searchInput = document.getElementById('reportSearchInput');
    if (!searchInput) return;

    const rows = document.querySelectorAll('.emp-row[data-name]');
    const emptyState = document.getElementById('liveSearchEmpty');
    const table = document.querySelector('.emp-table');

    function applyLiveSearch() {
        const term = searchInput.value.trim().toLowerCase();
        let visibleCount = 0;

        rows.forEach(function (row) {
            const match = !term || row.dataset.name.indexOf(term) !== -1;
            row.style.display = match ? '' : 'none';
            if (match) visibleCount++;
        });

        const noMatches = term && visibleCount === 0;
        if (table) table.style.display = noMatches ? 'none' : '';
        if (emptyState) emptyState.style.display = noMatches ? 'flex' : 'none';
    }

    searchInput.addEventListener('input', applyLiveSearch);

    // Filtering is live now — don't let Enter trigger a full page reload
    searchInput.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') e.preventDefault();
    });

    applyLiveSearch();
});

// ============================================
// Download Functions
// ============================================

function toggleDownloadMenu() {
    const menu = document.getElementById('downloadMenu');
    menu.classList.toggle('show');
}

// Close dropdown when clicking outside
document.addEventListener('click', function (e) {
    if (!e.target.closest('.download-dropdown')) {
        const menu = document.getElementById('downloadMenu');
        if (menu) menu.classList.remove('show');
    }
});

function downloadEmployeeReport(employeeId, employeeName) {
    const config = window.reportConfig || {};
    const baseUrl = config.downloadEmployeeReportUrl || '/report/download/employee/0/';
    const month = config.selectedMonth;
    const year = config.selectedYear;

    const url = baseUrl.replace('/0/', '/' + employeeId + '/') + '?month=' + month + '&year=' + year;
    const filename = employeeName.replace(/\s+/g, '_') + '_Attendance_' + year + '_' + month + '.xlsx';

    fetch(url)
        .then(response => response.blob())
        .then(blob => {
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = filename;
            document.body.appendChild(link);
            link.click();
            document.body.removeChild(link);
            URL.revokeObjectURL(link.href);
        })
        .catch(error => console.error('Download failed:', error));
}

function downloadReport() {
    const config = window.reportConfig || {};
    const baseUrl = config.downloadReportUrl || '/report/download/';
    const month = config.selectedMonth;
    const year = config.selectedYear;
    const showInactive = config.showInactive ? '&show_inactive=1' : '';

    const url = baseUrl + '?month=' + month + '&year=' + year + showInactive;
    const filename = 'Attendance_Report_' + year + '_' + month + '.xlsx';

    fetch(url)
        .then(response => response.blob())
        .then(blob => {
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = filename;
            document.body.appendChild(link);
            link.click();
            document.body.removeChild(link);
            URL.revokeObjectURL(link.href);
        })
        .catch(error => console.error('Download failed:', error));
}

function downloadRemoteEmployeeReport(employeeId, employeeName) {
    const config = window.reportConfig || {};
    const baseUrl = config.downloadRemoteEmployeeReportUrl || '/report/remote/download/employee/0/';
    const month = config.selectedMonth;
    const year = config.selectedYear;

    const url = baseUrl.replace('/0/', '/' + employeeId + '/') + '?month=' + month + '&year=' + year;
    const filename = employeeName.replace(/\s+/g, '_') + '_Remote_Stats_' + year + '_' + month + '.xlsx';

    fetch(url)
        .then(r => r.blob())
        .then(blob => {
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(a.href);
        })
        .catch(err => console.error('Download failed:', err));
}

function downloadRemoteReport() {
    const config = window.reportConfig || {};
    const baseUrl = config.downloadRemoteReportUrl || '/report/remote/download/';
    const month = config.selectedMonth;
    const year = config.selectedYear;
    const showInactive = config.showInactive ? '&show_inactive=1' : '';

    const url = baseUrl + '?month=' + month + '&year=' + year + showInactive;
    const filename = 'Remote_Attendance_Report_' + year + '_' + month + '.xlsx';

    fetch(url)
        .then(r => r.blob())
        .then(blob => {
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(a.href);
        })
        .catch(err => console.error('Download failed:', err));
}

// ============================================
// Calendar Day Classification
// ============================================

document.addEventListener('DOMContentLoaded', function () {
    const config = window.reportConfig || {};
    const year = config.selectedYear;
    const month = config.selectedMonth;

    document.querySelectorAll('.calendar-day.has-day.no-record').forEach(function (dayEl) {
        if (dayEl.classList.contains('future-day')) return;

        const dayNum = parseInt(dayEl.querySelector('.day-number').textContent);
        const date = new Date(year, month - 1, dayNum);

        if (date.getDay() === 0) { // Sunday
            dayEl.classList.add('sunday');
            const noWorkEl = dayEl.querySelector('.no-work');
            if (noWorkEl) noWorkEl.textContent = 'Holiday';
        }
    });
});

// ============================================
// In-place refresh (keeps the calendar modal open)
// ============================================

/**
 * Re-fetch the current report page in the background and swap in the fresh markup
 * for one employee only — their calendar panel inside the open modal, and their row
 * in the list behind it. Used instead of window.location.reload() after an edit so
 * the admin stays on the same employee's calendar and can keep marking days.
 *
 * The server re-renders the day cells (status, colours, summary totals), so nothing
 * about the status calculation is duplicated here.
 *
 * @param {string} empKey  "<kind>-<id>", e.g. "inhouse-12"
 * @param {number} [day]   day-of-month to flash as just-saved
 */
function refreshEmployeeView(empKey, day) {
    return fetch(window.location.href, {
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' }
    })
        .then(response => response.text())
        .then(html => {
            const doc = new DOMParser().parseFromString(html, 'text/html');

            const freshPanel = doc.getElementById('cal-' + empKey);
            const livePanel = document.getElementById('cal-' + empKey);
            if (freshPanel && livePanel) {
                livePanel.innerHTML = freshPanel.innerHTML;
                if (day) flashDayCell(livePanel, day);
            }

            const selector = '.emp-row[data-emp-key="' + empKey + '"]';
            const freshRow = doc.querySelector(selector);
            const liveRow = document.querySelector(selector);
            if (freshRow && liveRow) {
                // Preserve the live-search visibility the row already had.
                const display = liveRow.style.display;
                liveRow.innerHTML = freshRow.innerHTML;
                liveRow.className = freshRow.className;
                liveRow.style.display = display;
            }
        })
        .catch(() => { /* stale figures are recoverable; a lost modal is not */ });
}

function flashDayCell(panel, day) {
    const cells = panel.querySelectorAll('.att-d');
    for (const cell of cells) {
        const dn = cell.querySelector('.dn');
        if (dn && dn.textContent.trim() === String(day)) {
            cell.classList.add('just-saved');
            setTimeout(() => cell.classList.remove('just-saved'), 1600);
            break;
        }
    }
}

// ============================================
// Edit Modal Functions (in-house)
// ============================================

// Shift for the day currently open in the editor, used by the quick-mark
// buttons. Set from the day cell (which knows its own Saturday / special-period
// shift) with the employee's default as a fallback for days that have none.
let currentEditShift = { start: '', end: '', isSaturday: false };

function openEditModal(employeeId, employeeName, day, firstIn, lastOut, isWfh, isPaidLeave,
                       shiftStart, shiftEnd) {
    const modal = document.getElementById('editModal');
    if (!modal) return;

    const config = window.reportConfig || {};
    const selectedYear = config.selectedYear;
    const selectedMonth = config.selectedMonth;

    // Format date as YYYY-MM-DD
    const dateStr = `${selectedYear}-${String(selectedMonth).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
    const displayDate = new Date(selectedYear, selectedMonth - 1, day).toLocaleDateString('en-US', {
        weekday: 'short', month: 'short', day: 'numeric'
    });

    document.getElementById('modalEmployeeName').textContent = employeeName;
    document.getElementById('modalDate').textContent = displayDate;
    document.getElementById('editEmployeeId').value = employeeId;
    document.getElementById('editDate').value = dateStr;
    document.getElementById('editFirstIn').value = firstIn || '';
    document.getElementById('editLastOut').value = lastOut || '';
    document.getElementById('editWfh').checked = isWfh || false;
    document.getElementById('editPaidLeave').checked = isPaidLeave || false;

    // Sundays carry no shift of their own — fall back to the employee's.
    const panel = document.getElementById('cal-inhouse-' + employeeId);
    currentEditShift = {
        start: shiftStart || (panel && panel.dataset.defaultShiftStart) || '',
        end: shiftEnd || (panel && panel.dataset.defaultShiftEnd) || '',
        isSaturday: new Date(selectedYear, selectedMonth - 1, day).getDay() === 6
    };
    document.querySelectorAll('.qm-btn').forEach(b => b.classList.remove('active'));
    const hint = document.getElementById('quickMarkHint');
    if (hint) {
        hint.textContent = currentEditShift.start && currentEditShift.end
            ? `Present fills ${currentEditShift.start}–${currentEditShift.end} (this day's shift). Review, then save.`
            : 'No shift on file for this day — enter the times by hand.';
    }

    // Clear any previous messages
    const msgEl = document.getElementById('modalMessage');
    msgEl.style.display = 'none';
    msgEl.className = 'modal-message';

    modal.classList.add('show');
}

function closeEditModal() {
    const modal = document.getElementById('editModal');
    if (modal) {
        modal.classList.remove('show');
    }
}

/**
 * Fill the day editor for one of the three states HR marks by hand.
 *
 * The times are what the server scores, so they are chosen to land on the
 * intended status under the existing rules in _compute_inhouse_calendar:
 *   present — exactly the day's shift, so first_in <= shift_start (not late)
 *             and worked seconds >= the shift's duration.
 *   half    — arrival after 12:00, which is what makes a day a half day.
 *   absent  — no times at all, and no WFH/paid-leave flag that would override.
 *
 * Nothing is saved here; the fields stay editable so an unusual day can be
 * adjusted before saving.
 */
function setQuickMarkHint(text) {
    const hint = document.getElementById('quickMarkHint');
    if (hint) hint.textContent = text;
}

function quickMark(kind) {
    const firstIn = document.getElementById('editFirstIn');
    const lastOut = document.getElementById('editLastOut');
    const wfh = document.getElementById('editWfh');
    const paidLeave = document.getElementById('editPaidLeave');

    if (kind === 'present') {
        if (!currentEditShift.start || !currentEditShift.end) {
            setQuickMarkHint('No shift on file for this day — enter the times by hand.');
            return;
        }
        firstIn.value = currentEditShift.start;
        lastOut.value = currentEditShift.end;
        wfh.checked = false;
        paidLeave.checked = false;
    } else if (kind === 'half') {
        if (!currentEditShift.end) {
            setQuickMarkHint('No shift end on file for this day — enter the times by hand.');
            return;
        }
        // 12:30 rather than 12:00 so a shift that itself starts at noon still
        // reads as an after-noon arrival.
        firstIn.value = '12:30';
        lastOut.value = currentEditShift.end;
        wfh.checked = false;
        paidLeave.checked = false;
        if (currentEditShift.isSaturday) {
            // Saturday is a 10:00–14:00 shift and the half-day rule is
            // "arrived after noon", which Saturday is explicitly excluded from.
            // Say so rather than let the saved day come back as Late.
            setQuickMarkHint('Heads up: Saturday has no half-day state — this will save as Late/Early.');
        }
    } else if (kind === 'absent') {
        firstIn.value = '';
        lastOut.value = '';
        wfh.checked = false;
        paidLeave.checked = false;
    }

    document.querySelectorAll('.qm-btn').forEach(b => b.classList.remove('active'));
    const map = { present: '.qm-present', half: '.qm-half', absent: '.qm-absent' };
    const btn = document.querySelector(map[kind]);
    if (btn) btn.classList.add('active');
}

// Handle edit form submission
document.addEventListener('DOMContentLoaded', function () {
    const editForm = document.getElementById('editAttendanceForm');
    if (editForm) {
        editForm.addEventListener('submit', function (e) {
            e.preventDefault();

            const saveBtn = document.getElementById('saveBtn');
            const msgEl = document.getElementById('modalMessage');
            const config = window.reportConfig || {};

            saveBtn.disabled = true;
            saveBtn.textContent = 'Saving...';

            const formData = {
                employee_id: document.getElementById('editEmployeeId').value,
                date: document.getElementById('editDate').value,
                first_in: document.getElementById('editFirstIn').value || null,
                last_out: document.getElementById('editLastOut').value || null,
                is_work_from_home: document.getElementById('editWfh').checked,
                is_paid_leave: document.getElementById('editPaidLeave').checked
            };

            fetch(config.updateAttendanceUrl || '/api/attendance/update/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify(formData)
            })
                .then(response => response.json())
                .then(data => {
                    saveBtn.disabled = false;
                    saveBtn.textContent = 'Save Changes';

                    if (data.success) {
                        msgEl.className = 'modal-message success';
                        msgEl.textContent = '✓ ' + data.message;
                        msgEl.style.display = 'block';

                        const empKey = 'inhouse-' + formData.employee_id;
                        const day = parseInt(formData.date.slice(8, 10), 10);
                        refreshEmployeeView(empKey, day).then(() => { closeEditModal(); });
                    } else {
                        msgEl.className = 'modal-message error';
                        msgEl.textContent = '✗ ' + (data.error || 'Failed to save');
                        msgEl.style.display = 'block';
                    }
                })
                .catch(error => {
                    saveBtn.disabled = false;
                    saveBtn.textContent = 'Save Changes';
                    msgEl.className = 'modal-message error';
                    msgEl.textContent = '✗ Network error. Please try again.';
                    msgEl.style.display = 'block';
                });
        });
    }

    // Close modal when clicking outside
    document.getElementById('editModal')?.addEventListener('click', function (e) {
        if (e.target === this) {
            closeEditModal();
        }
    });
});

// ============================================
// Edit Modal Functions (remote)
// ============================================

function openRemoteEditModal(employeeId, employeeName, day, talkMinutes, answeredCalls) {
    const config = window.reportConfig || {};
    const year = config.selectedYear;
    const month = config.selectedMonth;

    const monthStr = String(month).padStart(2, '0');
    const dayStr = String(day).padStart(2, '0');
    const dateStr = year + '-' + monthStr + '-' + dayStr;

    const dateObj = new Date(year, month - 1, day);
    const displayDate = dateObj.toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' });

    document.getElementById('remoteModalEmployeeName').textContent = employeeName;
    document.getElementById('remoteModalDate').textContent = displayDate;
    document.getElementById('remoteEditEmployeeId').value = employeeId;
    document.getElementById('remoteEditDate').value = dateStr;
    document.getElementById('remoteEditTalkMinutes').value = talkMinutes || 0;
    document.getElementById('remoteEditAnsweredCalls').value = answeredCalls || 0;

    const msg = document.getElementById('remoteModalMessage');
    msg.style.display = 'none';
    msg.className = 'modal-message';

    document.getElementById('remoteEditModal').classList.add('show');
}

function closeRemoteEditModal() {
    document.getElementById('remoteEditModal').classList.remove('show');
}

document.addEventListener('DOMContentLoaded', function() {
    const form = document.getElementById('remoteEditForm');
    if (!form) return;

    form.addEventListener('submit', function(e) {
        e.preventDefault();
        const config = window.reportConfig || {};
        const saveBtn = document.getElementById('remoteSaveBtn');
        const msg = document.getElementById('remoteModalMessage');

        const payload = {
            employee_id: parseInt(document.getElementById('remoteEditEmployeeId').value),
            date: document.getElementById('remoteEditDate').value,
            talk_minutes: parseInt(document.getElementById('remoteEditTalkMinutes').value) || 0,
            answered_calls: parseInt(document.getElementById('remoteEditAnsweredCalls').value) || 0,
        };

        saveBtn.disabled = true;
        saveBtn.textContent = 'Saving…';

        fetch(config.updateRemoteAttendanceUrl || '/api/remote/attendance/update/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken(),
            },
            body: JSON.stringify(payload),
        })
        .then(r => r.json())
        .then(data => {
            if (data.success) {
                msg.textContent = 'Saved.';
                msg.className = 'modal-message success';
                msg.style.display = 'block';
                saveBtn.disabled = false;
                saveBtn.textContent = 'Save Changes';

                const empKey = 'remote-' + payload.employee_id;
                const day = parseInt(payload.date.slice(8, 10), 10);
                refreshEmployeeView(empKey, day).then(function() { closeRemoteEditModal(); });
            } else {
                msg.textContent = data.error || 'Failed to save.';
                msg.className = 'modal-message error';
                msg.style.display = 'block';
                saveBtn.disabled = false;
                saveBtn.textContent = 'Save Changes';
            }
        })
        .catch(function() {
            msg.textContent = 'Network error. Please try again.';
            msg.className = 'modal-message error';
            msg.style.display = 'block';
            saveBtn.disabled = false;
            saveBtn.textContent = 'Save Changes';
        });
    });

    // Close edit modal on backdrop click
    const remoteEditModalEl = document.getElementById('remoteEditModal');
    if (remoteEditModalEl) {
        remoteEditModalEl.addEventListener('click', function(e) {
            if (e.target === this) closeRemoteEditModal();
        });
    }

    // Esc closes whichever edit modal is open first, before falling through to the
    // calendar modal's own Esc handler
    document.addEventListener('keydown', function(e) {
        if (e.key !== 'Escape') return;
        const remoteModal = document.getElementById('remoteEditModal');
        const inhouseModal = document.getElementById('editModal');
        if (remoteModal && remoteModal.classList.contains('show')) {
            closeRemoteEditModal();
            e.preventDefault();
        } else if (inhouseModal && inhouseModal.classList.contains('show')) {
            closeEditModal();
            e.preventDefault();
        }
    });
});

// Request Approval Modal functions are defined in base.js
// Do not duplicate them here to avoid overriding the instant approval logic

// ============================================
// Utility Functions
// ============================================

function getCsrfToken() {
    const el = document.querySelector('[name=csrfmiddlewaretoken]');
    if (el) return el.value;
    const cookie = document.cookie.split(';').find(c => c.trim().startsWith('csrftoken='));
    return cookie ? cookie.split('=')[1].trim() : '';
}
