import React, { useState, useEffect, useCallback } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { AppLayout, NavItem } from '../layouts/AppLayout';
import { apiFetch } from '../services/api';
import { useAuth } from '../hooks/useAuth';
import {
  AlertBanner,
  Badge,
  Button,
  Card,
  DataTable,
  FormField,
  LoadingState,
  Modal,
  StatCard,
} from '../components/ui';
import {
  DashboardHeader,
  StatisticCard as ModernStatCard,
  DonutChart,
  QuickActionGrid,
} from '../components/dashboard';
import { getDeadlineStatus } from '../utils/deadlines';
import { UnifiedProfilePanel } from '../components/UnifiedProfilePanel';
import { StudentAssignmentsPanel } from '../components/StudentAssignmentsPanel';
import { AcademicCalendarPanel } from '../components/AcademicCalendarPanel';
import { StudentBoardingPanel } from '../components/PortalBoardingView';
import { StudentLibraryPanel } from '../components/PortalLibraryView';

const STUDENT_NAV: NavItem[] = [
  { id: 'dashboard', label: 'My Dashboard', icon: 'bi-grid-1x2-fill', section: 'OVERVIEW' },
  { id: 'results', label: 'Exam Results & Report Card', icon: 'bi-award-fill', section: 'ACADEMICS' },
  { id: 'timetable', label: 'My Timetable', icon: 'bi-calendar3-week', section: 'ACADEMICS' },
  { id: 'calendar', label: 'Academic Calendar', icon: 'bi-calendar3', section: 'ACADEMICS' },
  { id: 'attendance', label: 'My Attendance', icon: 'bi-calendar2-check-fill', section: 'ACADEMICS' },
  { id: 'notes', label: 'Classroom Notes', icon: 'bi-journal-bookmark-fill', section: 'LEARNING' },
  { id: 'assignments', label: 'Assignments', icon: 'bi-journal-text', section: 'LEARNING' },
  { id: 'materials', label: 'Study Materials', icon: 'bi-book-half', section: 'LEARNING' },
  { id: 'library', label: 'My Library Books', icon: 'bi-book', section: 'LEARNING' },
  { id: 'fees', label: 'School Fees & Payments', icon: 'bi-wallet2', section: 'FINANCE' },
  { id: 'announcements', label: 'Announcements', icon: 'bi-megaphone-fill', section: 'COMMUNICATION' },
  { id: 'profile', label: 'My Profile', icon: 'bi-person-circle', section: 'ACCOUNT' },
];

