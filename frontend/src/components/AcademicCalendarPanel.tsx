import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { apiFetch } from '../services/api';
import { Badge, Button, Card, FormField, Modal } from './ui';

type ViewMode = 'month' | 'week' | 'agenda';

interface CalendarItem {
  id: string;
  raw_id: number;
  source: 'calendar_event' | 'term' | 'exam' | 'assignment';
  title: string;
  description: string;
  category: string;
  start: string;
  end: string;
  all_day: boolean;
  location: string;
  audience: string;
  class_id: number | null;
  class_name: string;
  reminder_hours_before: number;
  editable: boolean;
  meta?: Record<string, any>;
}

const CATEGORY_META: Record<string, { label: string; color: string; bg: string; badge: 'blue' | 'mustard' | 'success' | 'danger' | 'neutral' }> = {
  event: { label: 'Event', color: '#002583', bg: '#E8EEFF', badge: 'blue' },
  holiday: { label: 'Holiday', color: '#166534', bg: '#DCFCE7', badge: 'success' },
  academic: { label: 'Academic', color: '#0369A1', bg: '#E0F2FE', badge: 'blue' },
  term: { label: 'Term', color: '#6D28D9', bg: '#EDE9FE', badge: 'neutral' },
  exam: { label: 'Exam', color: '#B91C1C', bg: '#FEE2E2', badge: 'danger' },
  assignment: { label: 'Assignment', color: '#92400E', bg: '#FEF3C7', badge: 'mustard' },
  meeting: { label: 'Meeting', color: '#334155', bg: '#F1F5F9', badge: 'neutral' },
  sports: { label: 'Sports', color: '#0F766E', bg: '#CCFBF1', badge: 'success' },
  other: { label: 'Other', color: '#475569', bg: '#F1F5F9', badge: 'neutral' },
};

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function toDateKey(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function parseItemDate(iso?: string): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

function itemOccursOnDay(item: CalendarItem, dayKey: string): boolean {
  const sKey = (item.start || '').slice(0, 10);
  const eKey = (item.end || item.start || '').slice(0, 10);
  if (!sKey) return false;
  return dayKey >= sKey && dayKey <= eKey;
}

export const AcademicCalendarPanel: React.FC<{
  title?: string;
  subtitle?: string;
}> = ({
  title = 'Academic Calendar & Reminders',
  subtitle = 'School terms, holidays, examinations, events, and assignment deadlines',
}) => {
  const [viewMode, setViewMode] = useState<ViewMode>('month');
  const [cursorDate, setCursorDate] = useState<Date>(() => new Date());
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [selectedChildId, setSelectedChildId] = useState<string>('');
  const [search, setSearch] = useState('');

  const [events, setEvents] = useState<CalendarItem[]>([]);
  const [classes, setClasses] = useState<Array<{ id: number; name: string }>>([]);
  const [children, setChildren] = useState<Array<{ id: number; name: string; class_name: string }>>([]);
  const [permissions, setPermissions] = useState({
    can_create: false,
    can_create_schoolwide: false,
    can_process_reminders: false,
  });

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [processingReminders, setProcessingReminders] = useState(false);

  // Modals
  const [selectedEvent, setSelectedEvent] = useState<CalendarItem | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [saving, setSaving] = useState(false);

  const emptyForm = {
    title: '',
    description: '',
    category: 'event',
    start_date: toDateKey(new Date()),
    start_time: '08:00',
    end_date: toDateKey(new Date()),
    end_time: '09:00',
    all_day: false,
    location: '',
    audience: 'all',
    class_id: '',
    reminder_hours_before: '24',
  };
  const [form, setForm] = useState(emptyForm);

  const loadFeed = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const qs = new URLSearchParams();
      if (selectedChildId) qs.set('child_id', selectedChildId);
      const url = `/api/calendar/events${qs.toString() ? `?${qs.toString()}` : ''}`;
      const res = await apiFetch<{
        events: CalendarItem[];
        classes: Array<{ id: number; name: string }>;
        children?: Array<{ id: number; name: string; class_name: string }>;
        permissions: {
          can_create: boolean;
          can_create_schoolwide: boolean;
          can_process_reminders: boolean;
        };
      }>(url);
      setEvents(res.events || []);
      setClasses(res.classes || []);
      setChildren(res.children || []);
      setPermissions(
        res.permissions || {
          can_create: false,
          can_create_schoolwide: false,
          can_process_reminders: false,
        }
      );
    } catch (err: any) {
      setError(err?.message || 'Unable to load academic calendar.');
    } finally {
      setLoading(false);
    }
  }, [selectedChildId]);

  useEffect(() => {
    loadFeed();
  }, [loadFeed]);

  const filteredEvents = useMemo(() => {
    const q = search.trim().toLowerCase();
    return events.filter((ev) => {
      if (categoryFilter !== 'all' && ev.category !== categoryFilter) return false;
      if (!q) return true;
      return (
        ev.title.toLowerCase().includes(q) ||
        (ev.description || '').toLowerCase().includes(q) ||
        (ev.location || '').toLowerCase().includes(q) ||
        (ev.class_name || '').toLowerCase().includes(q)
      );
    });
  }, [events, categoryFilter, search]);

  // Month grid cells (6 rows x 7 cols)
  const monthDays = useMemo(() => {
    const year = cursorDate.getFullYear();
    const month = cursorDate.getMonth();
    const first = new Date(year, month, 1);
    const startOffset = first.getDay();
    const gridStart = new Date(year, month, 1 - startOffset);
    return Array.from({ length: 42 }, (_, idx) => {
      const d = new Date(gridStart);
      d.setDate(gridStart.getDate() + idx);
      return {
        date: d,
        key: toDateKey(d),
        inMonth: d.getMonth() === month,
      };
    });
  }, [cursorDate]);

  // Week view days (Sun -> Sat containing cursorDate)
  const weekDays = useMemo(() => {
    const start = new Date(cursorDate);
    start.setDate(cursorDate.getDate() - cursorDate.getDay());
    return Array.from({ length: 7 }, (_, idx) => {
      const d = new Date(start);
      d.setDate(start.getDate() + idx);
      return { date: d, key: toDateKey(d) };
    });
  }, [cursorDate]);

  const todayKey = toDateKey(new Date());

  const stepCalendar = (dir: -1 | 1) => {
    setCursorDate((prev) => {
      const next = new Date(prev);
      if (viewMode === 'week') {
        next.setDate(prev.getDate() + dir * 7);
      } else {
        next.setMonth(prev.getMonth() + dir);
      }
      return next;
    });
  };

  const openCreateModal = (prefillDateKey?: string) => {
    const dKey = prefillDateKey || toDateKey(new Date());
    setEditingId(null);
    setForm({
      ...emptyForm,
      start_date: dKey,
      end_date: dKey,
      audience: permissions.can_create_schoolwide ? 'all' : 'class',
      class_id: !permissions.can_create_schoolwide && classes[0] ? String(classes[0].id) : '',
    });
    setEditorOpen(true);
  };

  const openEditModal = (ev: CalendarItem) => {
    const sDate = (ev.start || '').slice(0, 10) || toDateKey(new Date());
    const sTime = (ev.start || '').length >= 16 ? ev.start.slice(11, 16) : '08:00';
    const eDate = (ev.end || ev.start || '').slice(0, 10) || sDate;
    const eTime = (ev.end || '').length >= 16 ? ev.end.slice(11, 16) : '09:00';
    setEditingId(ev.raw_id);
    setForm({
      title: ev.title,
      description: ev.description || '',
      category: ev.category || 'event',
      start_date: sDate,
      start_time: sTime,
      end_date: eDate,
      end_time: eTime,
      all_day: Boolean(ev.all_day),
      location: ev.location || '',
      audience: ev.audience || 'all',
      class_id: ev.class_id ? String(ev.class_id) : '',
      reminder_hours_before: String(ev.reminder_hours_before ?? 24),
    });
    setSelectedEvent(null);
    setEditorOpen(true);
  };

  const handleSaveEvent = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const startIso = form.all_day ? form.start_date : `${form.start_date}T${form.start_time || '08:00'}:00`;
      const endIso = form.all_day ? form.end_date : `${form.end_date}T${form.end_time || '09:00'}:00`;
      const payload = {
        title: form.title,
        description: form.description,
        category: form.category,
        start_datetime: startIso,
        end_datetime: endIso,
        all_day: form.all_day,
        location: form.location,
        audience: form.audience,
        class_id: form.audience === 'class' ? form.class_id : null,
        reminder_hours_before: Number(form.reminder_hours_before || 0),
      };
      const path = editingId ? `/api/calendar/events/${editingId}` : '/api/calendar/events';
      const method = editingId ? 'PUT' : 'POST';
      const res = await apiFetch<{ message: string }>(path, {
        method,
        body: JSON.stringify(payload),
      });
      setNotice(res.message || 'Calendar event saved.');
      setEditorOpen(false);
      await loadFeed();
    } catch (err: any) {
      setError(err?.message || 'Failed to save calendar event.');
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteEvent = async (ev: CalendarItem) => {
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<{ message: string }>(`/api/calendar/events/${ev.raw_id}`, {
        method: 'DELETE',
      });
      setNotice(res.message || 'Calendar event deleted.');
      setSelectedEvent(null);
      await loadFeed();
    } catch (err: any) {
      setError(err?.message || 'Failed to delete calendar event.');
    }
  };

  const handleProcessReminders = async () => {
    setProcessingReminders(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<{
        event_reminders_created: number;
        exam_reminders_created: number;
        assignment_students_notified: number;
      }>('/api/calendar/reminders/process', { method: 'POST', body: JSON.stringify({}) });
      const total =
        (res.event_reminders_created || 0) +
        (res.exam_reminders_created || 0) +
        (res.assignment_students_notified || 0);
      setNotice(
        total > 0
          ? `Reminders sent: ${res.event_reminders_created} event, ${res.exam_reminders_created} exam, and ${res.assignment_students_notified} assignment reminder(s).`
          : 'All upcoming reminders are already up to date.'
      );
    } catch (err: any) {
      setError(err?.message || 'Unable to process reminders right now.');
    } finally {
      setProcessingReminders(false);
    }
  };

  const headerPeriodLabel = useMemo(() => {
    if (viewMode === 'week') {
      const first = weekDays[0].date;
      const last = weekDays[6].date;
      return `${first.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })} – ${last.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })}`;
    }
    return cursorDate.toLocaleDateString('en-GB', { month: 'long', year: 'numeric' });
  }, [viewMode, cursorDate, weekDays]);

  return (
    <div className="d-flex flex-column gap-3">
      {error && (
        <div className="alert alert-danger py-2 px-3 small mb-0 d-flex justify-content-between align-items-center" role="alert">
          <span><i className="bi bi-exclamation-triangle-fill me-2" />{error}</span>
          <button type="button" className="btn-close btn-sm" aria-label="Dismiss" onClick={() => setError(null)} />
        </div>
      )}
      {notice && (
        <div className="alert alert-success py-2 px-3 small mb-0 d-flex justify-content-between align-items-center" role="status">
          <span><i className="bi bi-check-circle-fill me-2" />{notice}</span>
          <button type="button" className="btn-close btn-sm" aria-label="Dismiss" onClick={() => setNotice(null)} />
        </div>
      )}

      <Card
        title={title}
        subtitle={subtitle}
        actions={
          <div className="d-flex flex-wrap gap-2 align-items-center">
            {children.length > 1 && (
              <select
                className="edu-select py-1"
                style={{ width: 'auto', minWidth: 160 }}
                aria-label="Filter calendar by child"
                value={selectedChildId}
                onChange={(e) => setSelectedChildId(e.target.value)}
              >
                <option value="">All Linked Children</option>
                {children.map((ch) => (
                  <option key={ch.id} value={ch.id}>
                    {ch.name} ({ch.class_name})
                  </option>
                ))}
              </select>
            )}
            {permissions.can_process_reminders && (
              <Button
                size="sm"
                variant="outline"
                icon="bi-bell-fill"
                disabled={processingReminders}
                onClick={handleProcessReminders}
              >
                {processingReminders ? 'Sending...' : 'Send Reminders'}
              </Button>
            )}
            {permissions.can_create && (
              <Button
                size="sm"
                variant="accent"
                icon="bi-calendar-plus-fill"
                onClick={() => openCreateModal()}
              >
                Add Event
              </Button>
            )}
          </div>
        }
      >
        {/* Toolbar: View Switcher + Period Navigation + Search */}
        <div className="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-3">
          <div className="d-flex align-items-center gap-2 flex-wrap">
            <div className="btn-group btn-group-sm" role="group" aria-label="Calendar view mode">
              {(['month', 'week', 'agenda'] as ViewMode[]).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  className={`btn text-capitalize ${viewMode === mode ? 'btn-primary' : 'btn-outline-secondary'}`}
                  style={
                    viewMode === mode
                      ? { background: 'var(--color-strong-blue)', borderColor: 'var(--color-strong-blue)' }
                      : undefined
                  }
                  onClick={() => setViewMode(mode)}
                >
                  {mode}
                </button>
              ))}
            </div>

            {viewMode !== 'agenda' && (
              <div className="d-flex align-items-center gap-1">
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  aria-label="Previous period"
                  onClick={() => stepCalendar(-1)}
                >
                  <i className="bi bi-chevron-left" />
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  onClick={() => setCursorDate(new Date())}
                >
                  Today
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  aria-label="Next period"
                  onClick={() => stepCalendar(1)}
                >
                  <i className="bi bi-chevron-right" />
                </button>
                <span className="fw-bold ms-2" style={{ color: 'var(--color-strong-blue)' }}>
                  {headerPeriodLabel}
                </span>
              </div>
            )}
          </div>

          <input
            type="search"
            className="edu-input py-1"
            style={{ minWidth: 200, maxWidth: 260 }}
            placeholder="Search events, exams, deadlines..."
            aria-label="Search calendar events"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>

        {/* Category filter legend */}
        <div className="d-flex flex-wrap gap-1.5 mb-3">
          <button
            type="button"
            className={`btn btn-sm rounded-pill ${categoryFilter === 'all' ? 'btn-dark' : 'btn-outline-secondary'}`}
            onClick={() => setCategoryFilter('all')}
          >
            All ({events.length})
          </button>
          {['event', 'holiday', 'academic', 'term', 'exam', 'assignment', 'meeting', 'sports'].map((cat) => {
            const meta = CATEGORY_META[cat];
            const active = categoryFilter === cat;
            return (
              <button
                key={cat}
                type="button"
                className="btn btn-sm rounded-pill d-inline-flex align-items-center gap-1.5"
                style={{
                  background: active ? meta.color : meta.bg,
                  color: active ? '#FFFFFF' : meta.color,
                  border: `1px solid ${meta.color}33`,
                  fontWeight: 600,
                }}
                onClick={() => setCategoryFilter(active ? 'all' : cat)}
              >
                <span
                  className="rounded-circle"
                  style={{ width: 8, height: 8, background: active ? '#FFFFFF' : meta.color }}
                />
                <span>{meta.label}</span>
              </button>
            );
          })}
        </div>

        {loading ? (
          <div className="text-center py-5 text-muted small">
            <div className="spinner-border spinner-border-sm me-2" role="status" />
            Loading academic calendar...
          </div>
        ) : viewMode === 'month' ? (
          <div className="table-responsive">
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(7, minmax(110px, 1fr))',
                gap: 6,
              }}
            >
              {WEEKDAYS.map((wd) => (
                <div
                  key={wd}
                  className="text-center fw-bold small py-1.5 rounded-2"
                  style={{ background: '#F1F5F9', color: 'var(--color-strong-blue)' }}
                >
                  {wd}
                </div>
              ))}
              {monthDays.map((cell) => {
                const dayEvents = filteredEvents.filter((ev) => itemOccursOnDay(ev, cell.key));
                const isToday = cell.key === todayKey;
                return (
                  <div
                    key={cell.key}
                    className="p-1.5 rounded-2 border d-flex flex-column gap-1"
                    style={{
                      minHeight: 96,
                      background: cell.inMonth ? '#FFFFFF' : '#F8FAFC',
                      borderColor: isToday ? 'var(--color-strong-blue)' : 'var(--color-border)',
                      borderWidth: isToday ? 2 : 1,
                      opacity: cell.inMonth ? 1 : 0.65,
                    }}
                  >
                    <div className="d-flex justify-content-between align-items-center">
                      <span
                        className={`small fw-bold ${isToday ? 'badge rounded-pill' : ''}`}
                        style={
                          isToday
                            ? { background: 'var(--color-strong-blue)', color: '#FFFFFF' }
                            : { color: '#334155' }
                        }
                      >
                        {cell.date.getDate()}
                      </span>
                      {permissions.can_create && cell.inMonth && (
                        <button
                          type="button"
                          className="btn btn-link btn-sm p-0 text-muted"
                          title={`Add event on ${cell.key}`}
                          aria-label={`Add event on ${cell.key}`}
                          onClick={() => openCreateModal(cell.key)}
                        >
                          <i className="bi bi-plus" />
                        </button>
                      )}
                    </div>
                    <div className="d-flex flex-column gap-1">
                      {dayEvents.slice(0, 3).map((ev) => {
                        const meta = CATEGORY_META[ev.category] || CATEGORY_META.other;
                        return (
                          <button
                            key={ev.id}
                            type="button"
                            onClick={() => setSelectedEvent(ev)}
                            className="btn btn-sm text-start text-truncate px-1.5 py-0.5 border-0"
                            style={{
                              background: meta.bg,
                              color: meta.color,
                              fontSize: '0.72rem',
                              fontWeight: 600,
                              borderRadius: 4,
                            }}
                            title={ev.title}
                          >
                            {ev.title}
                          </button>
                        );
                      })}
                      {dayEvents.length > 3 && (
                        <span className="text-muted" style={{ fontSize: '0.7rem' }}>
                          +{dayEvents.length - 3} more
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : viewMode === 'week' ? (
          <div className="row g-2">
            {weekDays.map((day) => {
              const dayEvents = filteredEvents.filter((ev) => itemOccursOnDay(ev, day.key));
              const isToday = day.key === todayKey;
              return (
                <div key={day.key} className="col-12 col-md-6 col-xl">
                  <div
                    className="p-2.5 rounded-3 border h-100"
                    style={{
                      background: '#FFFFFF',
                      borderColor: isToday ? 'var(--color-strong-blue)' : 'var(--color-border)',
                      borderWidth: isToday ? 2 : 1,
                    }}
                  >
                    <div className="d-flex justify-content-between align-items-center mb-2 pb-1 border-bottom">
                      <span className="fw-bold small" style={{ color: 'var(--color-strong-blue)' }}>
                        {day.date.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })}
                      </span>
                      {isToday && <Badge variant="blue">Today</Badge>}
                    </div>
                    {dayEvents.length === 0 ? (
                      <div className="text-muted fst-italic" style={{ fontSize: '0.76rem' }}>
                        No scheduled items
                      </div>
                    ) : (
                      <div className="d-flex flex-column gap-1.5">
                        {dayEvents.map((ev) => {
                          const meta = CATEGORY_META[ev.category] || CATEGORY_META.other;
                          return (
                            <button
                              key={ev.id}
                              type="button"
                              onClick={() => setSelectedEvent(ev)}
                              className="btn btn-sm text-start p-2 rounded-2 border-0"
                              style={{ background: meta.bg, color: meta.color }}
                            >
                              <div className="fw-bold text-truncate" style={{ fontSize: '0.78rem' }}>
                                {ev.title}
                              </div>
                              <div style={{ fontSize: '0.7rem', opacity: 0.85 }}>
                                {ev.all_day ? 'All day' : (ev.start || '').slice(11, 16)}
                                {ev.location ? ` • ${ev.location}` : ''}
                              </div>
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        ) : filteredEvents.length === 0 ? (
          <div className="text-center py-5 text-muted">
            <i className="bi bi-calendar3 fs-1 d-block mb-2 opacity-50" />
            <div className="fw-semibold">No Academic Calendar Items Found</div>
            <div className="small">Try adjusting your category filter or search term.</div>
          </div>
        ) : (
          <div className="d-flex flex-column gap-2">
            {filteredEvents.map((ev) => {
              const meta = CATEGORY_META[ev.category] || CATEGORY_META.other;
              const startDt = parseItemDate(ev.start);
              return (
                <div
                  key={ev.id}
                  onClick={() => setSelectedEvent(ev)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => e.key === 'Enter' && setSelectedEvent(ev)}
                  className="p-3 rounded-3 border bg-white d-flex justify-content-between align-items-start flex-wrap gap-2 shadow-sm"
                  style={{ borderLeft: `4px solid ${meta.color}` }}
                >
                  <div className="min-w-0">
                    <div className="d-flex align-items-center gap-2 flex-wrap mb-1">
                      <span className="fw-bold text-dark">{ev.title}</span>
                      <Badge variant={meta.badge}>{meta.label}</Badge>
                      {ev.class_name && <Badge variant="neutral">{ev.class_name}</Badge>}
                    </div>
                    {ev.description && <div className="small text-muted">{ev.description}</div>}
                    <div className="small text-secondary mt-1 d-flex flex-wrap gap-3">
                      <span>
                        <i className="bi bi-calendar-event me-1" />
                        {startDt ? startDt.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' }) : ev.start}
                        {!ev.all_day && ev.start?.length >= 16 ? ` at ${ev.start.slice(11, 16)}` : ''}
                      </span>
                      {ev.location && (
                        <span>
                          <i className="bi bi-geo-alt me-1" />
                          {ev.location}
                        </span>
                      )}
                    </div>
                  </div>
                  {ev.meta?.submission_status && (
                    <Badge variant={ev.meta.submission_status === 'graded' ? 'success' : ev.meta.submission_status === 'submitted' ? 'blue' : 'mustard'}>
                      {ev.meta.submission_status === 'not_submitted' ? 'Pending' : ev.meta.submission_status}
                    </Badge>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {/* Event Details Modal */}
      {selectedEvent && (
        <Modal
          open={Boolean(selectedEvent)}
          title={selectedEvent.title}
          onClose={() => setSelectedEvent(null)}
        >
          <div className="d-flex flex-column gap-2 small">
            <div className="d-flex flex-wrap gap-2">
              <Badge variant={(CATEGORY_META[selectedEvent.category] || CATEGORY_META.other).badge}>
                {(CATEGORY_META[selectedEvent.category] || CATEGORY_META.other).label}
              </Badge>
              <Badge variant="neutral">Audience: {selectedEvent.audience}</Badge>
              {selectedEvent.class_name && <Badge variant="blue">{selectedEvent.class_name}</Badge>}
            </div>
            <div className="p-2.5 rounded-2 bg-light border">
              <div><strong>Start:</strong> {selectedEvent.start?.replace('T', ' ').slice(0, 16)}</div>
              <div><strong>End:</strong> {selectedEvent.end?.replace('T', ' ').slice(0, 16)}</div>
              {selectedEvent.location && <div><strong>Location:</strong> {selectedEvent.location}</div>}
              {selectedEvent.source === 'calendar_event' && (
                <div>
                  <strong>Reminder:</strong>{' '}
                  {selectedEvent.reminder_hours_before > 0
                    ? `${selectedEvent.reminder_hours_before} hour(s) before`
                    : 'Disabled'}
                </div>
              )}
            </div>
            {selectedEvent.description && (
              <div className="text-dark" style={{ whiteSpace: 'pre-line' }}>
                {selectedEvent.description}
              </div>
            )}
            {selectedEvent.editable && (
              <div className="d-flex justify-content-end gap-2 mt-3 pt-2 border-top">
                <Button variant="danger" size="sm" icon="bi-trash" onClick={() => handleDeleteEvent(selectedEvent)}>
                  Delete
                </Button>
                <Button variant="primary" size="sm" icon="bi-pencil" onClick={() => openEditModal(selectedEvent)}>
                  Edit Event
                </Button>
              </div>
            )}
          </div>
        </Modal>
      )}

      {/* Create / Edit Calendar Event Modal */}
      <Modal
        open={editorOpen}
        title={editingId ? 'Edit Calendar Event' : 'Create Calendar Event'}
        onClose={() => !saving && setEditorOpen(false)}
        size="lg"
      >
        <form onSubmit={handleSaveEvent}>
          <FormField label="Event Title" required>
            <input
              className="edu-input"
              placeholder="e.g. Mid-Term Parent-Teacher Conference"
              value={form.title}
              onChange={(e) => setForm({ ...form, title: e.target.value })}
              required
            />
          </FormField>

          <div className="row g-2">
            <div className="col-sm-4">
              <FormField label="Category" required>
                <select
                  className="edu-select"
                  value={form.category}
                  onChange={(e) => setForm({ ...form, category: e.target.value })}
                >
                  <option value="event">School Event</option>
                  <option value="holiday">Holiday</option>
                  <option value="academic">Academic Milestone</option>
                  <option value="exam">Examination</option>
                  <option value="meeting">Meeting / PTA</option>
                  <option value="sports">Sports / Extracurricular</option>
                  <option value="other">Other</option>
                </select>
              </FormField>
            </div>
            <div className="col-sm-4">
              <FormField label="Audience" required>
                <select
                  className="edu-select"
                  value={form.audience}
                  disabled={!permissions.can_create_schoolwide}
                  onChange={(e) => setForm({ ...form, audience: e.target.value })}
                >
                  {permissions.can_create_schoolwide && (
                    <>
                      <option value="all">Whole School</option>
                      <option value="teachers">Teachers Only</option>
                      <option value="students">Students Only</option>
                      <option value="parents">Parents Only</option>
                    </>
                  )}
                  <option value="class">Specific Class</option>
                </select>
              </FormField>
            </div>
            <div className="col-sm-4">
              <FormField label="Reminder Before">
                <select
                  className="edu-select"
                  value={form.reminder_hours_before}
                  onChange={(e) => setForm({ ...form, reminder_hours_before: e.target.value })}
                >
                  <option value="0">No Reminder</option>
                  <option value="12">12 Hours Before</option>
                  <option value="24">24 Hours (1 Day) Before</option>
                  <option value="48">48 Hours (2 Days) Before</option>
                  <option value="72">72 Hours (3 Days) Before</option>
                  <option value="168">1 Week Before</option>
                </select>
              </FormField>
            </div>
          </div>

          {form.audience === 'class' && (
            <FormField label="Target Class" required>
              <select
                className="edu-select"
                value={form.class_id}
                onChange={(e) => setForm({ ...form, class_id: e.target.value })}
                required
              >
                <option value="">-- Select Class --</option>
                {classes.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </FormField>
          )}

          <div className="mb-2">
            <label className="d-inline-flex align-items-center gap-2 small" style={{ cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={form.all_day}
                onChange={(e) => setForm({ ...form, all_day: e.target.checked })}
              />
              <span>All-day event</span>
            </label>
          </div>

          <div className="row g-2">
            <div className="col-sm-3">
              <FormField label="Start Date" required>
                <input
                  type="date"
                  className="edu-input"
                  value={form.start_date}
                  onChange={(e) => setForm({ ...form, start_date: e.target.value, end_date: e.target.value > form.end_date ? e.target.value : form.end_date })}
                  required
                />
              </FormField>
            </div>
            {!form.all_day && (
              <div className="col-sm-3">
                <FormField label="Start Time">
                  <input
                    type="time"
                    className="edu-input"
                    value={form.start_time}
                    onChange={(e) => setForm({ ...form, start_time: e.target.value })}
                  />
                </FormField>
              </div>
            )}
            <div className="col-sm-3">
              <FormField label="End Date" required>
                <input
                  type="date"
                  className="edu-input"
                  value={form.end_date}
                  onChange={(e) => setForm({ ...form, end_date: e.target.value })}
                  required
                />
              </FormField>
            </div>
            {!form.all_day && (
              <div className="col-sm-3">
                <FormField label="End Time">
                  <input
                    type="time"
                    className="edu-input"
                    value={form.end_time}
                    onChange={(e) => setForm({ ...form, end_time: e.target.value })}
                  />
                </FormField>
              </div>
            )}
          </div>

          <FormField label="Location / Venue (Optional)">
            <input
              className="edu-input"
              placeholder="e.g. Main Assembly Hall"
              value={form.location}
              onChange={(e) => setForm({ ...form, location: e.target.value })}
            />
          </FormField>

          <FormField label="Description">
            <textarea
              rows={3}
              className="edu-textarea"
              placeholder="Provide event details or instructions..."
              value={form.description}
              onChange={(e) => setForm({ ...form, description: e.target.value })}
            />
          </FormField>

          <div className="d-flex justify-content-end gap-2 mt-3">
            <Button type="button" variant="outline" disabled={saving} onClick={() => setEditorOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" variant="accent" icon="bi-check-lg" disabled={saving}>
              {saving ? 'Saving...' : editingId ? 'Save Changes' : 'Create Event'}
            </Button>
          </div>
        </form>
      </Modal>
    </div>
  );
};
