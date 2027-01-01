import React, { useState, useEffect, useCallback, useRef } from 'react';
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
  StatisticCard as ModernStatCard,
  DonutChart,
} from '../components/dashboard';
import { getDeadlineStatus } from '../utils/deadlines';
import { UnifiedProfilePanel } from '../components/UnifiedProfilePanel';
import { AcademicCalendarPanel } from '../components/AcademicCalendarPanel';
import { ParentBoardingPanel } from '../components/PortalBoardingView';
import { ParentLibraryPanel } from '../components/PortalLibraryView';
import {
  NOTIFICATIONS_SYNC_EVENT,
  NotificationItem,
  NotificationListResponse,
  NotificationSyncDetail,
  emitNotificationsChanged,
  getNotificationVisualMeta,
  markNotificationReadAndResolve,
} from '../utils/notifications';

const PARENT_NAV: NavItem[] = [
  { id: 'dashboard', label: 'Dashboard', icon: 'bi-grid-1x2-fill', section: 'OVERVIEW' },
  { id: 'children', label: 'My Children', icon: 'bi-people-fill', section: 'OVERVIEW' },
  { id: 'attendance', label: 'Attendance History', icon: 'bi-calendar-check-fill', section: 'ACADEMICS' },
  { id: 'results', label: 'Results & Report Cards', icon: 'bi-award-fill', section: 'ACADEMICS' },
  { id: 'exams', label: 'Examination Schedule', icon: 'bi-calendar-event-fill', section: 'ACADEMICS' },
  { id: 'timetable', label: 'Child Timetable', icon: 'bi-calendar3-week', section: 'ACADEMICS' },
  { id: 'calendar', label: 'Academic Calendar', icon: 'bi-calendar3', section: 'ACADEMICS' },
  { id: 'assignments', label: 'Homework & Assignments', icon: 'bi-clipboard-check-fill', section: 'LEARNING' },
  { id: 'notes', label: 'Classroom Notes', icon: 'bi-journal-bookmark-fill', section: 'LEARNING' },
  { id: 'materials', label: 'Study Materials', icon: 'bi-folder-symlink-fill', section: 'LEARNING' },
  { id: 'library', label: 'Library Books', icon: 'bi-book', section: 'LEARNING' },
  { id: 'fees', label: 'Fees & Payments', icon: 'bi-credit-card-2-front-fill', section: 'FINANCE' },
  { id: 'announcements', label: 'School Announcements', icon: 'bi-megaphone-fill', section: 'COMMUNICATION' },
  { id: 'notifications', label: 'Notifications', icon: 'bi-bell-fill', section: 'COMMUNICATION' },
  { id: 'profile', label: 'Profile & Settings', icon: 'bi-person-gear', section: 'ACCOUNT' },
];

