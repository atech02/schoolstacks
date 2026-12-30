import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { AlertBanner, Badge, Button, Card, LoadingState } from './ui';
import type { LibraryLoanRecord } from './LibraryCirculationPanel';

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' });
}

function statusPill(ln: LibraryLoanRecord): { label: string; variant: 'success' | 'danger' | 'blue' | 'mustard' | 'neutral' } {
  if (ln.is_overdue) return { label: `Overdue (${ln.overdue_days}d)`, variant: 'danger' };
  if (ln.status === 'issued') return { label: 'Borrowed', variant: 'blue' };
  if (ln.status === 'returned') {
    return ln.return_condition === 'damaged'
      ? { label: 'Returned (Damaged)', variant: 'mustard' }
      : { label: 'Returned', variant: 'success' };
  }
  if (ln.status === 'lost') return { label: 'Lost', variant: 'danger' };
  return { label: ln.status, variant: 'neutral' };
}

const LoanTable: React.FC<{ loans: LibraryLoanRecord[]; emptyMessage: string }> = ({ loans, emptyMessage }) => {
  if (loans.length === 0) {
    return <p className="text-muted small mb-0">{emptyMessage}</p>;
  }
  return (
    <div className="table-responsive">
      <table className="table table-hover align-middle mb-0 small">
        <thead className="table-light">
          <tr>
            <th>Book Title</th>
            <th>Accession No</th>
            <th>Issue Date</th>
            <th>Due Date</th>
            <th>Return Date</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {loans.map((ln) => {
            const st = statusPill(ln);
            return (
              <tr key={ln.id}>
                <td>
                  <div className="fw-semibold">{ln.book_title}</div>
                  <div className="text-muted" style={{ fontSize: '11px' }}>{ln.book_authors || '—'}</div>
                </td>
                <td><code>{ln.accession_number}</code></td>
                <td>{formatDate(ln.issue_date)}</td>
                <td className={ln.is_overdue ? 'text-danger fw-bold' : ''}>{formatDate(ln.due_date)}</td>
                <td>{formatDate(ln.return_date)}</td>
                <td><Badge variant={st.variant}>{st.label}</Badge></td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
};

export const StudentLibraryPanel: React.FC = () => {
  const [data, setData] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch('/api/library/my-loans');
      setData(res);
    } catch (err: any) {
      setError(err?.message || 'Unable to load your library borrowing history.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  if (loading) return <LoadingState message="Loading your library books..." />;

  const currentLoans: LibraryLoanRecord[] = data?.current_loans || [];
  const historyLoans: LibraryLoanRecord[] = data?.history || [];
  const summary = data?.summary || { active_loans: 0, overdue_loans: 0, total_history: 0 };

  return (
    <div className="d-flex flex-column gap-3">
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />
      <div className="row g-2 g-md-3">
        {[
          { label: 'Currently Borrowed', value: summary.active_loans, color: '#002583', icon: 'bi-book-half' },
          { label: 'Overdue Books', value: summary.overdue_loans, color: '#DC2626', icon: 'bi-exclamation-triangle-fill' },
          { label: 'Total Books Borrowed', value: summary.total_history, color: '#059669', icon: 'bi-journal-check' },
        ].map((kpi) => (
          <div key={kpi.label} className="col-12 col-sm-4">
            <div className="bg-white rounded-3 p-3 border shadow-sm h-100">
              <div className="d-flex justify-content-between align-items-center mb-1">
                <span className="small text-muted fw-semibold">{kpi.label}</span>
                <i className={`bi ${kpi.icon}`} style={{ color: kpi.color }} />
              </div>
              <div className="h4 fw-bold mb-0" style={{ color: kpi.color }}>{kpi.value}</div>
            </div>
          </div>
        ))}
      </div>

      <Card
        title="Currently Borrowed Physical Books"
        subtitle="Check your due dates and return books to the school library on time."
        actions={<Button size="sm" variant="outline" icon="bi-arrow-clockwise" onClick={load}>Refresh</Button>}
      >
        <LoanTable loans={currentLoans} emptyMessage="You do not have any library books checked out right now." />
      </Card>

      <Card title="Past Borrowing History" subtitle="Complete record of your returned and closed school library loans.">
        <LoanTable loans={historyLoans} emptyMessage="No previous borrowing history recorded yet." />
      </Card>
    </div>
  );
};

export const ParentLibraryPanel: React.FC = () => {
  const [data, setData] = useState<{ children: any[] } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch('/api/library/parent/loans');
      setData(res);
    } catch (err: any) {
      setError(err?.message || 'Unable to load library borrowing records.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  if (loading) return <LoadingState message="Loading linked children's library books..." />;

  const children = data?.children || [];

  return (
    <div className="d-flex flex-column gap-3">
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />
      {children.length === 0 ? (
        <Card title="School Library Books" subtitle="Borrowing records for your linked children">
          <p className="text-muted small mb-0">No linked students found for your parent account.</p>
        </Card>
      ) : (
        children.map((child) => (
          <Card
            key={child.student_id}
            title={`${child.student_name} (${child.admission_no})`}
            subtitle={`${child.class_name || 'Student'} • ${child.summary?.active_loans || 0} currently borrowed, ${child.summary?.overdue_loans || 0} overdue`}
            actions={<Button size="sm" variant="outline" icon="bi-arrow-clockwise" onClick={load}>Refresh</Button>}
          >
            <div className="mb-3">
              <div className="fw-semibold small text-uppercase text-muted mb-2">Currently Borrowed</div>
              <LoanTable
                loans={child.current_loans || []}
                emptyMessage="No physical library books currently borrowed."
              />
            </div>
            <div>
              <div className="fw-semibold small text-uppercase text-muted mb-2">Borrowing History</div>
              <LoanTable
                loans={child.history || []}
                emptyMessage="No previous borrowing history recorded."
              />
            </div>
          </Card>
        ))
      )}
    </div>
  );
};
