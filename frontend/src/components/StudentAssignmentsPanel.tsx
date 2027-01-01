import React, { useEffect, useMemo, useState } from 'react';
import { apiFetch } from '../services/api';
import { Badge, Button, Card, FormField, Modal } from './ui';
import { getDeadlineStatus } from '../utils/deadlines';
import { formatFileSize, preparePrivateFileUpload } from '../utils/fileUpload';

type CategoryKey = 'all' | 'upcoming' | 'pending' | 'submitted' | 'overdue' | 'graded';

const CATEGORY_TABS: Array<{ key: CategoryKey; label: string; icon: string }> = [
  { key: 'all', label: 'All', icon: 'bi-grid' },
  { key: 'upcoming', label: 'Upcoming', icon: 'bi-calendar-event' },
  { key: 'pending', label: 'Pending', icon: 'bi-hourglass-split' },
  { key: 'submitted', label: 'Submitted', icon: 'bi-check2-circle' },
  { key: 'overdue', label: 'Overdue', icon: 'bi-exclamation-triangle' },
  { key: 'graded', label: 'Graded', icon: 'bi-award' },
];

export const StudentAssignmentsPanel: React.FC<{
  assignments: any[];
  classNameLabel?: string;
  onRefresh: () => void;
  highlightedAssignmentId?: number | null;
}> = ({ assignments, classNameLabel, onRefresh, highlightedAssignmentId = null }) => {
  const [category, setCategory] = useState<CategoryKey>('all');
  const [search, setSearch] = useState('');
  const [submitTarget, setSubmitTarget] = useState<any | null>(null);
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [comment, setComment] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitSuccess, setSubmitSuccess] = useState<string | null>(null);

  const [historyTarget, setHistoryTarget] = useState<any | null>(null);
  const [previewFile, setPreviewFile] = useState<{ url: string; name: string; type: string } | null>(null);

  useEffect(() => {
    if (!highlightedAssignmentId) return;
    setCategory('all');
    setSearch('');
    const el = document.getElementById(`student-assignment-${highlightedAssignmentId}`);
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, [highlightedAssignmentId, assignments.length]);

  const counts = useMemo(() => {
    const map: Record<CategoryKey, number> = {
      all: assignments.length,
      upcoming: 0,
      pending: 0,
      submitted: 0,
      overdue: 0,
      graded: 0,
    };
    assignments.forEach((a) => {
      const cat = (a.category || (a.submitted ? 'submitted' : 'pending')) as CategoryKey;
      if (cat in map) map[cat] += 1;
    });
    return map;
  }, [assignments]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return assignments.filter((a) => {
      const cat = a.category || (a.submitted ? 'submitted' : 'pending');
      if (category !== 'all' && cat !== category) return false;
      if (!q) return true;
      return (
        (a.title || '').toLowerCase().includes(q) ||
        (a.subject_name || '').toLowerCase().includes(q) ||
        (a.teacher_name || '').toLowerCase().includes(q)
      );
    });
  }, [assignments, category, search]);

  const openSubmitModal = (a: any) => {
    setSubmitTarget(a);
    setSelectedFiles([]);
    setComment('');
    setSubmitError(null);
    setUploadPct(null);
  };

  const handleFilePick = (e: React.ChangeEvent<HTMLInputElement>) => {
    setSubmitError(null);
    const picked = Array.from(e.target.files || []);
    e.target.value = '';
    if (!picked.length || !submitTarget) return;

    const maxCount = submitTarget.max_attachments || 5;
    const maxBytes = (submitTarget.max_file_size_mb || 15) * 1024 * 1024;
    const next = [...selectedFiles, ...picked].slice(0, maxCount);

    for (const f of next) {
      if (f.size === 0) {
        setSubmitError(`"${f.name}" is empty.`);
        return;
      }
      if (f.size > maxBytes) {
        setSubmitError(`"${f.name}" exceeds the ${submitTarget.max_file_size_mb || 15} MB limit.`);
        return;
      }
    }
    setSelectedFiles(next);
  };

  const handleSubmitWork = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!submitTarget) return;
    if (!selectedFiles.length) {
      setSubmitError('Please attach at least one completed assignment file.');
      return;
    }

    setSubmitting(true);
    setSubmitError(null);
    setUploadPct(5);

    try {
      const maxBytes = (submitTarget.max_file_size_mb || 15) * 1024 * 1024;
      const fd = new FormData();
      if (comment.trim()) fd.append('comment', comment.trim());

      const clientBlobs: Array<{ url: string; name: string; size: number; content_type: string }> = [];

      for (let i = 0; i < selectedFiles.length; i++) {
        const f = selectedFiles[i];
        const prep = await preparePrivateFileUpload(f, {
          category: 'submissions',
          assignmentId: submitTarget.id,
          maxBytes,
          onProgress: (pct) => {
            const overall = Math.round(((i + pct / 100) / selectedFiles.length) * 90);
            setUploadPct(Math.max(5, Math.min(95, overall)));
          },
        });
        if (prep.mode === 'client' && prep.uploaded_blob_url) {
          clientBlobs.push({
            url: prep.uploaded_blob_url,
            name: prep.uploaded_file_name || f.name,
            size: f.size,
            content_type: f.type || 'application/octet-stream',
          });
        } else {
          fd.append('files', f);
        }
      }

      if (clientBlobs.length > 0) {
        fd.append('uploaded_blobs', JSON.stringify(clientBlobs));
      }

      const res = await apiFetch<{ message: string; submission?: any }>(
        `/api/student/submit/${submitTarget.id}`,
        {
          method: 'POST',
          body: fd,
        }
      );

      setUploadPct(100);
      setSubmitSuccess(
        `${res.message}${res.submission?.receipt_code ? ` Receipt: ${res.submission.receipt_code}` : ''}`
      );
      setSubmitTarget(null);
      setSelectedFiles([]);
      setComment('');
      onRefresh();
    } catch (err: any) {
      setSubmitError(err?.message || 'Unable to submit assignment. Please try again.');
    } finally {
      setSubmitting(false);
    }
  };

  const renderStatusBadge = (a: any) => {
    const st = (a.submission_status || 'not_submitted').toLowerCase();
    if (st === 'graded') return <Badge variant="success">Graded</Badge>;
    if (st === 'returned') return <Badge variant="danger">Returned for Correction</Badge>;
    if (st === 'submitted') return <Badge variant="blue">Submitted</Badge>;
    if (a.category === 'overdue') return <Badge variant="danger">Overdue</Badge>;
    if (a.category === 'pending') return <Badge variant="mustard">Pending</Badge>;
    return <Badge variant="neutral">Upcoming</Badge>;
  };

  const acceptString = submitTarget?.allow_zip
    ? '.pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.jpg,.jpeg,.png,.zip'
    : '.pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.jpg,.jpeg,.png';

  return (
    <div className="d-flex flex-column gap-3">
      {submitSuccess && (
        <div className="alert alert-success d-flex justify-content-between align-items-center py-2 px-3 small mb-0">
          <span>
            <i className="bi bi-check-circle-fill me-2" />
            {submitSuccess}
          </span>
          <button
            type="button"
            className="btn-close btn-sm"
            aria-label="Dismiss"
            onClick={() => setSubmitSuccess(null)}
          />
        </div>
      )}

      <Card
        title="My Assignments"
        subtitle={`Assignments & submissions for ${classNameLabel || 'your class'}`}
        actions={
          <input
            type="search"
            className="edu-input py-1"
            style={{ minWidth: 210 }}
            placeholder="Search title, subject, teacher..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        }
      >
        {/* Category filter pills */}
        <div className="d-flex flex-wrap gap-2 mb-3">
          {CATEGORY_TABS.map((tab) => {
            const active = category === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                onClick={() => setCategory(tab.key)}
                className={`btn btn-sm rounded-pill d-inline-flex align-items-center gap-1.5 px-3 ${
                  active ? 'btn-primary' : 'btn-outline-secondary'
                }`}
                style={
                  active
                    ? { background: 'var(--color-strong-blue)', borderColor: 'var(--color-strong-blue)' }
                    : undefined
                }
              >
                <i className={`bi ${tab.icon}`} />
                <span>{tab.label}</span>
                <span className={`badge rounded-pill ${active ? 'bg-warning text-dark' : 'bg-light text-dark'}`}>
                  {counts[tab.key]}
                </span>
              </button>
            );
          })}
        </div>

        {filtered.length === 0 ? (
          <div className="text-center py-5 text-muted">
            <i className="bi bi-journal-check fs-1 d-block mb-2 opacity-50" />
            <div className="fw-semibold">No Assignments in this Category</div>
            <div className="small">Check another filter tab or search term.</div>
          </div>
        ) : (
          <div className="d-flex flex-column gap-3">
            {filtered.map((a) => {
              const dl = getDeadlineStatus(a.deadline);
              const latest = a.latest_submission;
              const historyCount = Array.isArray(a.submission_history) ? a.submission_history.length : 0;
              const isHighlighted = Boolean(highlightedAssignmentId && Number(a.id) === highlightedAssignmentId);
              return (
                <div
                  key={a.id}
                  id={`student-assignment-${a.id}`}
                  className="p-3 rounded-3 border bg-white shadow-sm"
                  style={
                    isHighlighted
                      ? {
                          borderColor: '#FFB800',
                          boxShadow: '0 0 0 2px rgba(255, 184, 0, 0.35)',
                        }
                      : undefined
                  }
                >
                  <div className="d-flex justify-content-between align-items-start flex-wrap gap-2">
                    <div className="min-w-0">
                      <div className="d-flex align-items-center gap-2 flex-wrap mb-1">
                        <h6 className="fw-bold mb-0 text-dark">{a.title}</h6>
                        <Badge variant="blue">{a.subject_name}</Badge>
                        {renderStatusBadge(a)}
                        {a.is_late && <Badge variant="danger">Late</Badge>}
                      </div>
                      <div className="small text-muted d-flex flex-wrap gap-3">
                        <span>
                          <i className="bi bi-person me-1" />
                          {a.teacher_name || 'School Staff'}
                        </span>
                        {a.assignment_date && (
                          <span>
                            <i className="bi bi-calendar-plus me-1" />
                            Assigned: {a.assignment_date}
                          </span>
                        )}
                        <span>
                          <i className="bi bi-clock me-1" />
                          Due: <Badge variant={dl.variant}>{dl.label}</Badge>
                        </span>
                      </div>
                    </div>

                    <div className="d-flex flex-wrap gap-2">
                      {a.has_attachment && (
                        <a
                          href={`/api/assignments/${a.id}/attachment`}
                          className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                        >
                          <i className="bi bi-paperclip me-1" />
                          Teacher File
                        </a>
                      )}
                      {a.can_submit && (
                        <Button
                          size="sm"
                          variant={a.submitted ? 'outline' : 'accent'}
                          icon={a.submitted ? 'bi-arrow-repeat' : 'bi-cloud-arrow-up-fill'}
                          onClick={() => openSubmitModal(a)}
                        >
                          {a.submission_status === 'returned'
                            ? 'Resubmit Correction'
                            : a.submitted
                            ? 'Resubmit'
                            : 'Submit Work'}
                        </Button>
                      )}
                      {latest && (
                        <>
                          <a
                            href={latest.receipt_url}
                            className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                            title="Download Submission Receipt"
                          >
                            <i className="bi bi-receipt me-1" />
                            Receipt
                          </a>
                          <Button
                            size="sm"
                            variant="outline"
                            icon="bi-clock-history"
                            onClick={() => setHistoryTarget(a)}
                          >
                            History ({historyCount || 1})
                          </Button>
                        </>
                      )}
                    </div>
                  </div>

                  {a.description && (
                    <div className="small text-secondary mt-2" style={{ whiteSpace: 'pre-line' }}>
                      {a.description}
                    </div>
                  )}

                  {latest && (
                    <div
                      className="mt-3 p-2.5 rounded-2 border small"
                      style={{ background: '#F8FAFC' }}
                    >
                      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <strong>Latest Submission (v{latest.version_number})</strong>
                          {latest.submitted_at && (
                            <span className="text-muted ms-2">
                              Submitted {new Date(latest.submitted_at).toLocaleString()}
                            </span>
                          )}
                        </div>
                        {latest.marks !== null && latest.marks !== undefined && (
                          <span className="fw-bold text-success">
                            Score: {latest.marks}/{latest.max_marks || 100}
                            {latest.grade ? ` (${latest.grade})` : ''}
                          </span>
                        )}
                      </div>

                      {latest.feedback && (
                        <div className="mt-1 text-dark">
                          <i className="bi bi-chat-square-text-fill text-primary me-1" />
                          <strong>Teacher Feedback:</strong> {latest.feedback}
                        </div>
                      )}

                      {Array.isArray(latest.attachments) && latest.attachments.length > 0 && (
                        <div className="d-flex flex-wrap gap-2 mt-2">
                          {latest.attachments.map((att: any, idx: number) => (
                            <div
                              key={att.id || idx}
                              className="d-inline-flex align-items-center gap-1 px-2 py-1 rounded bg-white border"
                            >
                              <i className="bi bi-file-earmark-text text-primary" />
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
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {/* Submit / Resubmit Modal */}
      {submitTarget && (
        <Modal
          open={Boolean(submitTarget)}
          title={`${submitTarget.submitted ? 'Resubmit' : 'Submit'} Assignment — ${submitTarget.title}`}
          onClose={() => !submitting && setSubmitTarget(null)}
          size="lg"
        >
          <form onSubmit={handleSubmitWork}>
            {submitError && (
              <div className="alert alert-danger py-2 px-3 small" role="alert">
                <i className="bi bi-exclamation-triangle-fill me-1" />
                {submitError}
              </div>
            )}

            <div className="p-2.5 rounded-2 bg-light border small mb-3">
              <div>
                <strong>Subject:</strong> {submitTarget.subject_name} &bull;{' '}
                <strong>Max Marks:</strong> {submitTarget.max_marks || 100}
              </div>
              <div className="text-muted mt-1">
                Allowed formats: PDF, DOC, DOCX, PPT, PPTX, XLS, XLSX, JPG, PNG
                {submitTarget.allow_zip ? ', ZIP' : ''} &bull; Up to {submitTarget.max_attachments || 5} file(s), max{' '}
                {submitTarget.max_file_size_mb || 15} MB each.
              </div>
            </div>

            <FormField label="Attach Completed Work" required>
              <input
                type="file"
                multiple
                className="edu-input"
                accept={acceptString}
                onChange={handleFilePick}
                disabled={submitting}
              />
              {selectedFiles.length > 0 && (
                <div className="d-flex flex-column gap-1 mt-2">
                  {selectedFiles.map((f, idx) => (
                    <div
                      key={`${f.name}-${idx}`}
                      className="d-flex align-items-center justify-content-between p-2 rounded border bg-light small"
                    >
                      <span className="text-truncate me-2">
                        <i className="bi bi-paperclip me-1" />
                        {f.name} ({formatFileSize(f.size)})
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-link text-danger p-0 text-decoration-none"
                        disabled={submitting}
                        onClick={() => setSelectedFiles((prev) => prev.filter((_, i) => i !== idx))}
                      >
                        Remove
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </FormField>

            <FormField label="Comment for Teacher (Optional)">
              <textarea
                rows={3}
                className="edu-textarea"
                placeholder="Add any notes or questions about your submission..."
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                disabled={submitting}
              />
            </FormField>

            {submitting && uploadPct !== null && (
              <div className="mb-3">
                <div className="d-flex justify-content-between small text-muted mb-1">
                  <span>Uploading to private storage...</span>
                  <span>{uploadPct}%</span>
                </div>
                <div className="progress" style={{ height: 6 }}>
                  <div className="progress-bar bg-primary" style={{ width: `${uploadPct}%` }} />
                </div>
              </div>
            )}

            <div className="d-flex justify-content-end gap-2 mt-3">
              <Button type="button" variant="outline" disabled={submitting} onClick={() => setSubmitTarget(null)}>
                Cancel
              </Button>
              <Button type="submit" variant="accent" icon="bi-send-fill" disabled={submitting}>
                {submitting ? 'Submitting...' : submitTarget.submitted ? 'Confirm Resubmission' : 'Submit Assignment'}
              </Button>
            </div>
          </form>
        </Modal>
      )}

      {/* Submission History Modal */}
      {historyTarget && (
        <Modal
          open={Boolean(historyTarget)}
          title={`Submission History — ${historyTarget.title}`}
          onClose={() => setHistoryTarget(null)}
          size="lg"
        >
          <div className="d-flex flex-column gap-3">
            {(historyTarget.submission_history || []).map((h: any) => (
              <div key={h.id} className="p-3 rounded-3 border bg-light small">
                <div className="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-1">
                  <div className="d-flex align-items-center gap-2">
                    <strong>Version {h.version_number}</strong>
                    {h.is_latest && <Badge variant="blue">Latest</Badge>}
                    {h.is_late && <Badge variant="danger">Late</Badge>}
                    <Badge
                      variant={
                        h.status === 'graded' ? 'success' : h.status === 'returned' ? 'danger' : 'neutral'
                      }
                    >
                      {h.status}
                    </Badge>
                  </div>
                  <a href={h.receipt_url} className="btn btn-sm btn-outline-secondary py-0">
                    <i className="bi bi-receipt me-1" />
                    {h.receipt_code}
                  </a>
                </div>
                <div className="text-muted">
                  Submitted: {h.submitted_at ? new Date(h.submitted_at).toLocaleString() : '—'}
                </div>
                {h.comment && (
                  <div className="mt-1">
                    <strong>Your Comment:</strong> {h.comment}
                  </div>
                )}
                {h.marks !== null && h.marks !== undefined && (
                  <div className="mt-1 fw-semibold text-success">
                    Grade: {h.marks}/{h.max_marks || 100} {h.grade ? `(${h.grade})` : ''}
                  </div>
                )}
                {h.feedback && (
                  <div className="mt-1 text-dark">
                    <strong>Teacher Feedback:</strong> {h.feedback}
                  </div>
                )}
                <div className="d-flex flex-wrap gap-2 mt-2">
                  {(h.attachments || []).map((att: any, idx: number) => (
                    <a
                      key={att.id || idx}
                      href={att.download_url}
                      className="badge bg-white text-primary border text-decoration-none p-2"
                    >
                      <i className="bi bi-download me-1" />
                      {att.file_name}
                    </a>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </Modal>
      )}

      {/* Inline File Preview Modal (PDF / Images) */}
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
    </div>
  );
};