export const ParentPortal: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { user, school, setUnreadNotifications } = useAuth();
  const [activeTab, setActiveTab] = useState('dashboard');
  const [data, setData] = useState<any>(null);
  const [selectedChildId, setSelectedChildId] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notesSearch, setNotesSearch] = useState('');
  const [selectedReportTerm, setSelectedReportTerm] = useState('');
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [loadingNotifs, setLoadingNotifs] = useState(false);
  const [openingNotifId, setOpeningNotifId] = useState<number | null>(null);
  const [notifError, setNotifError] = useState<string | null>(null);
  const inFlightNotifIds = useRef<Set<number>>(new Set());

  // Fee Checkout Modal
  const [checkoutItem, setCheckoutItem] = useState<{
    studentId: number;
    studentName: string;
    termId: number;
    termName: string;
    balance: number;
  } | null>(null);
  const [payAmount, setPayAmount] = useState('');
  const [payMethod, setPayMethod] = useState<'mobile_money' | 'card'>('mobile_money');
  const [payPhone, setPayPhone] = useState('0977111222');
  const [submitting, setSubmitting] = useState(false);

  const loadOverview = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch('/api/parent/overview');
      setData(res);
      if (res.parent?.phone) setPayPhone(res.parent.phone);
      if (res.children?.[0]) {
        setSelectedChildId((prev) => prev ?? res.children[0].id);
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  const loadNotifications = useCallback(async () => {
    setLoadingNotifs(true);
    try {
      const res = await apiFetch<NotificationListResponse>('/api/notifications');
      setNotifications(res.notifications || []);
      if (typeof res.unread_notifications === 'number') {
        setUnreadNotifications(res.unread_notifications);
      }
    } catch {
      setNotifications([]);
    } finally {
      setLoadingNotifs(false);
    }
  }, [setUnreadNotifications]);

  const isBoardingEnabled = Boolean(school?.boarding_enabled);

  useEffect(() => {
    const tabParam = searchParams.get('tab');
    const validParentTabs = new Set([
      ...PARENT_NAV.map((i) => i.id),
      ...(isBoardingEnabled ? ['boarding'] : []),
    ]);
    if (tabParam && validParentTabs.has(tabParam)) {
      setActiveTab(tabParam);
    }
    const childParam = searchParams.get('child_id');
    if (childParam && /^\d+$/.test(childParam) && Array.isArray(data?.children)) {
      const targetId = Number(childParam);
      if (data.children.some((c: any) => Number(c.id) === targetId)) {
        setSelectedChildId(targetId);
      }
    }
  }, [searchParams, isBoardingEnabled, data?.children]);

  useEffect(() => {
    if (!isBoardingEnabled && activeTab === 'boarding') {
      setActiveTab('dashboard');
    }
  }, [isBoardingEnabled, activeTab]);

  useEffect(() => {
    loadOverview();
    loadNotifications();
  }, [loadOverview, loadNotifications]);

  // FIX 7: Keep ParentPortal's local notification list and sidebar badge
  // synchronised immediately when notifications are marked read from AppLayout's topbar bell.
  useEffect(() => {
    const handleSync = (event: Event) => {
      const detail = (event as CustomEvent<NotificationSyncDetail>).detail;
      if (!detail) return;
      if (detail.allRead) {
        setNotifications((prev) =>
          prev.some((n) => !n.is_read) ? prev.map((n) => ({ ...n, is_read: true })) : prev
        );
      } else if (typeof detail.id === 'number') {
        setNotifications((prev) =>
          prev.some((n) => n.id === detail.id && !n.is_read)
            ? prev.map((n) => (n.id === detail.id ? { ...n, is_read: true } : n))
            : prev
        );
      }
    };
    window.addEventListener(NOTIFICATIONS_SYNC_EVENT, handleSync);
    return () => window.removeEventListener(NOTIFICATIONS_SYNC_EVENT, handleSync);
  }, []);

  const handleParentNotificationClick = async (note: NotificationItem) => {
    if (inFlightNotifIds.current.has(note.id) || openingNotifId !== null) {
      return;
    }
    inFlightNotifIds.current.add(note.id);
    setOpeningNotifId(note.id);
    setNotifError(null);
    try {
      const { targetUrl, unreadCount, updatedNote } = await markNotificationReadAndResolve(
        note,
        user?.role
      );
      setNotifications((prev) => prev.map((n) => (n.id === note.id ? updatedNote : n)));
      if (!note.is_read) {
        emitNotificationsChanged({ id: note.id });
      }
      if (typeof unreadCount === 'number') {
        setUnreadNotifications(unreadCount);
      }
      navigate(targetUrl);
    } catch {
      setNotifError('Unable to open this notification right now. Please try again.');
    } finally {
      inFlightNotifIds.current.delete(note.id);
      setOpeningNotifId(null);
    }
  };

  const handleCheckout = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!checkoutItem) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await apiFetch('/api/billing/checkout-fee', {
        method: 'POST',
        body: JSON.stringify({
          student_id: checkoutItem.studentId,
          term_id: checkoutItem.termId,
          amount: payAmount,
          payment_method: payMethod,
          phone_number: payPhone,
        }),
      });
      setCheckoutItem(null);
      navigate(`/billing/status/${res.reference_id}`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSubmitting(false);
    }
  };

  if (loading) return <LoadingState message="Loading Parent Portal..." />;

  const children: any[] = data?.children || [];
  const child = children.find((c: any) => c.id === selectedChildId) || children[0] || null;
  const announcements: any[] = data?.announcements || [];

  const childFeeTotal = (child?.fee_balances || []).reduce(
    (sum: number, b: any) => sum + Number(b.balance || 0),
    0
  );
  const childResults: any[] = child?.results || [];
  const childAvgMarks =
    childResults.length > 0
      ? Math.round(
          childResults.reduce((acc: number, r: any) => acc + Number(r.marks || 0), 0) /
            childResults.length
        )
      : null;
  const childNotes: any[] = child?.classroom_notes || [];
  const childAssignments: any[] = child?.assignments || [];
  const childMaterials: any[] = child?.materials || [];
  const childExams: any[] = child?.exams || [];
  const childAttendance: any[] = child?.attendance || [];
  const childAttStats = child?.attendance_stats || { present: 0, absent: 0, total: 0, rate: 100 };
  const childTimetable: any[] = child?.timetable || [];
  const childPayments: any[] = child?.payments || [];
  const unreadCount = notifications.filter((n) => !n.is_read).length;

  const filteredNotes = childNotes.filter((n: any) => {
    const q = notesSearch.trim().toLowerCase();
    if (!q) return true;
    return (
      (n.title || '').toLowerCase().includes(q) ||
      (n.subject_name || '').toLowerCase().includes(q) ||
      (n.topic || '').toLowerCase().includes(q) ||
      (n.teacher_name || '').toLowerCase().includes(q)
    );
  });

  const parentNavItems: NavItem[] = (
    isBoardingEnabled
      ? [
          ...PARENT_NAV.slice(0, PARENT_NAV.length - 1),
          {
            id: 'boarding',
            label: 'Boarding Accommodation',
            icon: 'bi-house-door-fill',
            section: 'CAMPUS',
          },
          PARENT_NAV[PARENT_NAV.length - 1],
        ]
      : PARENT_NAV
  ).map((item) =>
    item.id === 'notifications' && unreadCount > 0 ? { ...item, badge: unreadCount } : item
  );

  const activeNavMeta = parentNavItems.find((n) => n.id === activeTab) || parentNavItems[0];

  return (
    <AppLayout
      title={activeNavMeta.label}
      subtitle={
        child
          ? `${child.first_name} ${child.last_name} • ${child.class_name} • ${school?.name || child.school_name || 'SchoolStacks'}`
          : 'Family Portal'
      }
      navItems={parentNavItems}
      activeTab={activeTab}
      onSelectTab={setActiveTab}
      actions={
        children.length > 1 ? (
          <div className="d-flex align-items-center gap-2 w-100 w-sm-auto">
            <label htmlFor="parent-child-selector" className="small fw-semibold text-muted mb-0 text-nowrap">
              Child:
            </label>
            <select
              id="parent-child-selector"
              className="edu-select py-1"
              style={{ minWidth: 190 }}
              value={child?.id || ''}
              onChange={(e) => setSelectedChildId(Number(e.target.value))}
            >
              {children.map((c: any) => (
                <option key={c.id} value={c.id}>
                  {c.first_name} {c.last_name} ({c.class_name})
                </option>
              ))}
            </select>
          </div>
        ) : undefined
      }
    >
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />

      {!child &&
      activeTab !== 'profile' &&
      activeTab !== 'notifications' &&
      activeTab !== 'announcements' &&
      activeTab !== 'boarding' ? (
        <Card title="No Linked Student Found">
          <div className="p-4 text-center">
            <i className="bi bi-people text-muted fs-1 mb-3 d-block" />
            <h5 className="fw-bold text-primary">No Student Profile Linked</h5>
            <p className="text-muted small mx-auto" style={{ maxWidth: 500 }}>
              Your parent account is registered with username{' '}
              <strong>{data?.parent?.username || user?.username || 'parent'}</strong>. Please ask your
              child&apos;s school administrator to link your account to your child&apos;s admission number.
            </p>
          </div>
        </Card>
      ) : (
        <>
          {/* ══ 1. COMPACT DASHBOARD OVERVIEW ══ */}
          {activeTab === 'dashboard' && child && (
            <>
              {/* Compact Welcome & Child Context Bar */}
              <div
                className="rounded-4 p-3 p-md-4 mb-4 text-white position-relative overflow-hidden"
                style={{
                  background: 'linear-gradient(135deg, #002583 0%, #0D3AA9 65%, #1947C2 100%)',
                  boxShadow: '0 8px 24px rgba(0, 37, 131, 0.16)',
                }}
              >
                <div className="d-flex flex-column flex-md-row align-items-start align-items-md-center justify-content-between gap-3">
                  <div>
                    <div className="d-flex flex-wrap align-items-center gap-2 mb-2">
                      <span
                        className="px-2.5 py-0.5 rounded-pill small fw-semibold"
                        style={{ background: 'rgba(255,255,255,0.16)', fontSize: '12px' }}
                      >
                        <i className="bi bi-buildings-fill me-1" />
                        {school?.name || child.school_name || 'SchoolStacks'}
                      </span>
                      <span
                        className="px-2.5 py-0.5 rounded-pill small fw-semibold"
                        style={{ background: 'rgba(255, 184, 0, 0.22)', color: '#FFD866', fontSize: '12px' }}
                      >
                        <i className="bi bi-calendar3 me-1" />
                        {child.active_term?.name || child.terms?.[0]?.name || 'Current Term'} (
                        {child.active_term?.academic_year || new Date().getFullYear()})
                      </span>
                    </div>
                    <h2 className="h4 fw-bold text-white mb-1">
                      Welcome back, {data?.parent?.first_name || user?.full_name || 'Parent'}
                    </h2>
                    <div className="small opacity-90">
                      Viewing <strong>{child.first_name} {child.last_name}</strong> &bull;{' '}
                      <span>{child.class_name}</span> &bull;{' '}
                      <span>Adm: {child.admission_no}</span>
                    </div>
                  </div>
                  <div className="d-flex flex-wrap gap-2">
                    {childFeeTotal > 0 && (
                      <Button
                        size="sm"
                        variant="accent"
                        icon="bi-credit-card-2-front"
                        onClick={() => setActiveTab('fees')}
                      >
                        Pay Fees (K{childFeeTotal.toFixed(0)})
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="outline"
                      icon="bi-award"
                      className="edu-parent-banner-btn"
                      onClick={() => setActiveTab('results')}
                    >
                      Report Cards
                    </Button>
                  </div>
                </div>
              </div>

              {/* Compact 4-Card Summary Grid (2x2 on mobile/tablet, 4x1 on desktop) */}
              <div className="row g-3 mb-4">
                <div className="col-6 col-xl-3">
                  <ModernStatCard
                    icon="bi-calendar2-check-fill"
                    label="Attendance"
                    value={`${childAttStats.rate ?? 100}%`}
                    variant="emerald"
                    trend={{
                      text: `${childAttStats.present}/${childAttStats.total} Days Present`,
                      positive: (childAttStats.rate ?? 100) >= 80,
                    }}
                    onClick={() => setActiveTab('attendance')}
                  />
                </div>
                <div className="col-6 col-xl-3">
                  <ModernStatCard
                    icon="bi-award-fill"
                    label="Academic Average"
                    value={childAvgMarks !== null ? `${childAvgMarks}%` : '—'}
                    variant="blue"
                    trend={{
                      text: `${childResults.length} Published Result${childResults.length === 1 ? '' : 's'}`,
                      positive: childAvgMarks === null || childAvgMarks >= 50,
                    }}
                    onClick={() => setActiveTab('results')}
                  />
                </div>
                <div className="col-6 col-xl-3">
                  <ModernStatCard
                    icon="bi-wallet2"
                    label="Fee Balance"
                    value={`K${childFeeTotal.toFixed(0)}`}
                    variant={childFeeTotal > 0 ? 'rose' : 'emerald'}
                    trend={{
                      text: childFeeTotal > 0 ? 'Balance Outstanding' : 'Fees Cleared',
                      positive: childFeeTotal <= 0,
                    }}
                    onClick={() => setActiveTab('fees')}
                  />
                </div>
                <div className="col-6 col-xl-3">
                  <ModernStatCard
                    icon="bi-journal-bookmark-fill"
                    label="Classroom Notes"
                    value={childNotes.length}
                    variant="purple"
                    trend={{
                      text: `${childAssignments.length} Active Assignment${childAssignments.length === 1 ? '' : 's'}`,
                      positive: true,
                    }}
                    onClick={() => setActiveTab('notes')}
                  />
                </div>
              </div>

              {/* Compact Overview Summary Panels (Top 3 items each + View Details) */}
              <div className="row g-3 mb-4">
                {/* Recent Assignments */}
                <div className="col-lg-6">
                  <Card
                    title="Recent Assignments"
                    subtitle={`Homework assigned to ${child.class_name}`}
                    actions={
                      <Button size="sm" variant="outline" onClick={() => setActiveTab('assignments')}>
                        View Details
                      </Button>
                    }
                  >
                    {childAssignments.length === 0 ? (
                      <div className="text-muted small py-3 text-center">No assignments posted yet.</div>
                    ) : (
                      <div className="d-flex flex-column gap-2">
                        {childAssignments.slice(0, 3).map((a: any) => {
                          const dl = getDeadlineStatus(a.deadline);
                          return (
                            <div
                              key={a.id}
                              className="p-2.5 rounded-3 border bg-light d-flex justify-content-between align-items-start gap-2"
                            >
                              <div className="min-w-0">
                                <div className="fw-semibold text-dark text-truncate">{a.title}</div>
                                <div className="small text-muted">
                                  {a.subject_name} &bull; {a.teacher_name || 'School Staff'}
                                </div>
                              </div>
                              <Badge variant={dl.variant}>{dl.statusText}</Badge>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </Card>
                </div>

                {/* Recent Classroom Notes */}
                <div className="col-lg-6">
                  <Card
                    title="Recent Classroom Notes"
                    subtitle="Latest lesson notes from subject teachers"
                    actions={
                      <Button size="sm" variant="outline" onClick={() => setActiveTab('notes')}>
                        View Details
                      </Button>
                    }
                  >
                    {childNotes.length === 0 ? (
                      <div className="text-muted small py-3 text-center">No classroom notes uploaded yet.</div>
                    ) : (
                      <div className="d-flex flex-column gap-2">
                        {childNotes.slice(0, 3).map((n: any) => (
                          <div
                            key={n.id}
                            className="p-2.5 rounded-3 border bg-light d-flex justify-content-between align-items-center gap-2"
                          >
                            <div className="min-w-0">
                              <div className="fw-semibold text-dark text-truncate">{n.title}</div>
                              <div className="small text-muted">
                                {n.subject_name} &bull; {n.teacher_name || 'School Staff'}
                              </div>
                            </div>
                            {n.has_attachment && (
                              <a
                                href={`/api/notes/${n.id}/download`}
                                className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none flex-shrink-0"
                              >
                                <i className="bi bi-download" />
                              </a>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </Card>
                </div>
              </div>

              <div className="row g-3">
                {/* Upcoming Examinations */}
                <div className="col-lg-4">
                  <Card
                    title="Upcoming Exams"
                    actions={
                      <Button size="sm" variant="outline" onClick={() => setActiveTab('exams')}>
                        View Details
                      </Button>
                    }
                  >
                    {childExams.length === 0 ? (
                      <div className="text-muted small py-3 text-center">No examinations scheduled.</div>
                    ) : (
                      <div className="d-flex flex-column gap-2">
                        {childExams.slice(0, 3).map((ex: any) => (
                          <div key={ex.id} className="p-2.5 rounded-3 border bg-light small">
                            <div className="fw-bold text-dark">{ex.name}</div>
                            <div className="text-muted">
                              {ex.start_date || ex.date || 'TBA'} {ex.venue ? `• ${ex.venue}` : ''}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </Card>
                </div>

                {/* Recent Announcements */}
                <div className="col-lg-4">
                  <Card
                    title="School Announcements"
                    actions={
                      <Button size="sm" variant="outline" onClick={() => setActiveTab('announcements')}>
                        View Details
                      </Button>
                    }
                  >
                    {announcements.length === 0 ? (
                      <div className="text-muted small py-3 text-center">No recent announcements.</div>
                    ) : (
                      <div className="d-flex flex-column gap-2">
                        {announcements.slice(0, 3).map((ann: any) => (
                          <div key={ann.id} className="p-2.5 rounded-3 border bg-light small">
                            <div className="fw-bold text-dark text-truncate">{ann.title}</div>
                            <div className="text-muted text-truncate">{ann.message}</div>
                          </div>
                        ))}
                      </div>
                    )}
                  </Card>
                </div>

                {/* Important Notifications */}
                <div className="col-lg-4">
                  <Card
                    title="Notifications"
                    actions={
                      <Button size="sm" variant="outline" onClick={() => setActiveTab('notifications')}>
                        View Details
                      </Button>
                    }
                  >
                    {notifications.length === 0 ? (
                      <div className="text-muted small py-3 text-center">You&apos;re all caught up.</div>
                    ) : (
                      <div className="d-flex flex-column gap-2">
                        {notifications.slice(0, 3).map((n) => {
                          const meta = getNotificationVisualMeta(n.type, n.category);
                          const isOpening = openingNotifId === n.id;
                          return (
                            <button
                              key={n.id}
                              type="button"
                              disabled={openingNotifId !== null}
                              onClick={() => handleParentNotificationClick(n)}
                              className="p-2.5 rounded-3 border small text-start w-100 d-flex align-items-center justify-content-between gap-2"
                              style={{
                                background: n.is_read ? '#F8FAFC' : 'rgba(255, 184, 0, 0.12)',
                                borderColor: n.is_read ? '#E5E8EF' : 'rgba(255, 184, 0, 0.55)',
                                cursor: openingNotifId !== null ? 'wait' : 'pointer',
                                fontFamily: 'Inter, sans-serif',
                              }}
                            >
                              <div className="min-w-0">
                                <div className="d-flex align-items-center gap-1.5 mb-0.5">
                                  <i className={`bi ${meta.icon}`} style={{ color: '#002583', fontSize: 12 }} />
                                  <span style={{ fontSize: 11, fontWeight: 600, color: '#002583' }}>
                                    {meta.label}
                                  </span>
                                </div>
                                <div className={n.is_read ? 'text-dark' : 'fw-semibold text-dark'}>
                                  {n.message}
                                </div>
                              </div>
                              <span className="flex-shrink-0 text-muted">
                                {isOpening ? (
                                  <Badge variant="blue">...</Badge>
                                ) : (
                                  <i className="bi bi-chevron-right" />
                                )}
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </Card>
                </div>
              </div>
            </>
          )}

          {/* ══ 2. MY CHILDREN ══ */}
          {activeTab === 'children' && (
            <div className="row g-3">
              {children.map((c: any) => {
                const isSelected = c.id === child?.id;
                const bal = (c.fee_balances || []).reduce(
                  (acc: number, b: any) => acc + Number(b.balance || 0),
                  0
                );
                return (
                  <div key={c.id} className="col-md-6 col-xl-4">
                    <div
                      className="edu-card p-4 h-100 d-flex flex-column justify-content-between"
                      style={{
                        border: isSelected ? '2px solid var(--color-strong-blue)' : '1px solid var(--color-border)',
                      }}
                    >
                      <div>
                        <div className="d-flex justify-content-between align-items-start mb-3">
                          <div>
                            <h5 className="fw-bold mb-0" style={{ color: 'var(--color-strong-blue)' }}>
                              {c.first_name} {c.last_name}
                            </h5>
                            <div className="small text-muted">
                              {c.class_name} &bull; Adm: {c.admission_no}
                            </div>
                          </div>
                          {isSelected && <Badge variant="blue">Active</Badge>}
                        </div>
                        <div className="row g-2 text-center mb-3">
                          <div className="col-4">
                            <div className="p-2 rounded bg-light">
                              <div className="fw-bold text-success">{c.attendance_stats?.rate ?? 100}%</div>
                              <div className="text-muted" style={{ fontSize: '11px' }}>Attendance</div>
                            </div>
                          </div>
                          <div className="col-4">
                            <div className="p-2 rounded bg-light">
                              <div className="fw-bold text-primary">{(c.results || []).length}</div>
                              <div className="text-muted" style={{ fontSize: '11px' }}>Results</div>
                            </div>
                          </div>
                          <div className="col-4">
                            <div className="p-2 rounded bg-light">
                              <div className={`fw-bold ${bal > 0 ? 'text-danger' : 'text-success'}`}>
                                K{bal.toFixed(0)}
                              </div>
                              <div className="text-muted" style={{ fontSize: '11px' }}>Balance</div>
                            </div>
                          </div>
                        </div>
                      </div>
                      <Button
                        size="sm"
                        variant={isSelected ? 'primary' : 'outline'}
                        className="w-100"
                        onClick={() => {
                          setSelectedChildId(c.id);
                          setActiveTab('dashboard');
                        }}
                      >
                        {isSelected ? 'Viewing Dashboard' : 'Switch to This Child'}
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* ══ 3. ATTENDANCE HISTORY ══ */}
          {activeTab === 'attendance' && child && (
            <>
              <div className="row g-3 mb-4">
                <div className="col-6 col-xl-3">
                  <StatCard icon="bi-pie-chart-fill" label="Attendance Rate" value={`${childAttStats.rate ?? 100}%`} variant="blue" />
                </div>
                <div className="col-6 col-xl-3">
                  <StatCard icon="bi-check-circle-fill" label="Days Present" value={childAttStats.present || 0} variant="blue" />
                </div>
                <div className="col-6 col-xl-3">
                  <StatCard icon="bi-x-circle-fill" label="Days Absent" value={childAttStats.absent || 0} variant="mustard" />
                </div>
                <div className="col-6 col-xl-3">
                  <StatCard icon="bi-calendar-check" label="Total Days" value={childAttStats.total || 0} />
                </div>
              </div>
              <div className="row g-4">
                <div className="col-lg-4">
                  <Card title="Attendance Breakdown">
                    <DonutChart
                      data={[
                        { label: 'Present', value: childAttendance.filter((a: any) => a.status === 'Present').length, color: '#10B981' },
                        { label: 'Late', value: childAttendance.filter((a: any) => a.status === 'Late').length, color: '#F59E0B' },
                        { label: 'Absent', value: childAttendance.filter((a: any) => a.status === 'Absent').length, color: '#EF4444' },
                        { label: 'Excused/Sick', value: childAttendance.filter((a: any) => a.status === 'Excused' || a.status === 'Sick').length, color: '#3B82F6' },
                      ]}
                      centerValue={`${childAttStats.rate ?? 100}%`}
                      centerLabel="Attendance"
                      unit="%"
                    />
                  </Card>
                </div>
                <div className="col-lg-8">
                  <Card title={`Attendance Log — ${child.first_name} ${child.last_name}`}>
                    <DataTable
                      rows={childAttendance}
                      resetKey={selectedChildId ?? ''}
                      columns={[
                        { header: 'Date', render: (a) => <span className="fw-semibold">{a.date}</span> },
                        {
                          header: 'Status',
                          render: (a) => (
                            <Badge
                              variant={
                                a.status === 'Present'
                                  ? 'success'
                                  : a.status === 'Absent'
                                  ? 'danger'
                                  : a.status === 'Excused'
                                  ? 'blue'
                                  : 'mustard'
                              }
                            >
                              {a.status}
                            </Badge>
                          ),
                        },
                        { header: 'Remarks', render: (a) => a.remarks || '—' },
                      ]}
                    />
                  </Card>
                </div>
              </div>
            </>
          )}

          {/* ══ 4. RESULTS & REPORT CARDS ══ */}
          {activeTab === 'results' && child && (
            <Card
              title={`Academic Results — ${child.first_name} ${child.last_name}`}
              subtitle="Published examination marks and official term report card"
              actions={
                (child.terms?.length > 0 || child.fee_balances?.length > 0) ? (
                  <div className="d-flex flex-wrap align-items-center gap-2">
                    <select
                      className="edu-select py-1"
                      style={{ width: 'auto' }}
                      value={
                        selectedReportTerm ||
                        (child.terms?.[0]?.id
                          ? String(child.terms[0].id)
                          : child.fee_balances?.[0]?.term_id
                          ? String(child.fee_balances[0].term_id)
                          : '')
                      }
                      onChange={(e) => setSelectedReportTerm(e.target.value)}
                    >
                      {(child.terms?.length > 0 ? child.terms : child.fee_balances || []).map((t: any) => (
                        <option key={t.id || t.term_id} value={t.id || t.term_id}>
                          {t.name || t.term_name}
                        </option>
                      ))}
                    </select>
                    <a
                      href={`/student/report-card/${child.id}/${
                        selectedReportTerm || child.terms?.[0]?.id || child.fee_balances?.[0]?.term_id
                      }?download=1`}
                      className="edu-btn edu-btn-accent edu-btn-sm text-decoration-none"
                    >
                      <i className="bi bi-download me-1" /> Download
                    </a>
                    <a
                      href={`/student/report-card/${child.id}/${
                        selectedReportTerm || child.terms?.[0]?.id || child.fee_balances?.[0]?.term_id
                      }?print=1`}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                    >
                      <i className="bi bi-printer me-1" /> Print
                    </a>
                  </div>
                ) : undefined
              }
            >
              <DataTable
                rows={childResults}
                resetKey={selectedChildId ?? ''}
                columns={[
                  { header: 'Subject', render: (r) => <span className="fw-bold">{r.subject}</span> },
                  { header: 'Exam', render: (r) => r.exam },
                  { header: 'Score', render: (r) => <span className="fw-bold">{r.marks}%</span> },
                  {
                    header: 'ECZ Grade',
                    render: (r) => (
                      <Badge variant={r.marks >= 40 ? 'success' : 'danger'}>{r.grade}</Badge>
                    ),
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

          {/* ══ 5. EXAMINATION SCHEDULE ══ */}
          {activeTab === 'exams' && child && (
            <Card
              title={`Examination Schedule — ${child.class_name}`}
              subtitle="Scheduled assessments and examination dates"
            >
              <DataTable
                rows={childExams}
                resetKey={selectedChildId ?? ''}
                columns={[
                  { header: 'Examination', render: (ex) => <span className="fw-bold">{ex.name}</span> },
                  { header: 'Term', render: (ex) => ex.term_name },
                  {
                    header: 'Date',
                    render: (ex) =>
                      ex.start_date && ex.end_date && ex.start_date !== ex.end_date
                        ? `${ex.start_date} to ${ex.end_date}`
                        : ex.start_date || ex.date || 'TBA',
                  },
                  {
                    header: 'Time',
                    render: (ex) =>
                      ex.start_time ? `${ex.start_time}${ex.end_time ? ` - ${ex.end_time}` : ''}` : '—',
                  },
                  { header: 'Venue', render: (ex) => ex.venue || 'Main Hall' },
                ]}
              />
            </Card>
          )}

          {/* ══ 6. CHILD TIMETABLE ══ */}
          {activeTab === 'timetable' && child && (
            <Card title={`Weekly Timetable — ${child.class_name}`}>
              {childTimetable.length === 0 ? (
                <div className="text-center py-4 text-muted small">
                  No timetable slots published for {child.class_name} yet.
                </div>
              ) : (
                <div className="d-flex flex-column gap-3">
                  {['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'].map((day) => {
                    const slots = childTimetable.filter(
                      (t: any) => (t.day || '').toLowerCase() === day.toLowerCase()
                    );
                    return (
                      <div key={day} className="border rounded-3 p-3 bg-light">
                        <div className="d-flex justify-content-between align-items-center mb-2">
                          <h6 className="fw-bold text-primary mb-0">{day}</h6>
                          <Badge variant={slots.length > 0 ? 'blue' : 'neutral'}>
                            {slots.length} Lesson{slots.length === 1 ? '' : 's'}
                          </Badge>
                        </div>
                        {slots.length === 0 ? (
                          <div className="text-muted small fst-italic">No lessons scheduled.</div>
                        ) : (
                          <div className="row g-2">
                            {slots.map((s: any) => (
                              <div key={s.id} className="col-md-6 col-lg-4">
                                <div className="p-2.5 rounded-3 bg-white border shadow-sm">
                                  <div className="small fw-bold text-primary">
                                    {s.start_time} - {s.end_time}
                                  </div>
                                  <div className="fw-semibold text-dark">{s.subject_name}</div>
                                  <div className="small text-muted">{s.room || 'Main Classroom'}</div>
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

          {/* ══ 7. HOMEWORK & ASSIGNMENTS (Read-Only Parent Visibility) ══ */}
          {activeTab === 'assignments' && child && (
            <Card
              title={`Homework & Assignments — ${child.first_name} ${child.last_name}`}
              subtitle={`Read-only assignment tracking, submission status, grades, and teacher feedback for ${child.class_name}`}
            >
              <DataTable
                rows={childAssignments}
                resetKey={selectedChildId ?? ''}
                columns={[
                  {
                    header: 'Assignment',
                    render: (a) => (
                      <div>
                        <div className="fw-bold text-dark">{a.title}</div>
                        {a.description && <div className="small text-muted">{a.description}</div>}
                        <div className="small text-secondary mt-1">
                          <i className="bi bi-person me-1" />
                          {a.teacher_name || 'School Staff'}
                        </div>
                      </div>
                    ),
                  },
                  { header: 'Subject', render: (a) => <Badge variant="blue">{a.subject_name}</Badge> },
                  {
                    header: 'Deadline',
                    render: (a) => {
                      const dl = getDeadlineStatus(a.deadline);
                      return <Badge variant={dl.variant}>{dl.label}</Badge>;
                    },
                  },
                  {
                    header: 'Submission Status',
                    render: (a) => {
                      const st = (a.submission_status || 'not_submitted').toLowerCase();
                      return (
                        <div className="d-flex flex-column gap-1">
                          <div className="d-flex align-items-center gap-1 flex-wrap">
                            <Badge
                              variant={
                                st === 'graded'
                                  ? 'success'
                                  : st === 'returned'
                                  ? 'danger'
                                  : st === 'submitted'
                                  ? 'blue'
                                  : a.category === 'overdue'
                                  ? 'danger'
                                  : 'mustard'
                              }
                            >
                              {st === 'not_submitted'
                                ? a.category === 'overdue'
                                  ? 'Missing / Overdue'
                                  : 'Pending'
                                : st === 'returned'
                                ? 'Returned'
                                : st}
                            </Badge>
                            {a.is_late && <Badge variant="danger">Late</Badge>}
                          </div>
                          {a.submitted_at && (
                            <span className="text-muted" style={{ fontSize: '0.72rem' }}>
                              {new Date(a.submitted_at).toLocaleDateString()}
                            </span>
                          )}
                        </div>
                      );
                    },
                  },
                  {
                    header: 'Grade & Feedback',
                    render: (a) => (
                      <div className="small">
                        {a.marks !== null && a.marks !== undefined ? (
                          <div className="fw-bold text-success">
                            {a.marks}/{a.max_marks || 100}
                            {a.grade ? ` (${a.grade})` : ''}
                          </div>
                        ) : (
                          <span className="text-muted">Not graded yet</span>
                        )}
                        {a.feedback && (
                          <div className="text-dark mt-1">
                            <i className="bi bi-chat-square-text me-1 text-primary" />
                            {a.feedback}
                          </div>
                        )}
                      </div>
                    ),
                  },
                  {
                    header: 'Files',
                    render: (a) => (
                      <div className="d-flex flex-column gap-1">
                        {a.has_attachment && (
                          <a
                            href={`/api/assignments/${a.id}/attachment`}
                            className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                          >
                            <i className="bi bi-paperclip me-1" /> Brief
                          </a>
                        )}
                        {a.latest_submission?.attachments?.length > 0 && (
                          <a
                            href={a.latest_submission.attachments[0].download_url}
                            className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                          >
                            <i className="bi bi-file-earmark-check me-1" /> Submission
                          </a>
                        )}
                        {!a.has_attachment && !(a.latest_submission?.attachments?.length > 0) && (
                          <span className="text-muted small">—</span>
                        )}
                      </div>
                    ),
                  },
                ]}
              />
            </Card>
          )}

          {/* ══ 8. CLASSROOM NOTES ══ */}
          {activeTab === 'notes' && child && (
            <Card
              title={`Classroom Notes — ${child.first_name} ${child.last_name}`}
              subtitle={`Published lesson notes for ${child.class_name}`}
              actions={
                <input
                  type="search"
                  className="edu-input py-1"
                  style={{ minWidth: 210 }}
                  placeholder="Search by title, subject, or teacher..."
                  value={notesSearch}
                  onChange={(e) => setNotesSearch(e.target.value)}
                />
              }
            >
              {filteredNotes.length === 0 ? (
                <div className="text-center py-5 text-muted">
                  <i className="bi bi-journal-bookmark fs-1 d-block mb-2 opacity-50" />
                  <div className="fw-semibold">No Classroom Notes Found</div>
                  <div className="small">
                    {notesSearch
                      ? 'No notes match your search.'
                      : `Teachers have not uploaded classroom notes for ${child.class_name} yet.`}
                  </div>
                </div>
              ) : (
                <DataTable
                  rows={filteredNotes}
                  resetKey={`${selectedChildId ?? ''}|${notesSearch}`}
                  columns={[
                    {
                      header: 'Title & Topic',
                      render: (n) => (
                        <div>
                          <div className="fw-bold text-dark">{n.title}</div>
                          {n.topic && <div className="small text-primary">Topic: {n.topic}</div>}
                          {n.description && <div className="small text-muted">{n.description}</div>}
                        </div>
                      ),
                    },
                    { header: 'Teacher', render: (n) => n.teacher_name || 'School Staff' },
                    { header: 'Subject', render: (n) => <Badge variant="blue">{n.subject_name}</Badge> },
                    { header: 'Class', render: (n) => n.class_name || child.class_name },
                    {
                      header: 'Upload Date',
                      render: (n) =>
                        n.publication_date
                          ? new Date(n.publication_date).toLocaleDateString('en-GB', {
                              day: 'numeric',
                              month: 'short',
                              year: 'numeric',
                            })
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

          {/* ══ 9. STUDY MATERIALS ══ */}
          {activeTab === 'materials' && child && (
            <Card
              title={`Study Materials — ${child.class_name}`}
              subtitle="Reference materials shared by teachers"
            >
              <DataTable
                rows={childMaterials}
                resetKey={selectedChildId ?? ''}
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
                  { header: 'Teacher', render: (m) => m.teacher_name || 'School Staff' },
                  { header: 'Subject', render: (m) => <Badge variant="blue">{m.subject_name}</Badge> },
                  { header: 'Class', render: (m) => m.class_name || child.class_name },
                  { header: 'Deadline', render: () => <Badge variant="neutral">No deadline</Badge> },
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

          {/* ══ 10. FEES & PAYMENTS ══ */}
          {activeTab === 'fees' && child && (
            <div className="row g-4">
              <div className="col-lg-6">
                <Card
                  title={`Fee Breakdown & Balances — ${child.first_name} ${child.last_name}`}
                  subtitle="Itemized school fee categories and total payable per term"
                >
                  {(child.fee_balances || []).length === 0 ? (
                    <div className="text-muted small py-3 text-center">No fee statements available yet.</div>
                  ) : (
                    <div className="d-flex flex-column gap-3">
                      {(child.fee_balances || []).map((b: any) => (
                        <div key={b.term_id} className="border rounded-3 p-3 bg-light">
                          <div className="d-flex justify-content-between align-items-center mb-2">
                            <span className="fw-bold text-dark">{b.term_name}</span>
                            {b.balance > 0 ? (
                              <Button
                                size="sm"
                                variant="accent"
                                onClick={() => {
                                  setCheckoutItem({
                                    studentId: child.id,
                                    studentName: `${child.first_name} ${child.last_name}`,
                                    termId: b.term_id,
                                    termName: b.term_name,
                                    balance: b.balance,
                                  });
                                  setPayAmount(String(b.balance));
                                }}
                              >
                                Pay Now
                              </Button>
                            ) : (
                              <Badge variant="success">Cleared</Badge>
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
                <Card title="Payment History & Receipts">
                  <DataTable
                    rows={childPayments}
                    resetKey={selectedChildId ?? ''}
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
                            <Link to={`/admin/receipt/${p.id}`} className="edu-btn edu-btn-outline edu-btn-sm">
                              {p.reference || 'Receipt'}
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

          {/* ══ 11. SCHOOL ANNOUNCEMENTS ══ */}
          {activeTab === 'announcements' && (
            <Card title="School Announcements" subtitle="Official notices from school administration">
              <DataTable
                rows={announcements}
                columns={[
                  {
                    header: 'Announcement',
                    render: (a) => (
                      <div>
                        <div className="fw-bold text-dark">{a.title}</div>
                        <div className="small text-muted">{a.message}</div>
                      </div>
                    ),
                  },
                  {
                    header: 'Date',
                    render: (a) =>
                      a.created_at ? new Date(a.created_at).toLocaleDateString('en-GB') : '—',
                  },
                ]}
              />
            </Card>
          )}

          {/* ══ 12. NOTIFICATIONS ══ */}
          {activeTab === 'notifications' && (
            <Card title="Notifications" subtitle="Click any notification to mark it read and open its destination">
              {notifError && (
                <div className="alert alert-danger py-2 px-3 small mb-3 d-flex justify-content-between align-items-center">
                  <span>{notifError}</span>
                  <button
                    type="button"
                    className="btn-close btn-close-sm"
                    aria-label="Dismiss"
                    onClick={() => setNotifError(null)}
                  />
                </div>
              )}
              {loadingNotifs ? (
                <LoadingState message="Loading notifications..." />
              ) : notifications.length === 0 ? (
                <div className="text-center py-4 text-muted small">You have no notifications yet.</div>
              ) : (
                <div className="d-flex flex-column gap-2">
                  {notifications.map((n) => {
                    const meta = getNotificationVisualMeta(n.type, n.category);
                    const isOpening = openingNotifId === n.id;
                    return (
                      <button
                        key={n.id}
                        type="button"
                        disabled={openingNotifId !== null}
                        onClick={() => handleParentNotificationClick(n)}
                        className="p-3 rounded-3 border d-flex justify-content-between align-items-start gap-3 text-start w-100"
                        style={{
                          background: n.is_read ? '#F8FAFC' : 'rgba(255, 184, 0, 0.12)',
                          borderColor: n.is_read ? '#E5E8EF' : 'rgba(255, 184, 0, 0.55)',
                          cursor: openingNotifId !== null ? 'wait' : 'pointer',
                          opacity: openingNotifId !== null && !isOpening ? 0.65 : 1,
                          fontFamily: 'Inter, sans-serif',
                        }}
                      >
                        <div className="d-flex align-items-start gap-2.5 flex-grow-1 min-w-0">
                          <span
                            className="d-inline-flex align-items-center justify-content-center rounded-circle flex-shrink-0 mt-0.5"
                            style={{
                              width: 30,
                              height: 30,
                              background: n.is_read ? '#E5E8EF' : '#002583',
                              color: n.is_read ? '#002583' : '#FFB800',
                            }}
                          >
                            <i className={`bi ${meta.icon}`} style={{ fontSize: 13 }} />
                          </span>
                          <div className="min-w-0">
                            <div className="d-flex align-items-center gap-2 mb-0.5">
                              <span
                                className="fw-semibold"
                                style={{ fontSize: 11, color: '#002583', textTransform: 'uppercase' }}
                              >
                                {meta.label}
                              </span>
                              {!n.is_read && (
                                <span
                                  className="rounded-circle d-inline-block"
                                  style={{ width: 7, height: 7, background: '#FFB800' }}
                                  aria-label="Unread"
                                />
                              )}
                            </div>
                            <div className={n.is_read ? 'small text-dark' : 'fw-semibold small text-dark'}>
                              {n.message}
                            </div>
                            <div className="text-muted mt-1" style={{ fontSize: '12px' }}>
                              {n.created_at ? new Date(n.created_at).toLocaleString() : ''}
                            </div>
                          </div>
                        </div>
                        <div className="d-flex align-items-center gap-2 flex-shrink-0 align-self-center">
                          {isOpening ? (
                            <Badge variant="blue">Opening...</Badge>
                          ) : n.is_read ? (
                            <Badge variant="neutral">Read</Badge>
                          ) : (
                            <Badge variant="mustard">New</Badge>
                          )}
                          <i className="bi bi-chevron-right text-muted" aria-hidden="true" />
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </Card>
          )}

          {/* ══ 12b. ACADEMIC CALENDAR ══ */}
          {activeTab === 'calendar' && (
            <AcademicCalendarPanel
              title="Academic Calendar"
              subtitle="School dates, examinations, and assignment deadlines for your linked children (read-only)"
            />
          )}

          {/* ══ 12c. BOARDING ACCOMMODATION (READ-ONLY) ══ */}
          {isBoardingEnabled && activeTab === 'boarding' && (
            <ParentBoardingPanel />
          )}

          {/* ══ 12d. LIBRARY BOOKS (LINKED CHILDREN ONLY) ══ */}
          {activeTab === 'library' && (
            <ParentLibraryPanel />
          )}

          {/* ══ 13. PROFILE & SETTINGS ══ */}
          {activeTab === 'profile' && (
            <div className="d-flex flex-column gap-3">
              <UnifiedProfilePanel readOnly onProfileSaved={loadOverview} />
              <div className="d-flex justify-content-end">
                <Button variant="outline" icon="bi-shield-lock" onClick={() => navigate('/change-password')}>
                  Change Account Password
                </Button>
              </div>
            </div>
          )}
        </>
      )}

      {/* Fee Checkout Modal */}
      <Modal
        open={Boolean(checkoutItem)}
        title={`Pay Fees — ${checkoutItem?.studentName || ''} (${checkoutItem?.termName || ''})`}
        onClose={() => setCheckoutItem(null)}
      >
        <form onSubmit={handleCheckout}>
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
            <Button type="button" variant="outline" onClick={() => setCheckoutItem(null)}>
              Cancel
            </Button>
            <Button type="submit" variant="accent" disabled={submitting}>
              {submitting ? 'Initiating...' : 'Proceed to Secure Payment'}
            </Button>
          </div>
        </form>
      </Modal>
    </AppLayout>
  );
};
