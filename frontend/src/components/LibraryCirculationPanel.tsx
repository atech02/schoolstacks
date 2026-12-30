import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { AlertBanner, Badge, Button, Card, FormField, LoadingState, Modal } from './ui';

export interface LibraryLoanRecord {
  id: number;
  copy_id: number;
  book_id: number;
  student_id: number;
  accession_number: string;
  barcode: string;
  copy_status: string;
  copy_condition: string;
  shelf_label: string;
  book_title: string;
  book_authors: string;
  student_name: string;
  student_admission_no: string;
  student_class: string;
  issue_date: string | null;
  due_date: string | null;
  return_date: string | null;
  status: string;
  effective_status: string;
  is_overdue: boolean;
  overdue_days: number;
  issue_condition: string;
  return_condition: string;
  issue_remarks: string;
  return_remarks: string;
  issued_by: string;
  returned_by: string;
}

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

function defaultDueIso(): string {
  const d = new Date();
  d.setDate(d.getDate() + 14);
  return d.toISOString().slice(0, 10);
}

function loanBadgeVariant(loan: LibraryLoanRecord): 'success' | 'danger' | 'blue' | 'mustard' | 'neutral' {
  if (loan.is_overdue) return 'danger';
  if (loan.status === 'issued') return 'blue';
  if (loan.status === 'returned') return loan.return_condition === 'damaged' ? 'mustard' : 'success';
  if (loan.status === 'lost') return 'danger';
  return 'neutral';
}

function loanStatusLabel(loan: LibraryLoanRecord): string {
  if (loan.is_overdue) return `Overdue (${loan.overdue_days}d)`;
  if (loan.status === 'issued') return 'Issued';
  if (loan.status === 'returned') return loan.return_condition === 'damaged' ? 'Returned (Damaged)' : 'Returned';
  if (loan.status === 'lost') return 'Lost';
  return loan.status;
}

