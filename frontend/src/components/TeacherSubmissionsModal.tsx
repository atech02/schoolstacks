import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { apiFetch } from '../services/api';
import { stableSerialize } from '../hooks/useSaveState';
import { Badge, Button, Modal } from './ui';
import { SaveStateIndicator } from './ui/SaveStateIndicator';
import { UserAvatar } from './ProfileAvatar';

export interface SubmissionGradeDraft {
  marks: string;
  feedback: string;
  allow_resubmit: boolean;
}

export function getSubmissionBaseline(sub: any): SubmissionGradeDraft {
  return {
    marks: sub?.marks !== null && sub?.marks !== undefined ? String(sub.marks) : '',
    feedback: sub?.feedback || '',
    allow_resubmit: Boolean(sub?.allow_resubmit),
  };
}

export function isSubmissionDraftDirty(
  sub: any,
  draft: SubmissionGradeDraft | undefined
): boolean {
  if (!sub || !draft) return false;
  return stableSerialize(draft) !== stableSerialize(getSubmissionBaseline(sub));
}

export function clearSavedSubmissionDraft(
  prev: Record<number, SubmissionGradeDraft>,
  savedSubId: number
): Record<number, SubmissionGradeDraft> {
  if (!(savedSubId in prev)) return prev;
  const next = { ...prev };
  delete next[savedSubId];
  return next;
}

export function countDirtySubmissionDrafts(
  roster: any[],
  gradeInputs: Record<number, SubmissionGradeDraft>
): number {
  let count = 0;
  for (const row of roster || []) {
    const sub = row?.latest_submission;
    if (sub && isSubmissionDraftDirty(sub, gradeInputs[sub.id])) {
      count += 1;
    }
  }
  return count;
}