export const StudentPortal: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { user, school } = useAuth();
  const [activeTab, setActiveTab] = useState('dashboard');
  const [highlightedAssignmentId, setHighlightedAssignmentId] = useState<number | null>(null);
  const [data, setData] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedReportTerm, setSelectedReportTerm] = useState('');
  const [notesSearch, setNotesSearch] = useState('');

  // Fee checkout modal
  const [checkoutTerm, setCheckoutTerm] = useState<any>(null);
  const [payAmount, setPayAmount] = useState('');
  const [payMethod, setPayMethod] = useState<'mobile_money' | 'card'>('mobile_money');
  const [payPhone, setPayPhone] = useState('0977123456');
  const [submittingPay, setSubmittingPay] = useState(false);

  const loadOverview = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch('/api/student/overview');
      setData(res);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  const isBoardingEnabled = Boolean(school?.boarding_enabled);
  const studentNavItems: NavItem[] = isBoardingEnabled
    ? [
        ...STUDENT_NAV.slice(0, STUDENT_NAV.length - 1),
        {
          id: 'boarding',
          label: 'My Boarding Accommodation',
          icon: 'bi-house-door-fill',
          section: 'CAMPUS',
        },
        STUDENT_NAV[STUDENT_NAV.length - 1],
      ]
    : STUDENT_NAV;

  useEffect(() => {
    const tabParam = searchParams.get('tab');
    const validIds = new Set(studentNavItems.map((i) => i.id));
    if (tabParam && validIds.has(tabParam)) {
      setActiveTab(tabParam);
    }
    const assignParam = searchParams.get('assignment_id');
    const parsedAssign = assignParam && /^\d+$/.test(assignParam) ? Number(assignParam) : null;
    setHighlightedAssignmentId(parsedAssign);
  }, [searchParams, isBoardingEnabled]);

  useEffect(() => {
    if (!isBoardingEnabled && activeTab === 'boarding') {
      setActiveTab('dashboard');
    }
  }, [isBoardingEnabled, activeTab]);

  useEffect(() => {
    loadOverview();
  }, [loadOverview]);

  const handleFeeCheckout = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!checkoutTerm || !data?.student) return;
    setSubmittingPay(true);
    setError(null);
    try {
      const res = await apiFetch('/api/billing/checkout-fee', {
        method: 'POST',
        body: JSON.stringify({
          student_id: data.student.id,
          term_id: checkoutTerm.term_id,
          amount: payAmount,
          payment_method: payMethod,
          phone_number: payPhone,
        }),
      });
      setCheckoutTerm(null);
      navigate(`/billing/status/${res.reference_id}`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSubmittingPay(false);
    }
  };

  if (loading) return <LoadingState message="Loading Student Portal..." />;

  const student = data?.student || {};
  const feeBalances = data?.fee_balances || [];
  const payments = data?.payments || [];
  const results = data?.results || [];
  const assignments = data?.assignments || [];
  const materials = data?.materials || [];
  const classroomNotes = data?.classroom_notes || [];
  const announcements = data?.announcements || [];
  const timetable = data?.timetable || [];
  const attendance = data?.attendance || { present: 0, absent: 0, total: 0, rate: 100, records: [] };
  const attendanceRecords: any[] = Array.isArray(attendance?.records) ? attendance.records : [];
  const attendanceRate =
    typeof attendance?.rate === 'number'
      ? Math.round(attendance.rate)
      : attendanceRecords.length > 0
      ? Math.round(
          (attendanceRecords.filter((a: any) => a.status === 'Present' || a.status === 'Late').length /
            attendanceRecords.length) *
            100
        )
      : 100;
  const presentDays = attendance?.present ?? attendanceRecords.filter((a: any) => a.status === 'Present' || a.status === 'Late').length;
  const totalAttendanceDays = attendance?.total ?? attendanceRecords.length;
  const terms = data?.terms || [];

  const filteredNotes = classroomNotes.filter((n: any) => {
    const q = notesSearch.trim().toLowerCase();
    if (!q) return true;
    return (
      (n.title || '').toLowerCase().includes(q) ||
      (n.subject_name || '').toLowerCase().includes(q) ||
      (n.topic || '').toLowerCase().includes(q) ||
      (n.teacher_name || '').toLowerCase().includes(q)
    );
  });

  const totalBalance = feeBalances.reduce(
    (acc: number, b: any) => acc + Number(b.balance || 0),
    0
  );

  return (
    <AppLayout
      title="Student Portal"
      subtitle={`Class: ${student.class_name || '—'} • Admission No: ${student.admission_no || '—'}`}
      navItems={studentNavItems}
      activeTab={activeTab}
      onSelectTab={setActiveTab}
    >
      <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />

      {activeTab === 'dashboard' && (
        <>
          <DashboardHeader
            title="Student Learning Space"
            userName={student.first_name ? `${student.first_name} ${student.last_name}` : user?.username || 'Student'}
            userRole="Student Portal"
            schoolName={school?.name || student.school_name || 'SchoolStacks Academy'}
            academicTerm={data?.active_term?.name || 'Term 1'}
            academicYear={data?.active_term?.academic_year || '2026'}
            badgeText={`Admission: ${student.admission_no || '-'}`}
            badgeVariant="blue"
            quickStats={[
              {
                label: 'Class',
                value: student.class_name || '—',
                icon: 'bi-person-vcard',
              },
              {
                label: 'Attendance',
                value: `${attendanceRate}%`,
                icon: 'bi-calendar2-check',
              },
              {
                label: 'Fee Balance',
                value: `K${totalBalance.toFixed(0)}`,
                icon: 'bi-wallet2',
              },
            ]}
            actions={
              totalBalance > 0 ? (
                <Button
                  size="sm"
                  variant="accent"
                  icon="bi-cash-coin"
                  onClick={() => setActiveTab('fees')}
                >
                  Pay Tuition
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="outline"
                  icon="bi-award"
                  onClick={() => setActiveTab('results')}
                >
                  View Grades
                </Button>
              )
            }
          />

          {/* Quick Actions */}
          <div className="mb-4">
            <QuickActionGrid
              columns={4}
              actions={[
                {
                  icon: 'bi-award-fill',
                  label: 'Exam Results',
                  description: 'Published marks & grades',
                  color: '#002583',
                  onClick: () => setActiveTab('results'),
                },
                {
                  icon: 'bi-calendar3-week',
                  label: 'Class Timetable',
                  description: 'Weekly schedule & periods',
                  color: '#7C3AED',
                  onClick: () => setActiveTab('timetable'),
                },
                {
                  icon: 'bi-calendar2-check-fill',
                  label: 'My Attendance',
                  description: 'Daily roll call history',
                  color: '#059669',
                  onClick: () => setActiveTab('attendance'),
                },
                {
                  icon: 'bi-wallet2',
                  label: 'Tuition Fees',
                  description: 'Online payments & receipts',
                  color: '#D97706',
                  badge: totalBalance > 0 ? `K${totalBalance.toFixed(0)}` : undefined,
                  onClick: () => setActiveTab('fees'),
                },
              ]}
            />
          </div>

          {/* Modern Statistic Cards */}
          <div className="row g-3 mb-4">
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-person-vcard-fill"
                label="Enrolled Class"
                value={student.class_name || '—'}
                variant="blue"
                trend={{
                  text: student.class_teacher_name ? `Teacher: ${student.class_teacher_name}` : 'Enrolled',
                  positive: true,
                }}
                onClick={() => setActiveTab('timetable')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-calendar2-check-fill"
                label="Term Attendance"
                value={`${attendanceRate}%`}
                variant="emerald"
                trend={{
                  text: `${presentDays} Present of ${totalAttendanceDays} Days`,
                  positive: true,
                }}
                onClick={() => setActiveTab('attendance')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-award-fill"
                label="Published Results"
                value={results.length}
                variant="purple"
                trend={{
                  text: results.length > 0 ? `${results.filter((r: any) => (r.marks || 0) >= 50).length} Subjects Passed` : 'Pending Term Exams',
                  positive: results.length > 0,
                }}
                onClick={() => setActiveTab('results')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-wallet2"
                label="Tuition Balance"
                value={`K${totalBalance.toFixed(2)}`}
                variant={totalBalance > 0 ? 'rose' : 'emerald'}
                trend={{
                  text: totalBalance > 0 ? 'Payment Outstanding' : 'Fees Cleared in Full',
                  positive: totalBalance <= 0,
                }}
                onClick={() => setActiveTab('fees')}
              />
            </div>
          </div>

          {/* Results & Attendance Breakdown Row */}
          <div className="row g-4 mb-4">
            <div className="col-lg-7">
              <Card
                title="Recent Academic Results"
                subtitle="Approved term assessment and examination marks"
                actions={
                  <div className="d-flex flex-wrap gap-2">
                    {data?.terms?.[0]?.id && (
                      <>
                        <a
                          href={`/student/report-card/${student.id}/${data.terms[0].id}?download=1`}
                          className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                        >
                          <i className="bi bi-download me-1" /> Download
                        </a>
                        <a
                          href={`/student/report-card/${student.id}/${data.terms[0].id}?print=1`}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                        >
                          <i className="bi bi-printer me-1" /> Print
                        </a>
                      </>
                    )}
                    <Button size="sm" variant="accent" onClick={() => setActiveTab('results')}>
                      All Results
                    </Button>
                  </div>
                }
              >
                {results.length === 0 ? (
                  <div className="text-muted small py-4 text-center">
                    No examination results have been published for this term yet.
                  </div>
                ) : (
                  <DataTable
                    rows={results}
                    columns={[
                      { header: 'Subject', render: (r) => <span className="fw-bold text-dark">{r.subject}</span> },
                      {
                        header: 'Score',
                        render: (r) => (
                          <span className={`fw-bold ${r.marks >= 40 ? 'text-success' : 'text-danger'}`}>
                            {r.marks}%
                          </span>
                        ),
                      },
                      {
                        header: 'ECZ Grade',
                        render: (r) => (
                          <div className="d-flex align-items-center gap-2">
                            <Badge variant={r.marks >= 40 ? 'success' : 'danger'}>{r.grade}</Badge>
                            {r.grade_description && (
                              <span className="small text-muted">{r.grade_description}</span>
                            )}
                          </div>
                        ),
                      },
                    ]}
                  />
                )}
              </Card>
            </div>

            <div className="col-lg-5">
              <Card title="Attendance Summary" subtitle="Term record">
                <DonutChart
                  data={[
                    {
                      label: 'Present',
                      value: attendanceRecords.filter((a: any) => a.status === 'Present').length,
                      color: '#10B981',
                    },
                    {
                      label: 'Late',
                      value: attendanceRecords.filter((a: any) => a.status === 'Late').length,
                      color: '#F59E0B',
                    },
                    {
                      label: 'Absent',
                      value: attendanceRecords.filter((a: any) => a.status === 'Absent').length,
                      color: '#EF4444',
                    },
                    {
                      label: 'Excused',
                      value: attendanceRecords.filter((a: any) => a.status === 'Excused' || a.status === 'Sick').length,
                      color: '#3B82F6',
                    },
                  ]}
                  centerValue={`${attendanceRate}%`}
                  centerLabel="Present"
                  unit="%"
                />
              </Card>
            </div>
          </div>

          {/* Term Fee Balances Card */}
          <Card
            title="School Fee Statements & Online Checkout"
            subtitle="Secure payment via MTN, Airtel, and Zamtel mobile money"
            actions={
              <Button size="sm" variant="accent" onClick={() => setActiveTab('fees')}>
                Manage Fees
              </Button>
            }
          >
            <DataTable
              rows={feeBalances}
              columns={[
                { header: 'Term', render: (b) => <span className="fw-bold">{b.term_name}</span> },
                {
                  header: 'Fee Categories',
                  render: (b) =>
                    Array.isArray(b.categories) && b.categories.length > 0 ? (
                      <div className="d-flex flex-wrap gap-1">
                        {b.categories.map((c: any) => (
                          <span
                            key={c.id || c.category}
                            className="badge bg-light text-dark border fw-normal"
                          >
                            {c.category}: <strong>K{Number(c.amount || 0).toFixed(2)}</strong>
                          </span>
                        ))}
                      </div>
                    ) : (
                      <span className="text-muted small">No fees configured</span>
                    ),
                },
                {
                  header: 'Total Payable',
                  render: (b) => <span className="fw-semibold">K{Number(b.total_fees || 0).toFixed(2)}</span>,
                },
                {
                  header: 'Balance Due (ZMW)',
                  render: (b) => (
                    <span className="fw-bold" style={{ color: b.balance > 0 ? '#DC2626' : '#059669' }}>
                      K{Number(b.balance || 0).toFixed(2)}
                    </span>
                  ),
                },
                {
                  header: 'Action',
                  render: (b) =>
                    b.balance > 0 ? (
                      <Button
                        size="sm"
                        variant="accent"
                        onClick={() => {
                          setCheckoutTerm(b);
                          setPayAmount(String(b.balance));
                        }}
                      >
                        <i className="bi bi-credit-card-2-front me-1" /> Pay Now
                      </Button>
                    ) : (
                      <Badge variant="success">Cleared</Badge>
                    ),
                },
              ]}
            />
          </Card>
        </>
      )}

      {activeTab === 'fees' && (
        <div className="row g-4">
          <div className="col-lg-6">
            <Card
              title="Term Fee Breakdown & Online Checkout (ZMW)"
              subtitle="Itemized school fee categories and remaining balance per term"
            >
              {feeBalances.length === 0 ? (
                <div className="text-muted small py-3 text-center">No academic terms configured yet.</div>
              ) : (
                <div className="d-flex flex-column gap-3">
                  {feeBalances.map((b: any) => (
                    <div key={b.term_id} className="border rounded-3 p-3 bg-light">
                      <div className="d-flex justify-content-between align-items-center mb-2">
                        <span className="fw-bold text-dark">{b.term_name}</span>
                        {b.balance > 0 ? (
                          <Button
                            size="sm"
                            variant="accent"
                            onClick={() => {
                              setCheckoutTerm(b);
                              setPayAmount(String(b.balance));
                            }}
                          >
                            <i className="bi bi-credit-card-2-front me-1" /> Pay Online
                          </Button>
                        ) : (
                          <Badge variant="success">Paid in Full</Badge>
                        )}
                      </div>

                      {Array.isArray(b.categories) && b.categories.length > 0 ? (
                        <div className="bg-white border rounded p-2 mb-2 small">
                          {b.categories.map((cat: any) => (
                            <div
                              key={cat.id || cat.category}
                              className="d-flex justify-content-between py-1 border-bottom"
                            >
                              <span>
                                <strong>{cat.category}</strong>
                                {cat.name && cat.name !== `${cat.category} Fee` ? ` — ${cat.name}` : ''}
                              </span>
                              <span className="fw-semibold">K{Number(cat.amount || 0).toFixed(2)}</span>
                            </div>
                          ))}
                          <div className="d-flex justify-content-between pt-2 fw-bold text-dark">
                            <span>Total School Fees</span>
                            <span>K{Number(b.total_fees || 0).toFixed(2)}</span>
                          </div>
                          <div className="d-flex justify-content-between pt-1 text-success">
                            <span>Completed Payments</span>
                            <span>- K{Number(b.amount_paid || 0).toFixed(2)}</span>
                          </div>
                        </div>
                      ) : (
                        <div className="small text-muted mb-2">No fee categories assigned for this term.</div>
                      )}

                      <div className="d-flex justify-content-between align-items-center small fw-bold">
                        <span>Outstanding Balance</span>
                        <span className={b.balance > 0 ? 'text-danger fs-6' : 'text-success fs-6'}>
                          K{Number(b.balance || 0).toFixed(2)}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </Card>
          </div>
          <div className="col-lg-6">
            <Card title="My Payment History & Receipts">
              <DataTable
                rows={payments}
                columns={[
                  { header: 'Term', render: (p) => p.term_name },
                  { header: 'Amount', render: (p) => `K${Number(p.amount_paid || 0).toFixed(2)}` },
                  {
                    header: 'Status',
                    render: (p) => (
                      <Badge variant={p.status === 'completed' ? 'success' : 'mustard'}>
                        {p.status}
                      </Badge>
                    ),
                  },
                  {
                    header: 'Receipt',
                    render: (p) =>
                      p.status === 'completed' ? (
                        <Link
                          to={`/admin/receipt/${p.id}`}
                          className="edu-btn edu-btn-outline edu-btn-sm"
                        >
                          {p.reference || 'View Receipt'}
                        </Link>
                      ) : p.lipila_reference_id ? (
                        <Link
                          to={`/billing/status/${p.lipila_reference_id}`}
                          className="edu-btn edu-btn-accent edu-btn-sm"
                        >
                          Simulate / Status
                        </Link>
                      ) : (
                        '—'
                      ),
                  },
                ]}
              />
            </Card>
          </div>
        </div>
      )}

      {activeTab === 'timetable' && (
        <Card
          title="My Weekly Class Timetable"
          subtitle={`Class schedule for ${student.class_name || 'Enrolled Class'}`}
        >
          {timetable.length === 0 ? (
            <div className="text-center py-4 text-muted">
              <i className="bi bi-calendar3-week fs-1 mb-2 d-block" />
              <div className="fw-bold">No Scheduled Lessons Found</div>
              <div className="small">Your school timetable for this class has not been published yet.</div>
            </div>
          ) : (
            <div className="d-flex flex-column gap-3">
              {['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'].map((day) => {
                const daySlots = timetable.filter((t: any) => t.day.toLowerCase() === day.toLowerCase());
                return (
                  <div key={day} className="border rounded p-3 bg-light">
                    <div className="d-flex justify-content-between align-items-center mb-2">
                      <h6 className="fw-bold text-primary mb-0">{day}</h6>
                      <Badge variant={daySlots.length > 0 ? 'blue' : 'neutral'}>
                        {daySlots.length} Lesson{daySlots.length === 1 ? '' : 's'}
                      </Badge>
                    </div>
                    {daySlots.length === 0 ? (
                      <div className="text-muted small fst-italic">No classes scheduled on {day}.</div>
                    ) : (
                      <div className="row g-2">
                        {daySlots.map((slot: any) => (
                          <div key={slot.id} className="col-md-6 col-lg-4">
                            <div className="card p-2 shadow-sm border h-100 bg-white">
                              <div className="d-flex justify-content-between align-items-center mb-1">
                                <span className="badge bg-primary-subtle text-primary fw-bold">
                                  {slot.start_time} - {slot.end_time}
                                </span>
                                <span className="small text-muted">
                                  <i className="bi bi-geo-alt me-1" /> {slot.room || 'Main Class'}
                                </span>
                              </div>
                              <div className="fw-bold fs-6 text-dark">{slot.subject_name}</div>
                              <div className="small text-secondary">
                                <i className="bi bi-person me-1" /> Teacher: <strong>{slot.teacher_name || 'Assigned Staff'}</strong>
                              </div>
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </Card>
      )}

      {activeTab === 'attendance' && (
        <>
          <div className="row g-3 mb-4">
            <div className="col-sm-6 col-xl-3">
              <StatCard
                icon="bi-pie-chart-fill"
                label="Attendance Rate"
                value={`${attendance.rate || 0}%`}
                variant="blue"
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <StatCard
                icon="bi-check-circle-fill"
                label="Days Present"
                value={attendance.present || 0}
                variant="blue"
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <StatCard
                icon="bi-x-circle-fill"
                label="Days Absent"
                value={attendance.absent || 0}
                variant="mustard"
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <StatCard
                icon="bi-calendar-check"
                label="Total Recorded Days"
                value={attendance.total || 0}
              />
            </div>
          </div>

          <Card title="My Attendance History">
            <DataTable
              rows={attendance.records || []}
              columns={[
                { header: 'Date', render: (a: any) => <span className="fw-bold">{a.date}</span> },
                {
                  header: 'Status',
                  render: (a: any) => {
                    let badgeVar: any = 'neutral';
                    if (a.status === 'Present') badgeVar = 'success';
                    else if (a.status === 'Late') badgeVar = 'mustard';
                    else if (a.status === 'Absent') badgeVar = 'danger';
                    else if (a.status === 'Sick') badgeVar = 'mustard';
                    else if (a.status === 'Excused') badgeVar = 'blue';
                    return <Badge variant={badgeVar}>{a.status}</Badge>;
                  },
                },
                { header: 'Remarks', render: (a: any) => a.remarks || '—' },
              ]}
            />
          </Card>
        </>
      )}

      {activeTab === 'results' && (
        <Card
          title="Academic Results & Official Report Card"
          subtitle="View approved marks and download or print your official term report card"
          actions={
            <div className="d-flex flex-wrap align-items-center gap-2">
              <select
                className="edu-select py-1"
                style={{ width: 'auto' }}
                value={selectedReportTerm || (feeBalances[0]?.term_id ? String(feeBalances[0].term_id) : terms[0]?.id ? String(terms[0].id) : '')}
                onChange={(e) => setSelectedReportTerm(e.target.value)}
              >
                {(terms.length > 0 ? terms : feeBalances).map((t: any) => (
                  <option key={t.id || t.term_id} value={t.id || t.term_id}>
                    {t.name || t.term_name}
                  </option>
                ))}
              </select>
              <a
                href={`/student/report-card/${student.id}/${selectedReportTerm || feeBalances[0]?.term_id || terms[0]?.id || 1}?download=1`}
                className="edu-btn edu-btn-accent edu-btn-sm text-decoration-none"
              >
                <i className="bi bi-download me-1" /> Download
              </a>
              <a
                href={`/student/report-card/${student.id}/${selectedReportTerm || feeBalances[0]?.term_id || terms[0]?.id || 1}?print=1`}
                target="_blank"
                rel="noopener noreferrer"
                className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
              >
                <i className="bi bi-printer me-1" /> Print
              </a>
            </div>
          }
        >
          <DataTable
            rows={results}
            columns={[
              { header: 'Subject', render: (r) => <span className="fw-bold">{r.subject}</span> },
              { header: 'Exam', render: (r) => r.exam },
              { header: 'Score', render: (r) => <span className="fw-bold">{r.marks}%</span> },
              {
                header: 'ECZ Grade',
                render: (r) => <Badge variant={r.marks >= 40 ? 'mustard' : 'danger'}>{r.grade}</Badge>,
              },
              {
                header: 'Description',
                render: (r) => (
                  <span className={`fw-semibold ${r.marks >= 40 ? 'text-dark' : 'text-danger'}`}>
                    {r.grade_description || '—'}
                  </span>
                ),
              },
              { header: 'Remarks', render: (r) => r.remarks || '—' },
            ]}
          />
        </Card>
      )}

      {activeTab === 'notes' && (
        <Card
          title="Classroom Notes"
          subtitle={`Lesson notes shared by your teachers for ${student.class_name || 'your class'}`}
          actions={
            <input
              type="search"
              className="edu-input py-1"
              style={{ minWidth: 220 }}
              placeholder="Search by title, subject, or teacher..."
              value={notesSearch}
              onChange={(e) => setNotesSearch(e.target.value)}
            />
          }
        >
          {filteredNotes.length === 0 ? (
            <div className="text-center py-5 text-muted">
              <i className="bi bi-journal-bookmark fs-1 d-block mb-2 opacity-50" />
              <div className="fw-semibold">No Classroom Notes Available</div>
              <div className="small">
                {notesSearch
                  ? 'No classroom notes match your search filter.'
                  : 'Your teachers have not uploaded any classroom notes for your class yet.'}
              </div>
            </div>
          ) : (
            <DataTable
              rows={filteredNotes}
              resetKey={notesSearch}
              columns={[
                {
                  header: 'Title & Topic',
                  render: (n) => (
                    <div>
                      <div className="fw-bold text-dark">{n.title}</div>
                      {n.topic && <div className="small text-primary fw-medium">Topic: {n.topic}</div>}
                      {n.description && <div className="small text-muted">{n.description}</div>}
                    </div>
                  ),
                },
                { header: 'Subject', render: (n) => <Badge variant="blue">{n.subject_name}</Badge> },
                { header: 'Class', render: (n) => n.class_name || student.class_name || '—' },
                { header: 'Teacher', render: (n) => <span className="fw-medium">{n.teacher_name || 'School Staff'}</span> },
                {
                  header: 'Upload Date',
                  render: (n) =>
                    n.publication_date
                      ? new Date(n.publication_date).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
                      : n.created_at
                      ? new Date(n.created_at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
                      : '—',
                },
                {
                  header: 'Attachment',
                  render: (n) =>
                    n.has_attachment ? (
                      <a
                        href={`/api/notes/${n.id}/download`}
                        className="edu-btn edu-btn-primary edu-btn-sm text-decoration-none"
                      >
                        <i className="bi bi-download me-1" /> Download
                      </a>
                    ) : (
                      <span className="text-muted small">Text note</span>
                    ),
                },
              ]}
            />
          )}
        </Card>
      )}

      {activeTab === 'assignments' && (
        <StudentAssignmentsPanel
          assignments={assignments}
          classNameLabel={student.class_name}
          onRefresh={loadOverview}
          highlightedAssignmentId={highlightedAssignmentId}
        />
      )}

      {activeTab === 'materials' && (
        <Card title="Study Materials" subtitle={`Learning resources for ${student.class_name || 'your class'}`}>
          <DataTable
            rows={materials}
            columns={[
              {
                header: 'Title & Description',
                render: (m) => (
                  <div>
                    <div className="fw-bold text-dark">{m.title}</div>
                    {m.description && <div className="small text-muted">{m.description}</div>}
                  </div>
                ),
              },
              { header: 'Teacher', render: (m) => <span className="fw-medium">{m.teacher_name || 'School Staff'}</span> },
              { header: 'Subject', render: (m) => <Badge variant="blue">{m.subject_name}</Badge> },
              { header: 'Class', render: (m) => m.class_name || student.class_name || '—' },
              {
                header: 'Deadline',
                render: () => <Badge variant="neutral">No deadline</Badge>,
              },
              {
                header: 'Download',
                render: (m) => (
                  <a
                    href={`/api/materials/${m.id}/download`}
                    className="edu-btn edu-btn-primary edu-btn-sm text-decoration-none"
                  >
                    <i className="bi bi-download me-1" /> Download
                  </a>
                ),
              },
            ]}
          />
        </Card>
      )}

      {activeTab === 'announcements' && (
        <Card title="School Announcements">
          <DataTable
            rows={announcements}
            columns={[
              {
                header: 'Notice',
                render: (a) => (
                  <div>
                    <div className="fw-bold">{a.title}</div>
                    <div className="small text-muted">{a.message}</div>
                  </div>
                ),
              },
            ]}
          />
        </Card>
      )}

      {!loading && activeTab === 'calendar' && (
        <AcademicCalendarPanel
          title="Academic Calendar"
          subtitle="Upcoming holidays, examinations, school events, and assignment deadlines"
        />
      )}

      {!loading && isBoardingEnabled && activeTab === 'boarding' && (
        <StudentBoardingPanel />
      )}

      {!loading && activeTab === 'library' && (
        <StudentLibraryPanel />
      )}

      {!loading && activeTab === 'profile' && (
        <UnifiedProfilePanel readOnly onProfileSaved={loadOverview} />
      )}

      {/* Fee Checkout Modal */}
      <Modal
        open={Boolean(checkoutTerm)}
        title={`Pay School Fees — ${checkoutTerm?.term_name || ''}`}
        onClose={() => setCheckoutTerm(null)}
      >
        <form onSubmit={handleFeeCheckout}>
          <FormField label="Amount to Pay (ZMW)">
            <input
              type="number"
              step="0.01"
              className="edu-input"
              value={payAmount}
              onChange={(e) => setPayAmount(e.target.value)}
              required
            />
          </FormField>
          <FormField label="Payment Method">
            <select
              className="edu-select"
              value={payMethod}
              onChange={(e) => setPayMethod(e.target.value as 'mobile_money' | 'card')}
            >
              <option value="mobile_money">Mobile Money (MTN / Airtel / Zamtel)</option>
              <option value="card">Visa / Mastercard</option>
            </select>
          </FormField>
          <FormField label="Mobile Money Phone Number">
            <input
              className="edu-input"
              value={payPhone}
              onChange={(e) => setPayPhone(e.target.value)}
              required
            />
          </FormField>
          <div className="d-flex justify-content-end gap-2 mt-3">
            <Button type="button" variant="outline" onClick={() => setCheckoutTerm(null)}>
              Cancel
            </Button>
            <Button type="submit" variant="accent" disabled={submittingPay}>
              {submittingPay ? 'Initiating...' : 'Proceed to Secure Payment'}
            </Button>
          </div>
        </form>
      </Modal>
    </AppLayout>
  );
};