export const LibraryCirculationPanel: React.FC<{
  mode: 'circulation' | 'overdue';
  onMutated?: () => void;
}> = ({ mode, onMutated }) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  // Loans list / search
  const [loans, setLoans] = useState<LibraryLoanRecord[]>([]);
  const [overdueSummary, setOverdueSummary] = useState<{
    total_overdue: number;
    max_overdue_days: number;
    affected_students: number;
  } | null>(null);
  const [searchQ, setSearchQ] = useState('');
  const [statusFilter, setStatusFilter] = useState<string>(mode === 'overdue' ? 'overdue' : 'all');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');

  // Issue Book workflow
  const [issueModalOpen, setIssueModalOpen] = useState(false);
  const [studentQuery, setStudentQuery] = useState('');
  const [studentResults, setStudentResults] = useState<any[]>([]);
  const [selectedStudent, setSelectedStudent] = useState<any | null>(null);
  const [copyQuery, setCopyQuery] = useState('');
  const [copyResults, setCopyResults] = useState<any[]>([]);
  const [selectedCopy, setSelectedCopy] = useState<any | null>(null);
  const [issueDate, setIssueDate] = useState(todayIso());
  const [dueDate, setDueDate] = useState(defaultDueIso());
  const [issueRemarks, setIssueRemarks] = useState('');
  const [issuing, setIssuing] = useState(false);

  // Return Book workflow
  const [returnTarget, setReturnTarget] = useState<LibraryLoanRecord | null>(null);
  const [returnCondition, setReturnCondition] = useState<'good' | 'damaged' | 'lost'>('good');
  const [returnDate, setReturnDate] = useState(todayIso());
  const [returnRemarks, setReturnRemarks] = useState('');
  const [returning, setReturning] = useState(false);

  const loadLoans = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      if (mode === 'overdue') {
        const res = await apiFetch('/api/library/loans/overdue');
        setOverdueSummary(res.summary || { total_overdue: 0, max_overdue_days: 0, affected_students: 0 });
        setLoans(res.loans || []);
      } else {
        const params = new URLSearchParams();
        if (searchQ.trim()) params.set('q', searchQ.trim());
        if (statusFilter && statusFilter !== 'all') params.set('status', statusFilter);
        if (dateFrom) params.set('date_from', dateFrom);
        if (dateTo) params.set('date_to', dateTo);
        params.set('per_page', '50');
        const res = await apiFetch(`/api/library/loans?${params.toString()}`);
        setLoans(res.loans || []);
      }
    } catch (err: any) {
      setError(err?.message || 'Failed to load library loans.');
    } finally {
      setLoading(false);
    }
  }, [mode, searchQ, statusFilter, dateFrom, dateTo]);

  useEffect(() => {
    if (mode === 'overdue') {
      setStatusFilter('overdue');
    }
    loadLoans();
  }, [mode, loadLoans]);

  const searchStudents = useCallback(async (q: string) => {
    try {
      const res = await apiFetch(`/api/library/students/search?q=${encodeURIComponent(q)}&limit=15`);
      setStudentResults(res.students || []);
    } catch (err: any) {
      setError(err?.message || 'Failed to search students.');
    }
  }, []);

  const searchAvailableCopies = useCallback(async (q: string) => {
    try {
      const params = new URLSearchParams({ status: 'available', per_page: '15' });
      if (q.trim()) params.set('q', q.trim());
      const res = await apiFetch(`/api/library/copies?${params.toString()}`);
      setCopyResults(res.copies || []);
    } catch (err: any) {
      setError(err?.message || 'Failed to search available physical copies.');
    }
  }, []);

  const openIssueModal = () => {
    setError(null);
    setSelectedStudent(null);
    setSelectedCopy(null);
    setStudentQuery('');
    setCopyQuery('');
    setIssueDate(todayIso());
    setDueDate(defaultDueIso());
    setIssueRemarks('');
    setIssueModalOpen(true);
    searchStudents('');
    searchAvailableCopies('');
  };

  const handleConfirmIssue = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedStudent || !selectedCopy) {
      setError('Please select both a student and an available physical copy.');
      return;
    }
    setIssuing(true);
    setError(null);
    try {
      const res = await apiFetch('/api/library/loans', {
        method: 'POST',
        body: JSON.stringify({
          student_id: selectedStudent.id,
          copy_id: selectedCopy.id,
          issue_date: issueDate,
          due_date: dueDate,
          remarks: issueRemarks,
        }),
      });
      setMessage(res.message || 'Book copy issued successfully.');
      setIssueModalOpen(false);
      await loadLoans();
      onMutated?.();
    } catch (err: any) {
      setError(err?.message || 'Could not issue book copy.');
    } finally {
      setIssuing(false);
    }
  };

  const openReturnModal = (loan: LibraryLoanRecord) => {
    setError(null);
    setReturnTarget(loan);
    setReturnCondition('good');
    setReturnDate(todayIso());
    setReturnRemarks('');
  };

  const handleConfirmReturn = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!returnTarget) return;
    setReturning(true);
    setError(null);
    try {
      const res = await apiFetch(`/api/library/loans/${returnTarget.id}/return`, {
        method: 'POST',
        body: JSON.stringify({
          return_condition: returnCondition,
          return_date: returnDate,
          remarks: returnRemarks,
        }),
      });
      setMessage(res.message || 'Return recorded.');
      setReturnTarget(null);
      await loadLoans();
      onMutated?.();
    } catch (err: any) {
      setError(err?.message || 'Could not record book return.');
    } finally {
      setReturning(false);
    }
  };

  return (
    <div className="d-flex flex-column gap-3">
      <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />

      {mode === 'overdue' && overdueSummary && (
        <div className="row g-2 g-md-3">
          {[
            { label: 'Overdue Loans', value: overdueSummary.total_overdue, color: '#DC2626', icon: 'bi-exclamation-octagon-fill' },
            { label: 'Max Overdue Days', value: overdueSummary.max_overdue_days, color: '#D97706', icon: 'bi-clock-history' },
            { label: 'Affected Students', value: overdueSummary.affected_students, color: '#002583', icon: 'bi-people-fill' },
          ].map((item) => (
            <div key={item.label} className="col-12 col-sm-4">
              <div className="bg-white rounded-3 p-3 border shadow-sm h-100">
                <div className="d-flex justify-content-between align-items-center mb-1">
                  <span className="small text-muted fw-semibold">{item.label}</span>
                  <i className={`bi ${item.icon}`} style={{ color: item.color }} />
                </div>
                <div className="h4 fw-bold mb-0" style={{ color: item.color }}>{item.value}</div>
              </div>
            </div>
          ))}
        </div>
      )}

      <Card
        title={mode === 'overdue' ? 'Overdue Physical Book Loans' : 'Book Issuing, Returns & Borrowing History'}
        subtitle={
          mode === 'overdue'
            ? 'Automatically flagged loans past their due date. Process returns or mark damaged/lost copies.'
            : 'Issue available physical copies to students, process returns, and search complete borrowing history.'
        }
        actions={
          <div className="d-flex flex-wrap gap-2">
            <Button size="sm" variant="primary" icon="bi-journal-arrow-up" onClick={openIssueModal}>
              Issue Book
            </Button>
            <Button size="sm" variant="outline" icon="bi-arrow-clockwise" onClick={loadLoans}>
              Refresh
            </Button>
          </div>
        }
      >
        {mode === 'circulation' && (
          <div className="row g-2 mb-3">
            <div className="col-12 col-md-4">
              <input
                className="edu-input"
                placeholder="Search student, admission no, accession no, or title..."
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') loadLoans(); }}
              />
            </div>
            <div className="col-6 col-md-2">
              <select className="edu-select" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
                <option value="all">All Loans</option>
                <option value="outstanding">Outstanding (Issued)</option>
                <option value="overdue">Overdue Only</option>
                <option value="returned">Returned</option>
                <option value="lost">Lost</option>
              </select>
            </div>
            <div className="col-6 col-md-2">
              <input type="date" className="edu-input" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} title="Issue Date From" />
            </div>
            <div className="col-6 col-md-2">
              <input type="date" className="edu-input" value={dateTo} onChange={(e) => setDateTo(e.target.value)} title="Issue Date To" />
            </div>
            <div className="col-6 col-md-2">
              <Button variant="primary" className="w-100" onClick={loadLoans}>Filter</Button>
            </div>
          </div>
        )}

        {loading ? (
          <LoadingState message="Loading physical book loans..." />
        ) : loans.length === 0 ? (
          <div className="text-center py-4 text-muted small">
            {mode === 'overdue'
              ? 'No overdue books at this time.'
              : 'No loan records match the current filter. Click "Issue Book" to lend an available physical copy.'}
          </div>
        ) : (
          <div className="table-responsive">
            <table className="table table-hover align-middle mb-0 small">
              <thead className="table-light">
                <tr>
                  <th>Accession No</th>
                  <th>Book Title</th>
                  <th>Student</th>
                  <th>Issued</th>
                  <th>Due Date</th>
                  <th>Returned</th>
                  <th>Status</th>
                  <th className="text-end">Action</th>
                </tr>
              </thead>
              <tbody>
                {loans.map((ln) => (
                  <tr key={ln.id}>
                    <td>
                      <code className="fw-semibold">{ln.accession_number}</code>
                      <div className="text-muted" style={{ fontSize: '11px' }}>{ln.shelf_label}</div>
                    </td>
                    <td>
                      <div className="fw-semibold">{ln.book_title}</div>
                      <div className="text-muted" style={{ fontSize: '11px' }}>{ln.book_authors || '—'}</div>
                    </td>
                    <td>
                      <div className="fw-semibold">{ln.student_name}</div>
                      <div className="text-muted" style={{ fontSize: '11px' }}>
                        {ln.student_admission_no}{ln.student_class ? ` • ${ln.student_class}` : ''}
                      </div>
                    </td>
                    <td>{ln.issue_date || '—'}</td>
                    <td className={ln.is_overdue ? 'text-danger fw-bold' : ''}>{ln.due_date || '—'}</td>
                    <td>
                      {ln.return_date || '—'}
                      {ln.return_condition ? (
                        <div className="text-muted" style={{ fontSize: '11px' }}>Cond: {ln.return_condition}</div>
                      ) : null}
                    </td>
                    <td>
                      <Badge variant={loanBadgeVariant(ln)}>{loanStatusLabel(ln)}</Badge>
                    </td>
                    <td className="text-end">
                      {ln.status === 'issued' ? (
                        <Button size="sm" variant="accent" icon="bi-journal-arrow-down" onClick={() => openReturnModal(ln)}>
                          Return
                        </Button>
                      ) : (
                        <span className="text-muted" style={{ fontSize: '11px' }}>
                          {ln.returned_by ? `By ${ln.returned_by}` : 'Closed'}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Issue Book Modal */}
      <Modal
        open={issueModalOpen}
        title="Issue Physical Book Copy"
        onClose={() => setIssueModalOpen(false)}
        size="lg"
      >
        <form onSubmit={handleConfirmIssue}>
          <div className="row g-3">
            <div className="col-12 col-md-6">
              <FormField label="1. Search & Select Student">
                <div className="d-flex gap-1 mb-2">
                  <input
                    className="edu-input"
                    placeholder="Name or admission number..."
                    value={studentQuery}
                    onChange={(e) => setStudentQuery(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); searchStudents(studentQuery); } }}
                  />
                  <Button type="button" size="sm" variant="outline" onClick={() => searchStudents(studentQuery)}>
                    Find
                  </Button>
                </div>
                {selectedStudent ? (
                  <div className="p-2 rounded-3 border border-primary bg-primary-subtle d-flex justify-content-between align-items-center">
                    <div className="small">
                      <div className="fw-bold">{selectedStudent.full_name}</div>
                      <div className="text-muted">{selectedStudent.admission_no} {selectedStudent.class_name ? `• ${selectedStudent.class_name}` : ''}</div>
                    </div>
                    <Button type="button" size="sm" variant="outline" onClick={() => setSelectedStudent(null)}>Change</Button>
                  </div>
                ) : (
                  <div className="border rounded-3 p-1" style={{ maxHeight: '165px', overflowY: 'auto' }}>
                    {studentResults.length === 0 ? (
                      <div className="text-muted small p-2">No active students found.</div>
                    ) : (
                      studentResults.map((s) => (
                        <button
                          key={s.id}
                          type="button"
                          className="btn btn-sm btn-light w-100 text-start mb-1 d-flex justify-content-between align-items-center"
                          onClick={() => setSelectedStudent(s)}
                        >
                          <span>
                            <strong>{s.full_name}</strong> <span className="text-muted">({s.admission_no})</span>
                          </span>
                          <span className="badge bg-secondary-subtle text-dark">{s.active_loans_count} active</span>
                        </button>
                      ))
                    )}
                  </div>
                )}
              </FormField>
            </div>

            <div className="col-12 col-md-6">
              <FormField label="2. Search & Select Available Physical Copy">
                <div className="d-flex gap-1 mb-2">
                  <input
                    className="edu-input"
                    placeholder="Accession no, barcode, or title..."
                    value={copyQuery}
                    onChange={(e) => setCopyQuery(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); searchAvailableCopies(copyQuery); } }}
                  />
                  <Button type="button" size="sm" variant="outline" onClick={() => searchAvailableCopies(copyQuery)}>
                    Find
                  </Button>
                </div>
                {selectedCopy ? (
                  <div className="p-2 rounded-3 border border-success bg-success-subtle d-flex justify-content-between align-items-center">
                    <div className="small">
                      <div className="fw-bold">{selectedCopy.book?.title}</div>
                      <div className="text-muted"><code>{selectedCopy.accession_number}</code> • {selectedCopy.condition}</div>
                    </div>
                    <Button type="button" size="sm" variant="outline" onClick={() => setSelectedCopy(null)}>Change</Button>
                  </div>
                ) : (
                  <div className="border rounded-3 p-1" style={{ maxHeight: '165px', overflowY: 'auto' }}>
                    {copyResults.length === 0 ? (
                      <div className="text-muted small p-2">No available copies found.</div>
                    ) : (
                      copyResults.map((c) => (
                        <button
                          key={c.id}
                          type="button"
                          className="btn btn-sm btn-light w-100 text-start mb-1 d-flex justify-content-between align-items-center"
                          onClick={() => setSelectedCopy(c)}
                        >
                          <span className="text-truncate me-2">
                            <code>{c.accession_number}</code> — {c.book?.title}
                          </span>
                          <span className="badge bg-success-subtle text-success">{c.condition}</span>
                        </button>
                      ))
                    )}
                  </div>
                )}
              </FormField>
            </div>

            <div className="col-6">
              <FormField label="Issue Date">
                <input type="date" className="edu-input" value={issueDate} onChange={(e) => setIssueDate(e.target.value)} required />
              </FormField>
            </div>
            <div className="col-6">
              <FormField label="Due Date">
                <input type="date" className="edu-input" value={dueDate} onChange={(e) => setDueDate(e.target.value)} required />
              </FormField>
            </div>
            <div className="col-12">
              <FormField label="Remarks (Optional)">
                <input
                  className="edu-input"
                  placeholder="Optional note on copy condition or lending terms..."
                  value={issueRemarks}
                  onChange={(e) => setIssueRemarks(e.target.value)}
                />
              </FormField>
            </div>
          </div>

          <div className="d-flex justify-content-end gap-2 mt-3">
            <Button type="button" variant="outline" onClick={() => setIssueModalOpen(false)}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={issuing || !selectedStudent || !selectedCopy}>
              {issuing ? 'Issuing...' : 'Confirm Book Issue'}
            </Button>
          </div>
        </form>
      </Modal>

      {/* Return Book Modal */}
      <Modal
        open={Boolean(returnTarget)}
        title={`Return Physical Book — ${returnTarget?.accession_number || ''}`}
        onClose={() => setReturnTarget(null)}
        size="md"
      >
        {returnTarget && (
          <form onSubmit={handleConfirmReturn}>
            <div className="p-3 rounded-3 bg-light border mb-3 small">
              <div className="fw-bold">{returnTarget.book_title}</div>
              <div className="text-muted">
                Accession: <code>{returnTarget.accession_number}</code> &bull; Borrower: <strong>{returnTarget.student_name}</strong> ({returnTarget.student_admission_no})
              </div>
              <div className="text-muted mt-1">
                Issued: {returnTarget.issue_date} &bull; Due: <strong>{returnTarget.due_date}</strong>
                {returnTarget.is_overdue && (
                  <span className="text-danger fw-bold ms-2">({returnTarget.overdue_days} day(s) overdue)</span>
                )}
              </div>
            </div>

            <FormField label="Return Condition">
              <select
                className="edu-select"
                value={returnCondition}
                onChange={(e) => setReturnCondition(e.target.value as 'good' | 'damaged' | 'lost')}
              >
                <option value="good">Good — Return copy to Available inventory</option>
                <option value="damaged">Damaged — Mark copy Damaged (not available)</option>
                <option value="lost">Lost — Mark copy Lost (not available)</option>
              </select>
            </FormField>

            <FormField label="Return Date">
              <input type="date" className="edu-input" value={returnDate} onChange={(e) => setReturnDate(e.target.value)} required />
            </FormField>

            <FormField label="Return Remarks (Optional)">
              <textarea
                className="edu-input"
                rows={2}
                placeholder="Describe any damage, missing pages, or lost-book details..."
                value={returnRemarks}
                onChange={(e) => setReturnRemarks(e.target.value)}
              />
            </FormField>

            <div className="d-flex justify-content-end gap-2 mt-3">
              <Button type="button" variant="outline" onClick={() => setReturnTarget(null)}>Cancel</Button>
              <Button type="submit" variant="accent" disabled={returning}>
                {returning ? 'Recording Return...' : 'Confirm Return'}
              </Button>
            </div>
          </form>
        )}
      </Modal>
    </div>
  );
};