export const TeacherSubmissionsModal: React.FC<{
  subsModal: any;
  onClose: () => void;
  onUpdated: (updatedModal: any) => void;
  onRefreshOverview: () => void;
}> = ({ subsModal, onClose, onUpdated, onRefreshOverview }) => {
  const [filter, setFilter] = useState<'all' | 'submitted' | 'pending' | 'graded' | 'returned' | 'late'>('all');
  const [gradeInputs, setGradeInputs] = useState<Record<number, SubmissionGradeDraft>>({});
  const [savingId, setSavingId] = useState<number | null>(null);
  const [togglingSetting, setTogglingSetting] = useState(false);
  const [feedbackMsg, setFeedbackMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [expandedHistory, setExpandedHistory] = useState<Record<number, boolean>>({});
  const [previewFile, setPreviewFile] = useState<{ url: string; name: string; type: string } | null>(null);

  const assignment = subsModal?.assignment;
  const roster: any[] = useMemo(() => subsModal?.student_roster || [], [subsModal]);

  const dirtyCount = useMemo(
    () => countDirtySubmissionDrafts(roster, gradeInputs),
    [roster, gradeInputs]
  );

  const hasInFlight = savingId !== null || togglingSetting;

  const handleRequestClose = useCallback(() => {
    if (hasInFlight) return;
    if (dirtyCount > 0) {
      const leave = window.confirm(
        `You have unsaved grading drafts for ${dirtyCount} student${dirtyCount === 1 ? '' : 's'}. Close and discard your unsaved changes?`
      );
      if (!leave) return;
    }
    setGradeInputs({});
    onClose();
  }, [hasInFlight, dirtyCount, onClose]);

  useEffect(() => {
    if (!subsModal || previewFile) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        handleRequestClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [subsModal, previewFile, handleRequestClose]);

  useEffect(() => {
    if (!subsModal || (!hasInFlight && dirtyCount === 0)) return;
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [subsModal, hasInFlight, dirtyCount]);

  const filteredRoster = useMemo(() => {
    return roster.filter((row) => {
      if (filter === 'all') return true;
      if (filter === 'pending') return row.status === 'not_submitted';
      if (filter === 'submitted') return row.status !== 'not_submitted';
      if (filter === 'graded') return row.status === 'graded';
      if (filter === 'returned') return row.status === 'returned';
      if (filter === 'late') return Boolean(row.is_late);
      return true;
    });
  }, [roster, filter]);

  const reloadModal = async () => {
    if (!assignment?.id) return;
    const fresh = await apiFetch(`/api/teacher/submissions/${assignment.id}`);
    onUpdated(fresh);
    onRefreshOverview();
  };

  const getInputForSub = (sub: any): SubmissionGradeDraft => {
    if (gradeInputs[sub.id]) return gradeInputs[sub.id];
    return getSubmissionBaseline(sub);
  };

  const setInputForSub = (
    sub: any,
    patch: Partial<SubmissionGradeDraft>
  ) => {
    const cur = getInputForSub(sub);
    const nextVal: SubmissionGradeDraft = { ...cur, ...patch };
    setGradeInputs((prev) => {
      if (!isSubmissionDraftDirty(sub, nextVal)) {
        return clearSavedSubmissionDraft(prev, sub.id);
      }
      return { ...prev, [sub.id]: nextVal };
    });
  };

  const handleGradeAction = async (sub: any, action: 'grade' | 'return') => {
    if (savingId !== null) return;
    setErrorMsg(null);
    setFeedbackMsg(null);
    const vals = getInputForSub(sub);
    if (action === 'grade' && (vals.marks === '' || Number.isNaN(Number(vals.marks)))) {
      setErrorMsg('Please enter valid numeric marks before saving a grade.');
      return;
    }

    setSavingId(sub.id);
    try {
      const res = await apiFetch<{ message: string }>(`/api/teacher/grade/${sub.id}`, {
        method: 'POST',
        body: JSON.stringify({
          action,
          marks: vals.marks !== '' ? Number(vals.marks) : undefined,
          feedback: vals.feedback,
          allow_resubmit: vals.allow_resubmit,
        }),
      });
      setFeedbackMsg(res.message);
      setGradeInputs((prev) => clearSavedSubmissionDraft(prev, sub.id));
      await reloadModal();
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to save grading action.');
    } finally {
      setSavingId(null);
    }
  };

  const handleToggleSetting = async (field: 'allow_resubmission' | 'allow_late_submission' | 'allow_zip', nextVal: boolean) => {
    if (!assignment?.id || togglingSetting) return;
    setTogglingSetting(true);
    setErrorMsg(null);
    try {
      await apiFetch(`/api/teacher/assignments/${assignment.id}/settings`, {
        method: 'PATCH',
        body: JSON.stringify({ [field]: nextVal }),
      });
      await reloadModal();
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to update assignment setting.');
    } finally {
      setTogglingSetting(false);
    }
  };

  if (!subsModal) return null;

  return (
    <>
      <Modal
        open={Boolean(subsModal)}
        title={`Submissions & Grading — ${assignment?.title || ''}`}
        onClose={handleRequestClose}
        size="lg"
      >
        <div className="d-flex flex-column gap-3">
          {/* Summary KPI Strip */}
          <div className="row g-2 text-center">
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-dark">{assignment?.total_students ?? roster.length}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Class Size</div>
              </div>
            </div>
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-primary">{assignment?.submissions_count ?? 0}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Submitted</div>
              </div>
            </div>
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-warning">{assignment?.pending_count ?? 0}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Pending</div>
              </div>
            </div>
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-success">{assignment?.graded_count ?? 0}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Graded</div>
              </div>
            </div>
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-danger">{assignment?.late_count ?? 0}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Late</div>
              </div>
            </div>
            <div className="col-4 col-sm-2">
              <div className="p-2 rounded border bg-light">
                <div className="fw-bold fs-6 text-secondary">{assignment?.returned_count ?? 0}</div>
                <div className="text-muted" style={{ fontSize: '0.72rem' }}>Returned</div>
              </div>
            </div>
          </div>

          {/* Live Resubmission & Policy Controls */}
          <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 p-2.5 rounded-3 bg-light border small">
            <div className="d-flex flex-wrap gap-3">
              <label className="d-inline-flex align-items-center gap-1.5 mb-0" style={{ cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={Boolean(assignment?.allow_resubmission)}
                  disabled={togglingSetting}
                  onChange={(e) => handleToggleSetting('allow_resubmission', e.target.checked)}
                />
                <span>Allow Resubmission</span>
              </label>
              <label className="d-inline-flex align-items-center gap-1.5 mb-0" style={{ cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={Boolean(assignment?.allow_late_submission)}
                  disabled={togglingSetting}
                  onChange={(e) => handleToggleSetting('allow_late_submission', e.target.checked)}
                />
                <span>Allow Late</span>
              </label>
              <label className="d-inline-flex align-items-center gap-1.5 mb-0" style={{ cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={Boolean(assignment?.allow_zip)}
                  disabled={togglingSetting}
                  onChange={(e) => handleToggleSetting('allow_zip', e.target.checked)}
                />
                <span>Allow ZIP</span>
              </label>
            </div>
            <span className="text-muted">Max Marks: <strong>{assignment?.max_marks || 100}</strong></span>
          </div>

          {errorMsg && (
            <div className="alert alert-danger py-2 px-3 small mb-0">{errorMsg}</div>
          )}
          {feedbackMsg && (
            <div className="alert alert-success py-2 px-3 small mb-0">{feedbackMsg}</div>
          )}

          {/* Filter pills */}
          <div className="d-flex flex-wrap gap-1.5">
            {(['all', 'submitted', 'pending', 'graded', 'returned', 'late'] as const).map((key) => (
              <button
                key={key}
                type="button"
                className={`btn btn-sm rounded-pill text-capitalize ${
                  filter === key ? 'btn-primary' : 'btn-outline-secondary'
                }`}
                onClick={() => setFilter(key)}
              >
                {key}
              </button>
            ))}
          </div>

          {/* Student-by-student Roster */}
          {filteredRoster.length === 0 ? (
            <div className="text-center py-4 text-muted small">
              No students match this filter.
            </div>
          ) : (
            <div className="d-flex flex-column gap-3" style={{ maxHeight: '55vh', overflowY: 'auto' }}>
              {filteredRoster.map((row) => {
                const sub = row.latest_submission;
                const hist: any[] = row.history || [];
                const vals = sub ? getInputForSub(sub) : null;
                return (
                  <div key={row.student_id} className="p-3 rounded-3 border bg-white">
                    <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
                      <div className="d-flex align-items-center gap-2">
                        <UserAvatar src={row.avatar_url} name={row.student_name} size={34} />
                        <div>
                          <div className="fw-bold small text-dark">{row.student_name}</div>
                          <div className="text-muted" style={{ fontSize: '0.75rem' }}>
                            {row.admission_no}
                            {sub?.submitted_at && ` • Submitted ${new Date(sub.submitted_at).toLocaleString()}`}
                          </div>
                        </div>
                      </div>
                      <div className="d-flex align-items-center gap-1.5 flex-wrap">
                        {sub && isSubmissionDraftDirty(sub, gradeInputs[sub.id]) && (
                          <SaveStateIndicator
                            status={savingId === sub.id ? 'saving' : 'unsaved'}
                          />
                        )}
                        {sub && <Badge variant="neutral">v{sub.version_number}</Badge>}
                        {row.is_late && <Badge variant="danger">Late</Badge>}
                        <Badge
                          variant={
                            row.status === 'graded'
                              ? 'success'
                              : row.status === 'returned'
                              ? 'danger'
                              : row.status === 'submitted'
                              ? 'blue'
                              : 'mustard'
                          }
                        >
                          {row.status === 'not_submitted' ? 'Pending' : row.status}
                        </Badge>
                      </div>
                    </div>

                    {sub && (
                      <div className="mt-2 pt-2 border-top small">
                        {sub.comment && (
                          <div className="mb-2 text-secondary">
                            <i className="bi bi-chat-left-quote me-1" />
                            <strong>Student Note:</strong> {sub.comment}
                          </div>
                        )}

                        {/* Attachments */}
                        <div className="d-flex flex-wrap gap-2 mb-2">
                          {(sub.attachments || []).map((att: any, idx: number) => (
                            <div
                              key={att.id || idx}
                              className="d-inline-flex align-items-center gap-1 px-2 py-1 rounded bg-light border"
                            >
                              <i className="bi bi-paperclip text-primary" />
                              <span className="text-truncate" style={{ maxWidth: 160 }}>
                                {att.file_name}
                              </span>
                              {att.previewable && att.preview_url && (
                                <button
                                  type="button"
                                  className="btn btn-link btn-sm p-0 ms-1 text-decoration-none"
                                  onClick={() =>
                                    setPreviewFile({
                                      url: att.preview_url,
                                      name: att.file_name,
                                      type: att.file_type,
                                    })
                                  }
                                >
                                  Preview
                                </button>
                              )}
                              <a
                                href={att.download_url}
                                className="btn btn-link btn-sm p-0 ms-1 text-decoration-none"
                              >
                                Download
                              </a>
                            </div>
                          ))}
                        </div>

                        {/* Grading & Return Controls */}
                        {vals && (
                          <div className="p-2.5 rounded-2 bg-light border mt-2">
                            <div className="row g-2 align-items-end">
                              <div className="col-sm-3">
                                <label className="form-label mb-1 fw-semibold" style={{ fontSize: '0.76rem' }}>
                                  Marks (/{assignment?.max_marks || 100})
                                </label>
                                <input
                                  type="number"
                                  step="0.5"
                                  min="0"
                                  max={assignment?.max_marks || 100}
                                  className="form-control form-control-sm"
                                  value={vals.marks}
                                  onChange={(e) => setInputForSub(sub, { marks: e.target.value })}
                                />
                              </div>
                              <div className="col-sm-9">
                                <label className="form-label mb-1 fw-semibold" style={{ fontSize: '0.76rem' }}>
                                  Written Feedback
                                </label>
                                <input
                                  type="text"
                                  className="form-control form-control-sm"
                                  placeholder="Enter constructive feedback for student & parent..."
                                  value={vals.feedback}
                                  onChange={(e) => setInputForSub(sub, { feedback: e.target.value })}
                                />
                              </div>
                            </div>
                            <div className="d-flex justify-content-between align-items-center flex-wrap gap-2 mt-2">
                              <label className="d-inline-flex align-items-center gap-1.5 mb-0" style={{ cursor: 'pointer', fontSize: '0.78rem' }}>
                                <input
                                  type="checkbox"
                                  checked={vals.allow_resubmit}
                                  onChange={(e) => setInputForSub(sub, { allow_resubmit: e.target.checked })}
                                />
                                <span>Allow student to resubmit after grading</span>
                              </label>
                              <div className="d-flex gap-2">
                                  <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  icon="bi-arrow-return-left"
                                  disabled={savingId !== null}
                                  aria-busy={savingId === sub.id}
                                  onClick={() => handleGradeAction(sub, 'return')}
                                >
                                  Return for Correction
                                </Button>
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="primary"
                                  icon="bi-check-lg"
                                  disabled={savingId !== null}
                                  aria-busy={savingId === sub.id}
                                  onClick={() => handleGradeAction(sub, 'grade')}
                                >
                                  {savingId === sub.id ? 'Saving...' : 'Save Grade'}
                                </Button>
                              </div>
                            </div>
                          </div>
                        )}

                        {/* Submission History */}
                        {hist.length > 1 && (
                          <div className="mt-2">
                            <button
                              type="button"
                              className="btn btn-link btn-sm p-0 text-decoration-none"
                              onClick={() =>
                                setExpandedHistory((prev) => ({
                                  ...prev,
                                  [row.student_id]: !prev[row.student_id],
                                }))
                              }
                            >
                              <i className="bi bi-clock-history me-1" />
                              {expandedHistory[row.student_id] ? 'Hide' : 'Show'} Submission History ({hist.length} versions)
                            </button>
                            {expandedHistory[row.student_id] && (
                              <div className="d-flex flex-column gap-1.5 mt-2 ps-2 border-start">
                                {hist.map((h) => (
                                  <div key={h.id} className="text-muted" style={{ fontSize: '0.76rem' }}>
                                    <strong>v{h.version_number}</strong> &bull;{' '}
                                    {h.submitted_at ? new Date(h.submitted_at).toLocaleString() : '—'} &bull;{' '}
                                    {h.status}
                                    {h.marks !== null && h.marks !== undefined ? ` • ${h.marks}/${h.max_marks}` : ''}
                                  </div>
                                ))}
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </Modal>

      {previewFile && (
        <Modal
          open={Boolean(previewFile)}
          title={`Preview — ${previewFile.name}`}
          onClose={() => setPreviewFile(null)}
          size="lg"
        >
          {previewFile.type === 'pdf' ? (
            <iframe
              src={previewFile.url}
              title={previewFile.name}
              style={{ width: '100%', height: '65vh', border: '1px solid var(--color-border)', borderRadius: 8 }}
            />
          ) : (
            <div className="text-center">
              <img
                src={previewFile.url}
                alt={previewFile.name}
                style={{ maxWidth: '100%', maxHeight: '65vh', borderRadius: 8 }}
              />
            </div>
          )}
        </Modal>
      )}
    </>
  );
};
