import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { useSaveState } from '../hooks/useSaveState';
import { AlertBanner, Badge, Button, Card, FormField, LoadingState, Modal, StatCard } from './ui';
import { SaveStateIndicator } from './ui/SaveStateIndicator';

interface StaffRollCallPanelProps {
  schoolName: string;
  onUnsavedChange?: (hasUnsaved: boolean) => void;
}

type StaffTab = 'daily' | 'directory' | 'summaries' | 'history' | 'audit';
type StaffDraftEntry = { status: string; arrival_time: string; remarks: string };
type StaffRollCallDraftMap = Record<number, StaffDraftEntry>;
const ATTENDANCE_STATUSES = ['Present', 'Absent', 'Late', 'Excused', 'Sick'] as const;

export const StaffRollCallPanel: React.FC<StaffRollCallPanelProps> = ({
  schoolName,
  onUnsavedChange,
}) => {
  const [subTab, setSubTab] = useState<StaffTab>('daily');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  // Daily register state
  const [attDate, setAttDate] = useState<string>(new Date().toISOString().slice(0, 10));
  const [dailyData, setDailyData] = useState<any>(null);
  const [searchQ, setSearchQ] = useState('');
  const [unmarkedOnly, setUnmarkedOnly] = useState(false);
  const [corrSaving, setCorrSaving] = useState(false);
  const [staffSaving, setStaffSaving] = useState(false);

  // Directory & sync state
  const [staffList, setStaffList] = useState<any[]>([]);
  const [dirPage, setDirPage] = useState<number>(1);
  const [dirPagination, setDirPagination] = useState<{ page: number; per_page: number; total: number; pages: number }>({
    page: 1,
    per_page: 10,
    total: 0,
    pages: 1,
  });
  const [syncCandidates, setSyncCandidates] = useState<any[]>([]);
  const [syncSelections, setSyncSelections] = useState<Record<number, { include: boolean; employment_type: string; roll_call_eligible: boolean; staff_category: string }>>({});
  const [staffForm, setStaffForm] = useState({
    id: null as number | null,
    staff_no: '',
    first_name: '',
    last_name: '',
    email: '',
    phone: '',
    staff_category: 'support',
    job_title: '',
    employment_type: 'full_time',
    employment_status: 'active',
    roll_call_eligible: true,
    hire_date: '',
  });

  // Summaries, history, audit
  const [summaryPeriod, setSummaryPeriod] = useState<'daily' | 'weekly' | 'monthly'>('weekly');
  const [summaryData, setSummaryData] = useState<any>(null);
  const [historyRecords, setHistoryRecords] = useState<any[]>([]);
  const [auditLogs, setAuditLogs] = useState<any[]>([]);

  // Correction modal
  const [corrModal, setCorrModal] = useState<{
    open: boolean;
    record: any | null;
    status: string;
    arrival_time: string;
    remarks: string;
    reason: string;
  }>({ open: false, record: null, status: 'Present', arrival_time: '', remarks: '', reason: '' });

  const rollCallSave = useSaveState<StaffRollCallDraftMap>({
    initialValue: {},
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      setError(null);
      setMessage(null);
      const entries: any[] = [];
      for (const row of dailyData?.rows || []) {
        if (row.is_self || row.record) continue; // Only bulk-save newly unmarked non-self rows; existing marks use Correction modal
        const d = submitted[row.staff.id];
        if (d && d.status) {
          entries.push({
            staff_member_id: row.staff.id,
            status: d.status,
            arrival_time: d.arrival_time || undefined,
            remarks: d.remarks || undefined,
          });
        }
      }
      if (entries.length === 0) {
        throw new Error(
          'Select a status for at least one unmarked staff member before saving. Use Correct on already marked staff.'
        );
      }
      const res = await apiFetch('/api/staff-roll-call/daily', {
        method: 'POST',
        body: JSON.stringify({ attendance_date: attDate, entries }),
      });
      setMessage(res.message || 'Daily roll call saved.');
      const refreshedDraft = await loadDaily(attDate, { syncDraft: false });
      return refreshedDraft ?? submitted;
    },
  });

  const draftMarks = rollCallSave.draft;
  const syncRollCallFromServer = rollCallSave.syncFromServer;

  const updateStaffDraft = (staffId: number, patch: Partial<StaffDraftEntry>) => {
    rollCallSave.setDraft((prev) => ({
      ...prev,
      [staffId]: {
        ...(prev[staffId] || { status: '', arrival_time: '', remarks: '' }),
        ...patch,
      },
    }));
  };

  useEffect(() => {
    onUnsavedChange?.(rollCallSave.isDirty || rollCallSave.isSaving);
  }, [onUnsavedChange, rollCallSave.isDirty, rollCallSave.isSaving]);

  useEffect(() => {
    return () => {
      onUnsavedChange?.(false);
    };
  }, [onUnsavedChange]);

  const loadDaily = useCallback(
    async (
      targetDate: string,
      options?: { syncDraft?: boolean }
    ): Promise<StaffRollCallDraftMap | null> => {
      const shouldSyncDraft = options?.syncDraft !== false;
      setLoading(true);
      setError(null);
      try {
        const res = await apiFetch(`/api/staff-roll-call/daily?date=${targetDate}`);
        setDailyData(res);
        const nextDraft: StaffRollCallDraftMap = {};
        for (const row of res.rows || []) {
          nextDraft[row.staff.id] = {
            status: row.record?.status || '',
            arrival_time: row.record?.arrival_time || '',
            remarks: row.record?.remarks || '',
          };
        }
        if (shouldSyncDraft) {
          syncRollCallFromServer(nextDraft, { force: true });
        }
        return nextDraft;
      } catch (err: any) {
        setError(err?.message || 'Failed to load daily staff roll call.');
        return null;
      } finally {
        setLoading(false);
      }
    },
    [syncRollCallFromServer]
  );

  const loadDirectory = useCallback(async (pageNum: number = dirPage) => {
    try {
      const res = await apiFetch(`/api/staff-roll-call/staff?page=${pageNum}&per_page=10`);
      setStaffList(res.staff || []);
      if (res.pagination) {
        setDirPagination(res.pagination);
      }
    } catch (err: any) {
      setError(err?.message || 'Failed to load staff directory.');
    }
  }, [dirPage]);

  const loadSummary = useCallback(async (period: 'daily' | 'weekly' | 'monthly', dateStr: string) => {
    try {
      const res = await apiFetch(`/api/staff-roll-call/summary?period=${period}&date=${dateStr}`);
      setSummaryData(res);
    } catch (err: any) {
      setError(err?.message || 'Failed to load summary.');
    }
  }, []);

  const loadHistoryAndAudit = useCallback(async () => {
    try {
      const [hRes, aRes] = await Promise.all([
        apiFetch('/api/staff-roll-call/history'),
        apiFetch('/api/staff-roll-call/audit'),
      ]);
      setHistoryRecords(hRes.records || []);
      setAuditLogs(aRes.audit_logs || []);
    } catch (err: any) {
      setError(err?.message || 'Failed to load history/audit trail.');
    }
  }, []);

  useEffect(() => {
    loadDaily(attDate);
  }, [attDate, loadDaily]);

  useEffect(() => {
    if (subTab === 'directory') loadDirectory();
    if (subTab === 'summaries') loadSummary(summaryPeriod, attDate);
    if (subTab === 'history' || subTab === 'audit') loadHistoryAndAudit();
  }, [subTab, summaryPeriod, attDate, loadDirectory, loadSummary, loadHistoryAndAudit]);

  const handleChangeAttDate = (nextDate: string) => {
    if (nextDate === attDate) return;
    if (rollCallSave.isDirty || rollCallSave.isSaving) {
      const leave = window.confirm(
        'You have unsaved staff roll call entries. Change date and discard your unsaved changes?'
      );
      if (!leave) return;
      rollCallSave.resetToSaved();
    }
    setAttDate(nextDate);
  };

  const handleSelectSubTab = (nextTab: StaffTab) => {
    if (nextTab === subTab) return;
    if (subTab === 'daily' && (rollCallSave.isDirty || rollCallSave.isSaving)) {
      const leave = window.confirm(
        'You have unsaved staff roll call entries. Switch tab and discard your unsaved changes?'
      );
      if (!leave) return;
      rollCallSave.resetToSaved();
    }
    setSubTab(nextTab);
  };

  const handleSaveDaily = async () => {
    await rollCallSave.save();
  };

  const handleCorrectRecord = async (e: React.FormEvent) => {
    e.preventDefault();
    if (corrSaving || !corrModal.record) return;
    setCorrSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/staff-roll-call/records/${corrModal.record.id}`, {
        method: 'PUT',
        body: JSON.stringify({
          status: corrModal.status,
          arrival_time: corrModal.arrival_time,
          remarks: corrModal.remarks,
          reason: corrModal.reason,
        }),
      });
      setMessage(res.message || 'Attendance corrected and logged.');
      setCorrModal({ open: false, record: null, status: 'Present', arrival_time: '', remarks: '', reason: '' });
      await loadDaily(attDate, { syncDraft: !rollCallSave.isDirty });
    } catch (err: any) {
      setError(err?.message || 'Could not save correction.');
    } finally {
      setCorrSaving(false);
    }
  };

  const handleSaveStaff = async (e: React.FormEvent) => {
    e.preventDefault();
    if (staffSaving) return;
    setStaffSaving(true);
    setError(null);
    setMessage(null);
    try {
      if (staffForm.id) {
        await apiFetch(`/api/staff-roll-call/staff/${staffForm.id}`, {
          method: 'PUT',
          body: JSON.stringify(staffForm),
        });
        setMessage('Staff member updated.');
      } else {
        await apiFetch('/api/staff-roll-call/staff', {
          method: 'POST',
          body: JSON.stringify(staffForm),
        });
        setMessage('Staff member registered.');
      }
      setStaffForm({
        id: null, staff_no: '', first_name: '', last_name: '', email: '', phone: '',
        staff_category: 'support', job_title: '', employment_type: 'full_time',
        employment_status: 'active', roll_call_eligible: true, hire_date: '',
      });
      await Promise.all([loadDirectory(), loadDaily(attDate)]);
    } catch (err: any) {
      setError(err?.message || 'Could not save staff member.');
    } finally {
      setStaffSaving(false);
    }
  };

  const handlePreviewSync = async () => {
    setError(null);
    try {
      const res = await apiFetch('/api/staff-roll-call/staff/sync-existing', { method: 'POST', body: JSON.stringify({}) });
      const cands = res.candidates || [];
      setSyncCandidates(cands);
      const sel: Record<number, any> = {};
      for (const c of cands) {
        sel[c.teacher_id] = {
          include: true,
          employment_type: 'part_time', // Explicit confirmation required; never auto full-time
          roll_call_eligible: false,
          staff_category: c.suggested_category || 'teaching',
        };
      }
      setSyncSelections(sel);
      if (cands.length === 0) setMessage('All active teachers are already linked to the staff directory.');
    } catch (err: any) {
      setError(err?.message || 'Could not scan existing teachers.');
    }
  };

  const handleConfirmSync = async () => {
    const items = syncCandidates
      .filter((c) => syncSelections[c.teacher_id]?.include)
      .map((c) => ({
        teacher_id: c.teacher_id,
        employment_type: syncSelections[c.teacher_id].employment_type,
        roll_call_eligible: syncSelections[c.teacher_id].roll_call_eligible,
        staff_category: syncSelections[c.teacher_id].staff_category,
      }));
    if (items.length === 0) return;
    setError(null);
    try {
      const res = await apiFetch('/api/staff-roll-call/staff/sync-existing', {
        method: 'POST',
        body: JSON.stringify({ confirm: true, items }),
      });
      setMessage(`Linked ${res.created_count} teacher(s) to staff directory.`);
      setSyncCandidates([]);
      await Promise.all([loadDirectory(), loadDaily(attDate)]);
    } catch (err: any) {
      setError(err?.message || 'Could not confirm sync.');
    }
  };

  const handlePrintDaily = () => {
    const win = window.open('', '_blank', 'width=960,height=720');
    if (!win) { window.print(); return; }
    const esc = (v: any) => String(v ?? '').replace(/[<>&"]/g, (ch) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[ch] || ch));
    const rowsHtml = (dailyData?.rows || []).map((r: any) => `
      <tr>
        <td>${esc(r.staff.staff_no)}</td>
        <td>${esc(r.staff.full_name)}</td>
        <td>${esc(r.staff.staff_category)}</td>
        <td>${esc(r.staff.job_title || '—')}</td>
        <td>${esc(r.record?.status || 'Unmarked')}</td>
        <td>${esc(r.record?.arrival_time || '—')}</td>
        <td>${esc(r.record?.remarks || '')}</td>
      </tr>`).join('');
    win.document.write(`<!doctype html><html><head><title>Staff Roll Call — ${esc(attDate)}</title><style>
      body{font-family:Inter,sans-serif;padding:20px;color:#0f172a}
      h1{color:#002583;font-size:18px;margin:0 0 4px}
      table{width:100%;border-collapse:collapse;margin-top:14px;font-size:12px}
      th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}
      th{background:#002583;color:#fff}
    </style></head><body>
      <h1>${esc(schoolName)} — Full-Time Staff Roll Call (${esc(attDate)})</h1>
      <table><thead><tr><th>Staff No</th><th>Name</th><th>Category</th><th>Role</th><th>Status</th><th>Arrival</th><th>Remarks</th></tr></thead><tbody>${rowsHtml}</tbody></table>
    </body></html>`);
    win.document.close();
    win.print();
  };

  const sum = dailyData?.summary || {};
  const filteredRows = (dailyData?.rows || []).filter((r: any) => {
    if (unmarkedOnly && r.record) return false;
    if (!searchQ.trim()) return true;
    const q = searchQ.toLowerCase();
    return (
      r.staff.full_name.toLowerCase().includes(q) ||
      r.staff.staff_no.toLowerCase().includes(q) ||
      r.staff.staff_category.toLowerCase().includes(q)
    );
  });

  const navTabs: Array<{ id: StaffTab; label: string; icon: string }> = [
    { id: 'daily', label: 'Daily Register', icon: 'bi-clipboard2-check-fill' },
    { id: 'directory', label: 'Staff Directory', icon: 'bi-people-fill' },
    { id: 'summaries', label: 'Attendance Summaries', icon: 'bi-bar-chart-fill' },
    { id: 'history', label: 'Attendance History', icon: 'bi-clock-history' },
    { id: 'audit', label: 'Audit Trail', icon: 'bi-shield-check' },
  ];

  return (
    <div style={{ overflowX: 'hidden' }}>
      <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-3">
        <div>
          <h2 className="h4 fw-bold mb-1" style={{ color: '#002583' }}>
            <i className="bi bi-clipboard2-check-fill me-2" />
            Full-Time Staff Roll Call
          </h2>
          <p className="text-muted small mb-0">
            Admin-managed daily attendance register for eligible full-time teachers, librarians, administrative, finance, and support staff.
          </p>
        </div>
        <div className="d-flex gap-2 flex-wrap">
          <a className="btn btn-sm btn-outline-primary" href={`/api/staff-roll-call/reports/daily_register?date=${attDate}&format=csv`} download>
            <i className="bi bi-download me-1" />CSV
          </a>
          <Button size="sm" variant="accent" icon="bi-printer" onClick={handlePrintDaily}>Print Register</Button>
        </div>
      </div>

      {error && <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />}
      {message && <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />}

      <div className="d-flex gap-2 mb-4 pb-1" style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
        {navTabs.map((t) => (
          <button
            key={t.id}
            type="button"
            className={`btn btn-sm flex-shrink-0 ${subTab === t.id ? 'btn-primary' : 'btn-outline-secondary'}`}
            style={{
              minHeight: '40px',
              background: subTab === t.id ? '#002583' : undefined,
              borderColor: subTab === t.id ? '#002583' : undefined,
            }}
            onClick={() => handleSelectSubTab(t.id)}
          >
            <i className={`bi ${t.icon} me-1`} />
            {t.label}
          </button>
        ))}
      </div>

      {subTab === 'daily' && (
        <>
          <div className="row g-2 mb-3">
            <div className="col-6 col-md-2"><StatCard label="Eligible" value={sum.eligible_count ?? 0} icon="bi-people" /></div>
            <div className="col-6 col-md-2"><StatCard label="Present" value={sum.present_count ?? 0} icon="bi-check-circle" /></div>
            <div className="col-6 col-md-2"><StatCard label="Late" value={sum.late_count ?? 0} icon="bi-clock" /></div>
            <div className="col-6 col-md-2"><StatCard label="Absent" value={sum.absent_count ?? 0} icon="bi-x-circle" /></div>
            <div className="col-6 col-md-2"><StatCard label="Excused / Sick" value={(sum.excused_count ?? 0) + (sum.sick_count ?? 0)} icon="bi-bandaid" /></div>
            <div className="col-6 col-md-2"><StatCard label="Unmarked" value={sum.unmarked_count ?? 0} icon="bi-question-circle" /></div>
          </div>

          <Card>
            <div className="d-flex flex-wrap gap-2 align-items-center justify-content-between mb-3">
              <div className="d-flex flex-wrap gap-2 align-items-center">
                <input
                  type="date"
                  className="edu-input"
                  style={{ width: 'auto' }}
                  value={attDate}
                  onChange={(e) => handleChangeAttDate(e.target.value)}
                />
                <input className="edu-input" style={{ maxWidth: '220px' }} placeholder="Search staff..." value={searchQ} onChange={(e) => setSearchQ(e.target.value)} />
                <label className="form-check-label small d-flex align-items-center gap-1">
                  <input type="checkbox" className="form-check-input mt-0" checked={unmarkedOnly} onChange={(e) => setUnmarkedOnly(e.target.checked)} />
                  Unmarked only
                </label>
              </div>
              <div className="d-flex flex-wrap gap-2 align-items-center">
                <SaveStateIndicator
                  status={rollCallSave.status}
                  error={rollCallSave.error}
                  lastSavedAt={rollCallSave.lastSavedAt}
                />
                {rollCallSave.isDirty && (
                  <Button
                    variant="outline"
                    icon="bi-x-circle"
                    disabled={rollCallSave.isSaving}
                    onClick={rollCallSave.resetToSaved}
                  >
                    Cancel
                  </Button>
                )}
                <Button
                  variant="primary"
                  icon="bi-save-fill"
                  disabled={rollCallSave.isSaving || !rollCallSave.isDirty}
                  aria-busy={rollCallSave.isSaving}
                  onClick={handleSaveDaily}
                >
                  {rollCallSave.isSaving ? 'Saving Roll Call...' : 'Save All Unmarked'}
                </Button>
              </div>
            </div>

            {loading ? <LoadingState message="Loading register..." /> : filteredRows.length === 0 ? (
              <p className="text-muted small mb-0">No eligible full-time staff match the current filter. Register or sync full-time staff in the Staff Directory tab.</p>
            ) : (
              <>
                {/* Mobile card view (375px / 390px — zero horizontal scroll) */}
                <div className="d-md-none d-flex flex-column gap-2">
                  {filteredRows.map((row: any) => {
                    const sm = row.staff;
                    const rec = row.record;
                    const draft = draftMarks[sm.id] || { status: '', arrival_time: '', remarks: '' };
                    return (
                      <div key={sm.id} className="border rounded-3 p-3 bg-white">
                        <div className="d-flex justify-content-between align-items-start gap-2 mb-2">
                          <div>
                            <div className="fw-bold">{sm.full_name}</div>
                            <div className="small text-muted">
                              {sm.staff_no} &bull; {sm.staff_category.replace('_', ' ')}
                              {sm.job_title ? ` • ${sm.job_title}` : ''}
                            </div>
                          </div>
                          {row.is_self ? (
                            <Badge variant="mustard">Self-marking blocked</Badge>
                          ) : rec ? (
                            <Badge variant={rec.status === 'Present' ? 'success' : rec.status === 'Absent' ? 'danger' : 'mustard'}>
                              {rec.status}
                            </Badge>
                          ) : (
                            <Badge variant="neutral">Unmarked</Badge>
                          )}
                        </div>
                        {rec ? (
                          <div className="small">
                            <div className="text-muted mb-2">
                              Arrival: <strong>{rec.arrival_time || '—'}</strong> &bull; {rec.remarks || 'No remarks'}
                            </div>
                            {!row.is_self && (
                              <Button
                                size="sm"
                                variant="outline"
                                className="w-100"
                                style={{ minHeight: '40px' }}
                                onClick={() => setCorrModal({
                                  open: true,
                                  record: rec,
                                  status: rec.status,
                                  arrival_time: rec.arrival_time || '',
                                  remarks: rec.remarks || '',
                                  reason: '',
                                })}
                              >
                                Correct Attendance
                              </Button>
                            )}
                          </div>
                        ) : !row.is_self && (
                          <div className="d-flex flex-column gap-2">
                            <select
                              className="form-select"
                              style={{ minHeight: '40px' }}
                              disabled={rollCallSave.isSaving}
                              value={draft.status}
                              onChange={(e) => updateStaffDraft(sm.id, { status: e.target.value })}
                            >
                              <option value="">— Select Status —</option>
                              {ATTENDANCE_STATUSES.map((st) => <option key={st} value={st}>{st}</option>)}
                            </select>
                            <div className="row g-2">
                              <div className="col-5">
                                <input
                                  type="time"
                                  className="form-control"
                                  style={{ minHeight: '40px' }}
                                  disabled={rollCallSave.isSaving}
                                  value={draft.arrival_time}
                                  onChange={(e) => updateStaffDraft(sm.id, { arrival_time: e.target.value })}
                                />
                              </div>
                              <div className="col-7">
                                <input
                                  className="form-control"
                                  style={{ minHeight: '40px' }}
                                  placeholder="Remarks"
                                  disabled={rollCallSave.isSaving}
                                  value={draft.remarks}
                                  onChange={(e) => updateStaffDraft(sm.id, { remarks: e.target.value })}
                                />
                              </div>
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>

                {/* Tablet / Desktop table */}
                <div className="d-none d-md-block table-responsive">
                  <table className="table table-sm align-middle mb-0">
                    <thead>
                      <tr>
                        <th>Staff</th>
                        <th>Category</th>
                        <th>Status</th>
                        <th>Arrival</th>
                        <th>Remarks</th>
                        <th>Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredRows.map((row: any) => {
                        const sm = row.staff;
                        const rec = row.record;
                        const draft = draftMarks[sm.id] || { status: '', arrival_time: '', remarks: '' };
                        return (
                          <tr key={sm.id}>
                            <td>
                              <strong>{sm.full_name}</strong>
                              <div className="small text-muted">{sm.staff_no} {sm.job_title ? `• ${sm.job_title}` : ''}</div>
                            </td>
                            <td className="text-capitalize small">{sm.staff_category.replace('_', ' ')}</td>
                            <td>
                              {row.is_self ? (
                                <Badge variant="mustard">Self-marking blocked</Badge>
                              ) : rec ? (
                                <Badge variant={rec.status === 'Present' ? 'success' : rec.status === 'Absent' ? 'danger' : 'mustard'}>{rec.status}</Badge>
                              ) : (
                                <select
                                  className="form-select form-select-sm"
                                  disabled={rollCallSave.isSaving}
                                  value={draft.status}
                                  onChange={(e) => updateStaffDraft(sm.id, { status: e.target.value })}
                                >
                                  <option value="">— Mark —</option>
                                  {ATTENDANCE_STATUSES.map((st) => <option key={st} value={st}>{st}</option>)}
                                </select>
                              )}
                            </td>
                            <td>
                              {rec ? (rec.arrival_time || '—') : !row.is_self && (
                                <input
                                  type="time"
                                  className="form-control form-control-sm"
                                  disabled={rollCallSave.isSaving}
                                  value={draft.arrival_time}
                                  onChange={(e) => updateStaffDraft(sm.id, { arrival_time: e.target.value })}
                                />
                              )}
                            </td>
                            <td>
                              {rec ? (rec.remarks || '—') : !row.is_self && (
                                <input
                                  className="form-control form-control-sm"
                                  placeholder="Remarks"
                                  disabled={rollCallSave.isSaving}
                                  value={draft.remarks}
                                  onChange={(e) => updateStaffDraft(sm.id, { remarks: e.target.value })}
                                />
                              )}
                            </td>
                            <td>
                              {rec && !row.is_self && (
                                <Button
                                  size="sm"
                                  variant="outline"
                                  onClick={() => setCorrModal({
                                    open: true,
                                    record: rec,
                                    status: rec.status,
                                    arrival_time: rec.arrival_time || '',
                                    remarks: rec.remarks || '',
                                    reason: '',
                                  })}
                                >
                                  Correct
                                </Button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </Card>
        </>
      )}

      {subTab === 'directory' && (
        <div className="row g-3">
          <div className="col-12 col-lg-4">
            <Card title={staffForm.id ? 'Edit Staff Member' : 'Register Staff Member'}>
              <form onSubmit={handleSaveStaff} className="d-flex flex-column gap-2">
                <FormField label="Staff Number"><input className="edu-input" required value={staffForm.staff_no} onChange={(e) => setStaffForm({ ...staffForm, staff_no: e.target.value.toUpperCase() })} placeholder="e.g. EMP-001" /></FormField>
                <div className="row g-2">
                  <div className="col-6"><FormField label="First Name"><input className="edu-input" required value={staffForm.first_name} onChange={(e) => setStaffForm({ ...staffForm, first_name: e.target.value })} /></FormField></div>
                  <div className="col-6"><FormField label="Last Name"><input className="edu-input" required value={staffForm.last_name} onChange={(e) => setStaffForm({ ...staffForm, last_name: e.target.value })} /></FormField></div>
                </div>
                <FormField label="Staff Category">
                  <select className="edu-select" value={staffForm.staff_category} onChange={(e) => setStaffForm({ ...staffForm, staff_category: e.target.value })}>
                    <option value="teaching">Teaching</option>
                    <option value="librarian">Librarian</option>
                    <option value="administration">Administration</option>
                    <option value="accounts_finance">Accounts & Finance</option>
                    <option value="support">Support Staff</option>
                  </select>
                </FormField>
                <FormField label="Job Title"><input className="edu-input" value={staffForm.job_title} onChange={(e) => setStaffForm({ ...staffForm, job_title: e.target.value })} placeholder="e.g. Bursar, Receptionist" /></FormField>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Employment Type">
                      <select className="edu-select" value={staffForm.employment_type} onChange={(e) => setStaffForm({ ...staffForm, employment_type: e.target.value, roll_call_eligible: e.target.value === 'full_time' ? staffForm.roll_call_eligible : false })}>
                        <option value="full_time">Full-Time</option>
                        <option value="part_time">Part-Time</option>
                        <option value="temporary">Temporary</option>
                        <option value="casual">Casual</option>
                      </select>
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Status">
                      <select className="edu-select" value={staffForm.employment_status} onChange={(e) => setStaffForm({ ...staffForm, employment_status: e.target.value })}>
                        <option value="active">Active</option>
                        <option value="on_leave">On Leave</option>
                        <option value="resigned">Resigned</option>
                        <option value="terminated">Terminated</option>
                        <option value="retired">Retired</option>
                      </select>
                    </FormField>
                  </div>
                </div>
                <label className="form-check-label small d-flex align-items-center gap-2">
                  <input
                    type="checkbox"
                    className="form-check-input mt-0"
                    disabled={staffForm.employment_type !== 'full_time' || staffForm.employment_status !== 'active'}
                    checked={staffForm.roll_call_eligible}
                    onChange={(e) => setStaffForm({ ...staffForm, roll_call_eligible: e.target.checked })}
                  />
                  Eligible for Daily Full-Time Roll Call
                </label>
                <div className="d-flex gap-2 mt-1">
                  <Button type="submit" variant="primary" disabled={staffSaving} aria-busy={staffSaving}>
                    {staffSaving ? 'Saving...' : staffForm.id ? 'Update Staff' : 'Register Staff'}
                  </Button>
                  {staffForm.id && <Button type="button" variant="outline" disabled={staffSaving} onClick={() => setStaffForm({ id: null, staff_no: '', first_name: '', last_name: '', email: '', phone: '', staff_category: 'support', job_title: '', employment_type: 'full_time', employment_status: 'active', roll_call_eligible: true, hire_date: '' })}>Cancel</Button>}
                </div>
              </form>
            </Card>
          </div>

          <div className="col-12 col-lg-8">
            <Card title={`Staff Directory (${dirPagination.total || staffList.length})`}>
              <div className="d-flex justify-content-end mb-2">
                <Button size="sm" variant="accent" icon="bi-arrow-repeat" onClick={handlePreviewSync}>
                  Review Unlinked Teachers
                </Button>
              </div>
              {syncCandidates.length > 0 && (
                <div className="border rounded p-2 mb-3 bg-light">
                  <div className="fw-semibold small mb-2">Confirm Employment Type for Unlinked Teachers (never auto-classified as Full-Time)</div>
                  {syncCandidates.map((c) => {
                    const sel = syncSelections[c.teacher_id];
                    return (
                      <div key={c.teacher_id} className="d-flex flex-wrap gap-2 align-items-center justify-content-between border-bottom py-1 small">
                        <div><strong>{c.full_name}</strong> ({c.staff_no}) {c.is_librarian && <Badge variant="blue">Librarian</Badge>}</div>
                        <div className="d-flex gap-2 align-items-center">
                          <select
                            className="form-select form-select-sm"
                            value={sel?.employment_type || 'part_time'}
                            onChange={(e) => setSyncSelections({
                              ...syncSelections,
                              [c.teacher_id]: { ...sel, employment_type: e.target.value, roll_call_eligible: e.target.value === 'full_time' },
                            })}
                          >
                            <option value="full_time">Full-Time</option>
                            <option value="part_time">Part-Time</option>
                            <option value="temporary">Temporary</option>
                            <option value="casual">Casual</option>
                          </select>
                        </div>
                      </div>
                    );
                  })}
                  <div className="d-flex gap-2 mt-2">
                    <Button size="sm" variant="primary" onClick={handleConfirmSync}>Confirm & Link Selected</Button>
                    <Button size="sm" variant="outline" onClick={() => setSyncCandidates([])}>Dismiss</Button>
                  </div>
                </div>
              )}

              <div className="table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr><th>Staff</th><th>Category</th><th>Employment</th><th>Roll Call</th><th>Action</th></tr>
                  </thead>
                  <tbody>
                    {staffList.map((s) => (
                      <tr key={s.id}>
                        <td><strong>{s.full_name}</strong><div className="small text-muted">{s.staff_no} {s.job_title ? `• ${s.job_title}` : ''}</div></td>
                        <td className="text-capitalize small">{s.staff_category.replace('_', ' ')}</td>
                        <td className="small text-capitalize">{s.employment_type.replace('_', '-')} &bull; {s.employment_status.replace('_', ' ')}</td>
                        <td><Badge variant={s.currently_eligible ? 'success' : 'neutral'}>{s.currently_eligible ? 'Eligible' : 'Excluded'}</Badge></td>
                        <td>
                          <Button size="sm" variant="outline" onClick={() => setStaffForm({
                            id: s.id, staff_no: s.staff_no, first_name: s.first_name, last_name: s.last_name,
                            email: s.email || '', phone: s.phone || '', staff_category: s.staff_category,
                            job_title: s.job_title || '', employment_type: s.employment_type,
                            employment_status: s.employment_status, roll_call_eligible: s.roll_call_eligible,
                            hire_date: s.hire_date || '',
                          })}>Edit</Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {dirPagination.pages > 1 && (
                <div className="d-flex justify-content-between align-items-center mt-3 pt-2 border-top small">
                  <span className="text-muted">
                    Page {dirPagination.page} of {dirPagination.pages} ({dirPagination.total} total staff)
                  </span>
                  <div className="d-flex gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={dirPage <= 1}
                      onClick={() => setDirPage((p) => Math.max(1, p - 1))}
                    >
                      Previous
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={dirPage >= dirPagination.pages}
                      onClick={() => setDirPage((p) => Math.min(dirPagination.pages, p + 1))}
                    >
                      Next
                    </Button>
                  </div>
                </div>
              )}
            </Card>
          </div>
        </div>
      )}

      {subTab === 'summaries' && (
        <Card title="Attendance Summaries">
          <div className="d-flex flex-wrap gap-2 align-items-center justify-content-between mb-3">
            <div className="d-flex gap-2">
              {(['daily', 'weekly', 'monthly'] as const).map((p) => (
                <button key={p} type="button" className={`btn btn-sm ${summaryPeriod === p ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setSummaryPeriod(p)}>
                  {p.charAt(0).toUpperCase() + p.slice(1)}
                </button>
              ))}
            </div>
            <a className="btn btn-sm btn-outline-primary" href={`/api/staff-roll-call/reports/${summaryPeriod === 'daily' ? 'daily_register' : `${summaryPeriod}_summary`}?date=${attDate}&format=csv`} download>
              <i className="bi bi-download me-1" />Export CSV
            </a>
          </div>
          {summaryData && (
            <>
              <div className="small text-muted mb-2">Period: {summaryData.start_date} to {summaryData.end_date}</div>
              <div className="table-responsive">
                <table className="table table-sm table-bordered mb-0">
                  <thead>
                    <tr><th>Staff</th><th>Category</th><th>Present</th><th>Late</th><th>Absent</th><th>Excused</th><th>Sick</th><th>Total</th></tr>
                  </thead>
                  <tbody>
                    {(summaryData.staff_breakdown || []).map((b: any) => (
                      <tr key={b.staff_member_id}>
                        <td><strong>{b.staff_name}</strong> ({b.staff_no})</td>
                        <td className="text-capitalize">{b.staff_category.replace('_', ' ')}</td>
                        <td>{b.Present}</td><td>{b.Late}</td><td>{b.Absent}</td><td>{b.Excused}</td><td>{b.Sick}</td><td><strong>{b.total_days}</strong></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </Card>
      )}

      {subTab === 'history' && (
        <Card title={`Staff Attendance History (${historyRecords.length})`}>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead><tr><th>Date</th><th>Staff</th><th>Status</th><th>Arrival</th><th>Remarks</th><th>Marked By</th></tr></thead>
              <tbody>
                {historyRecords.map((r) => (
                  <tr key={r.id}>
                    <td>{r.attendance_date}</td>
                    <td><strong>{r.staff_name}</strong> ({r.staff_no})</td>
                    <td><Badge variant={r.status === 'Present' ? 'success' : r.status === 'Absent' ? 'danger' : 'mustard'}>{r.status}</Badge></td>
                    <td>{r.arrival_time || '—'}</td>
                    <td className="small">{r.remarks || '—'}</td>
                    <td className="small text-muted">{r.marked_by_name}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {subTab === 'audit' && (
        <Card title={`Attendance Correction Audit Trail (${auditLogs.length})`}>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead><tr><th>Date</th><th>Staff</th><th>Change</th><th>Reason</th><th>Changed By</th></tr></thead>
              <tbody>
                {auditLogs.map((lg) => (
                  <tr key={lg.id}>
                    <td>{lg.attendance_date}</td>
                    <td><strong>{lg.staff_name}</strong> ({lg.staff_no})</td>
                    <td>{lg.previous_status} &rarr; <strong>{lg.new_status}</strong></td>
                    <td className="small">{lg.reason}</td>
                    <td className="small text-muted">{lg.changed_by_name}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      <Modal open={corrModal.open} title="Correct Staff Attendance Record" onClose={() => { if (!corrSaving) setCorrModal({ ...corrModal, open: false }); }}>
        <form onSubmit={handleCorrectRecord} className="d-flex flex-column gap-2">
          <FormField label="New Status">
            <select className="edu-select" disabled={corrSaving} value={corrModal.status} onChange={(e) => setCorrModal({ ...corrModal, status: e.target.value })}>
              {ATTENDANCE_STATUSES.map((st) => <option key={st} value={st}>{st}</option>)}
            </select>
          </FormField>
          <FormField label="Arrival Time (HH:MM)">
            <input className="edu-input" type="time" disabled={corrSaving} value={corrModal.arrival_time} onChange={(e) => setCorrModal({ ...corrModal, arrival_time: e.target.value })} />
          </FormField>
          <FormField label="Remarks">
            <input className="edu-input" disabled={corrSaving} value={corrModal.remarks} onChange={(e) => setCorrModal({ ...corrModal, remarks: e.target.value })} />
          </FormField>
          <FormField label="Mandatory Reason for Correction">
            <input className="edu-input" required disabled={corrSaving} value={corrModal.reason} onChange={(e) => setCorrModal({ ...corrModal, reason: e.target.value })} placeholder="Explain why this attendance record is being changed" />
          </FormField>
          <Button type="submit" variant="primary" disabled={corrSaving} aria-busy={corrSaving}>
            {corrSaving ? 'Saving Correction...' : 'Save Audited Correction'}
          </Button>
        </form>
      </Modal>
    </div>
  );
};
