import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { AlertBanner, Badge, Button, Card, DataTable, LoadingState } from './ui';

export interface PortalBoardingAllocation {
  id: number;
  house_name: string | null;
  house_code: string | null;
  gender_policy: string | null;
  warden_name: string | null;
  room_number: string | null;
  floor: string | null;
  bed_code: string | null;
  status: string;
  check_in_date: string | null;
  check_out_date: string | null;
  academic_year_name: string | null;
  term_name: string | null;
  notes: string | null;
}

interface StudentBoardingResponse {
  boarding_enabled: boolean;
  student: {
    id: number;
    full_name: string;
    admission_no: string;
    class_name: string | null;
  } | null;
  active_allocation: PortalBoardingAllocation | null;
  history: PortalBoardingAllocation[];
}

interface ParentChildBoarding {
  student_id: number;
  student_name: string;
  admission_no: string;
  class_name: string | null;
  active_allocation: PortalBoardingAllocation | null;
  history: PortalBoardingAllocation[];
}

interface ParentBoardingResponse {
  boarding_enabled: boolean;
  children: ParentChildBoarding[];
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString('en-GB', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
  });
}

function formatGenderPolicy(policy: string | null | undefined): string {
  if (!policy) return '—';
  const map: Record<string, string> = {
    boys: 'Boys',
    girls: 'Girls',
    mixed: 'Mixed',
  };
  return map[policy.toLowerCase()] || policy;
}

function statusMeta(status: string): { label: string; variant: 'success' | 'blue' | 'danger' | 'neutral' } {
  switch ((status || '').toLowerCase()) {
    case 'active':
      return { label: 'Active', variant: 'success' };
    case 'transferred':
      return { label: 'Transferred', variant: 'blue' };
    case 'checked_out':
      return { label: 'Checked Out', variant: 'neutral' };
    case 'cancelled':
      return { label: 'Cancelled', variant: 'danger' };
    default:
      return { label: status || 'Unknown', variant: 'neutral' };
  }
}

const AllocationDetailsGrid: React.FC<{ allocation: PortalBoardingAllocation }> = ({ allocation }) => {
  const st = statusMeta(allocation.status);
  const periodLabel = [allocation.academic_year_name, allocation.term_name]
    .filter(Boolean)
    .join(' • ');

  return (
    <div className="d-flex flex-column gap-3" aria-label="Active boarding accommodation details">
      <div className="row g-3">
        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-light h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-house-door-fill me-1 text-primary" />
              Boarding House
            </div>
            <div className="fw-bold text-dark">
              {allocation.house_name || '—'}
              {allocation.house_code ? (
                <span className="text-muted fw-normal ms-1">({allocation.house_code})</span>
              ) : null}
            </div>
            {allocation.gender_policy && (
              <div className="small text-muted mt-1">
                Policy: {formatGenderPolicy(allocation.gender_policy)}
              </div>
            )}
          </div>
        </div>

        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-light h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-door-open-fill me-1 text-primary" />
              Room
            </div>
            <div className="fw-bold text-dark">{allocation.room_number || '—'}</div>
            {allocation.floor && (
              <div className="small text-muted mt-1">Floor: {allocation.floor}</div>
            )}
          </div>
        </div>

        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-light h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-lamp-fill me-1 text-primary" />
              Assigned Bed
            </div>
            <div className="fw-bold text-dark">{allocation.bed_code || '—'}</div>
            <div className="mt-1">
              <Badge variant={st.variant}>{st.label}</Badge>
            </div>
          </div>
        </div>

        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-white h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-calendar-check me-1 text-primary" />
              Allocation Start Date
            </div>
            <div className="fw-semibold text-dark">{formatDate(allocation.check_in_date)}</div>
            {allocation.check_out_date && (
              <div className="small text-muted mt-1">
                End Date: {formatDate(allocation.check_out_date)}
              </div>
            )}
          </div>
        </div>

        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-white h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-person-badge me-1 text-primary" />
              House Warden
            </div>
            <div className="fw-semibold text-dark">{allocation.warden_name || 'Not specified'}</div>
          </div>
        </div>

        <div className="col-12 col-sm-6 col-lg-4">
          <div className="p-3 rounded-3 border bg-white h-100">
            <div className="text-muted small mb-1">
              <i className="bi bi-calendar3 me-1 text-primary" />
              Academic Period
            </div>
            <div className="fw-semibold text-dark">{periodLabel || 'Current Period'}</div>
          </div>
        </div>
      </div>

      {allocation.notes && (
        <div className="p-3 rounded-3 border bg-light small">
          <span className="fw-semibold text-dark me-1">Notes:</span>
          <span className="text-muted">{allocation.notes}</span>
        </div>
      )}
    </div>
  );
};

const AllocationHistoryTable: React.FC<{ history: PortalBoardingAllocation[] }> = ({ history }) => {
  if (!history || history.length === 0) return null;

  return (
    <div className="mt-4">
      <h6 className="fw-bold text-secondary mb-2">Previous Accommodation History</h6>
      <DataTable
        rows={history}
        columns={[
          {
            header: 'House',
            render: (h) => h.house_name || '—',
          },
          {
            header: 'Room / Bed',
            render: (h) => `${h.room_number || '—'} / ${h.bed_code || '—'}`,
          },
          {
            header: 'Check-In',
            render: (h) => formatDate(h.check_in_date),
          },
          {
            header: 'Check-Out',
            render: (h) => formatDate(h.check_out_date),
          },
          {
            header: 'Status',
            render: (h) => {
              const st = statusMeta(h.status);
              return <Badge variant={st.variant}>{st.label}</Badge>;
            },
          },
        ]}
      />
    </div>
  );
};

export const StudentBoardingPanel: React.FC = () => {
  const [data, setData] = useState<StudentBoardingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadBoarding = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<StudentBoardingResponse>('/api/student/boarding');
      setData(res);
    } catch (err: any) {
      setError(err?.message || 'Unable to load boarding accommodation information.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadBoarding();
  }, [loadBoarding]);

  if (loading) {
    return <LoadingState message="Loading your boarding accommodation..." />;
  }

  return (
    <div className="d-flex flex-column gap-3">
      {error && (
        <AlertBanner
          variant="danger"
          message={error}
          onDismiss={() => setError(null)}
        />
      )}

      <Card
        title="My Boarding Accommodation"
        subtitle="Read-only summary of your current boarding house, room, and bed assignment"
        actions={
          error ? (
            <Button size="sm" variant="outline" icon="bi-arrow-clockwise" onClick={loadBoarding}>
              Retry
            </Button>
          ) : (
            <Badge variant="neutral">Read-Only</Badge>
          )
        }
      >
        {data?.active_allocation ? (
          <AllocationDetailsGrid allocation={data.active_allocation} />
        ) : (
          <div className="text-center py-4 px-3" role="status">
            <i className="bi bi-house-slash text-muted fs-1 mb-2 d-block" />
            <h6 className="fw-bold text-dark mb-1">No Boarding Accommodation Assigned</h6>
            <p className="text-muted small mb-0 mx-auto" style={{ maxWidth: 480 }}>
              No boarding accommodation is currently assigned to your student account. Please contact
              the school administration if you require boarding placement.
            </p>
          </div>
        )}

        {data?.history && data.history.length > 0 && (
          <AllocationHistoryTable history={data.history} />
        )}
      </Card>
    </div>
  );
};

export const ParentBoardingPanel: React.FC = () => {
  const [data, setData] = useState<ParentBoardingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadBoarding = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<ParentBoardingResponse>('/api/parent/boarding');
      setData(res);
    } catch (err: any) {
      setError(err?.message || 'Unable to load boarding accommodation information.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadBoarding();
  }, [loadBoarding]);

  if (loading) {
    return <LoadingState message="Loading boarding accommodation for your linked children..." />;
  }

  const children = data?.children || [];

  return (
    <div className="d-flex flex-column gap-3">
      {error && (
        <AlertBanner
          variant="danger"
          message={error}
          onDismiss={() => setError(null)}
        />
      )}

      {children.length === 0 ? (
        <Card
          title="Boarding Accommodation"
          subtitle="Read-only boarding placements for your linked children"
          actions={
            error ? (
              <Button size="sm" variant="outline" icon="bi-arrow-clockwise" onClick={loadBoarding}>
                Retry
              </Button>
            ) : (
              <Badge variant="neutral">Read-Only</Badge>
            )
          }
        >
          <div className="text-center py-4 px-3" role="status">
            <i className="bi bi-people text-muted fs-1 mb-2 d-block" />
            <h6 className="fw-bold text-dark mb-1">No Linked Children Found</h6>
            <p className="text-muted small mb-0 mx-auto" style={{ maxWidth: 480 }}>
              There are currently no student profiles linked to your parent account. Please contact
              the school administration to link your child&apos;s record.
            </p>
          </div>
        </Card>
      ) : (
        children.map((child) => (
          <Card
            key={child.student_id}
            title={child.student_name}
            subtitle={`Admission No: ${child.admission_no || '—'}${
              child.class_name ? ` • Class: ${child.class_name}` : ''
            }`}
            actions={
              child.active_allocation ? (
                <Badge variant="success">Boarding Assigned</Badge>
              ) : (
                <Badge variant="neutral">Not Assigned</Badge>
              )
            }
          >
            {child.active_allocation ? (
              <AllocationDetailsGrid allocation={child.active_allocation} />
            ) : (
              <div className="text-center py-3 px-3" role="status">
                <i className="bi bi-house-slash text-muted fs-2 mb-2 d-block" />
                <div className="fw-semibold text-dark small mb-1">
                  No Boarding Accommodation Assigned
                </div>
                <p className="text-muted small mb-0">
                  {child.student_name} does not currently have an active boarding accommodation
                  assignment.
                </p>
              </div>
            )}

            {child.history && child.history.length > 0 && (
              <AllocationHistoryTable history={child.history} />
            )}
          </Card>
        ))
      )}
    </div>
  );
};
