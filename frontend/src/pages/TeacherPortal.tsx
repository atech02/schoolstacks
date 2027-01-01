import React, { useState, useEffect, useCallback, useRef } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AppLayout, NavItem } from '../layouts/AppLayout';
import { apiFetch } from '../services/api';
import { useAuth } from '../hooks/useAuth';
import { useSaveState } from '../hooks/useSaveState';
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
import { SaveStateIndicator } from '../components/ui/SaveStateIndicator';
import {
  DashboardHeader,
  StatisticCard as ModernStatCard,
  DonutChart,
  QuickActionGrid,
} from '../components/dashboard';
import { getDeadlineStatus } from '../utils/deadlines';
import { preparePrivateFileUpload, formatFileSize } from '../utils/fileUpload';
import { UnifiedProfilePanel } from '../components/UnifiedProfilePanel';
import { TeacherSubmissionsModal } from '../components/TeacherSubmissionsModal';
import { AcademicCalendarPanel } from '../components/AcademicCalendarPanel';
import { LibraryInventoryPanel } from '../components/LibraryInventoryPanel';

const TEACHER_NAV: NavItem[] = [
  { id: 'dashboard', label: 'Teacher Dashboard', icon: 'bi-speedometer2', section: 'OVERVIEW' },
  { id: 'attendance', label: 'Mark Attendance', icon: 'bi-calendar2-check-fill', section: 'CLASSROOM' },
  { id: 'results', label: 'Enter Exam Marks', icon: 'bi-journal-check', section: 'CLASSROOM' },
  { id: 'timetable', label: 'My Timetable', icon: 'bi-calendar3-week', section: 'ACADEMICS' },
  { id: 'calendar', label: 'Academic Calendar', icon: 'bi-calendar3', section: 'ACADEMICS' },
  { id: 'notes', label: 'Classroom Notes', icon: 'bi-journal-bookmark-fill', section: 'ACADEMICS' },
  { id: 'assignments', label: 'Assignments & Grading', icon: 'bi-clipboard2-check-fill', section: 'ACADEMICS' },
  { id: 'materials', label: 'Study Materials', icon: 'bi-folder-symlink-fill', section: 'ACADEMICS' },
  { id: 'announcements', label: 'School Announcements', icon: 'bi-megaphone-fill', section: 'COMMUNICATION' },
  { id: 'profile', label: 'My Profile', icon: 'bi-person-circle', section: 'ACCOUNT' },
];

function getFallbackSchoolToday(): string {
  try {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Africa/Lusaka',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(new Date());
  } catch {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, '0');
    const d = String(now.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }
}

export interface AttendanceConflictContext {
  classId: string;
  date: string;
  setMessage: (msg: string | null) => void;
  setError: (err: string | null) => void;
  loadAttendanceSheet: (
    classId: string,
    date: string,
    options?: { syncDraft?: boolean; clearError?: boolean }
  ) => Promise<void>;
}

export function isAttendanceAlreadySavedConflict(err: any): boolean {
  return Boolean(err?.code === 'ATTENDANCE_ALREADY_SAVED' || err?.status === 409);
}

export async function handleAttendanceAlreadySavedConflict(
  err: any,
  ctx: AttendanceConflictContext
): Promise<void> {
  const conflictMessage =
    err?.message || 'Daily attendance for this class and date has already been saved.';
  ctx.setMessage(null);
  await ctx.loadAttendanceSheet(ctx.classId, ctx.date, {
    syncDraft: true,
    clearError: false,
  });
  ctx.setError(conflictMessage);
}

export function shouldAutoEnterResultsEditMode(params: {
  pendingAutoEdit: boolean;
  overallStatus: string;
  resultsLocked: boolean;
  hasStudents: boolean;
}): boolean {
  return Boolean(
    params.pendingAutoEdit &&
      !params.resultsLocked &&
      params.overallStatus === 'unrecorded' &&
      params.hasStudents
  );
}

export const TeacherPortal: React.FC = () => {
  const [searchParams] = useSearchParams();
  const { user, school } = useAuth();
  const [activeTab, setActiveTab] = useState('dashboard');
  const lastOpenedAssignmentParamRef = useRef<number | null>(null);
  const [data, setData] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Attendance state
  const [schoolToday, setSchoolToday] = useState<string>(() => getFallbackSchoolToday());
  const [attClassId, setAttClassId] = useState('');
  const [attDate, setAttDate] = useState<string>(() => getFallbackSchoolToday());
  const [attDateTouched, setAttDateTouched] = useState(false);
  const [attDateWarning, setAttDateWarning] = useState<string | null>(null);
  const [attStudents, setAttStudents] = useState<any[]>([]);
  const [attInfo, setAttInfo] = useState<{
    already_recorded: boolean;
    can_mark_date: boolean;
    present_count: number;
    absent_count: number;
    recorded_by_name: string | null;
    updated_at: string | null;
  } | null>(null);

  // Classroom Notes form & edit modal
  const [noteForm, setNoteForm] = useState({
    title: '',
    description: '',
    topic: '',
    class_id: '',
    subject_id: '',
    publication_date: new Date().toISOString().slice(0, 10),
    is_published: true,
  });
  const [noteFile, setNoteFile] = useState<File | null>(null);
  const [savingNote, setSavingNote] = useState(false);
  const [savingAssign, setSavingAssign] = useState(false);
  const [savingMat, setSavingMat] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<number | null>(null);
  const [editingNote, setEditingNote] = useState<any | null>(null);
  const [editNoteFile, setEditNoteFile] = useState<File | null>(null);

  // Results state
  const [resClassId, setResClassId] = useState('');
  const [resSubjId, setResSubjId] = useState('');
  const [resExamId, setResExamId] = useState('');
  const [resStudents, setResStudents] = useState<any[]>([]);
  const [resOverallStatus, setResOverallStatus] = useState<string>('unrecorded');
  const [resScaleLabel, setResScaleLabel] = useState<string>('ECZ CBC (1–5)');
  const [pendingResultsAutoEdit, setPendingResultsAutoEdit] = useState(false);
  const pendingResultsActionRef = useRef<'save_draft' | 'submit_for_approval'>('save_draft');
  const [activeResultsAction, setActiveResultsAction] = useState<
    'save_draft' | 'submit_for_approval' | null
  >(null);

  // Timetable state
  const [timetableData, setTimetableData] = useState<any[]>([]);
  const [timetableLoading, setTimetableLoading] = useState(false);

  // Assignment form & submissions modal
  const [assignForm, setAssignForm] = useState({
    title: '',
    description: '',
    class_id: '',
    subject_id: '',
    assignment_date: new Date().toISOString().slice(0, 10),
    due_date: '',
    max_marks: '100',
    max_file_size_mb: '15',
    allow_resubmission: true,
    allow_late_submission: true,
    allow_zip: false,
  });
  const [assignFile, setAssignFile] = useState<File | null>(null);
  const [subsModal, setSubsModal] = useState<any>(null);

  useEffect(() => {
    const tabParam = searchParams.get('tab');
    const validTeacherTabs = new Set([
      ...TEACHER_NAV.map((i) => i.id),
      ...(user?.is_librarian || user?.has_library_access ? ['library'] : []),
    ]);
    if (tabParam && validTeacherTabs.has(tabParam)) {
      setActiveTab(tabParam);
    }
    const assignParam = searchParams.get('assignment_id');
    const parsedAssign = assignParam && /^\d+$/.test(assignParam) ? Number(assignParam) : null;
    if (
      tabParam === 'assignments' &&
      parsedAssign &&
      lastOpenedAssignmentParamRef.current !== parsedAssign
    ) {
      lastOpenedAssignmentParamRef.current = parsedAssign;
      apiFetch(`/api/teacher/submissions/${parsedAssign}`)
        .then((res) => setSubsModal(res))
        .catch(() => {});
    } else if (!parsedAssign) {
      lastOpenedAssignmentParamRef.current = null;
    }
  }, [searchParams, user?.is_librarian, user?.has_library_access]);

  // Material upload form
  const [matTitle, setMatTitle] = useState('');
  const [matDesc, setMatDesc] = useState('');
  const [matClassId, setMatClassId] = useState('');
  const [matSubjId, setMatSubjId] = useState('');
  const [matFile, setMatFile] = useState<File | null>(null);

  const loadOverview = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch('/api/teacher/overview');
      setData(res);
      if (res.school_today) {
        setSchoolToday(res.school_today);
        if (!attDateTouched) {
          setAttDate(res.school_today);
        }
      }
      if (res.assigned_class?.id && !attClassId) {
        setAttClassId(String(res.assigned_class.id));
      } else if (res.classes?.[0] && !attClassId) {
        setAttClassId(String(res.classes[0].id));
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [attClassId, attDateTouched]);

  useEffect(() => {
    loadOverview();
  }, [loadOverview]);

  const canMarkSelectedDate = Boolean(
    attDate === schoolToday && (attInfo === null || attInfo.can_mark_date)
  );
  const resultsLocked = resOverallStatus === 'submitted' || resOverallStatus === 'published';

  type TeacherAttendanceDraft = {
    recorded: boolean;
    records: Record<number, string>;
    remarks: Record<number, string>;
  };

  type TeacherResultsDraft = {
    marks: Record<number, string>;
    remarks: Record<number, string>;
  };

  const attSave = useSaveState<TeacherAttendanceDraft>({
    initialValue: { recorded: false, records: {}, remarks: {} },
    enabled: canMarkSelectedDate,
    warnOnUnload: canMarkSelectedDate && attStudents.length > 0,
    initialEditing: false,
    exitEditOnCleanSave: true,
    onSave: async (submitted) => {
      if (!attClassId) {
        throw new Error('Select a class before saving attendance.');
      }
      if (attDate !== schoolToday || attInfo?.can_mark_date === false) {
        const msg =
          attDate < schoolToday
            ? `Teachers can only mark attendance for the current school date (${schoolToday}). Past dates are locked; please contact a school administrator for corrections.`
            : `Teachers can only mark attendance for the current school date (${schoolToday}). Future dates are not permitted.`;
        setAttDateWarning(msg);
        setError(msg);
        attSave.exitEditMode();
        throw new Error(msg);
      }
      setError(null);
      setMessage(null);
      try {
        // Initial submission ALWAYS sends allow_edit: false so server & DB enforce one-time submission
        const isCorrectionUpdate = Boolean(attInfo?.already_recorded);
        const res = await apiFetch(`/api/teacher/attendance/${attClassId}`, {
          method: 'POST',
          body: JSON.stringify({
            date: attDate,
            records: submitted.records,
            remarks: submitted.remarks,
            allow_edit: isCorrectionUpdate,
          }),
        });
        setAttDateWarning(null);
        setMessage(res.message || 'Daily attendance register successfully saved.');
        await loadAttendanceSheet(attClassId, attDate, { syncDraft: false });
        void loadOverview();
        return {
          recorded: true,
          records: submitted.records,
          remarks: submitted.remarks,
        };
      } catch (err: any) {
        if (err?.payload?.school_today) {
          setSchoolToday(err.payload.school_today);
        }
        if (
          err?.code === 'PAST_ATTENDANCE_DATE_FORBIDDEN' ||
          err?.code === 'FUTURE_ATTENDANCE_DATE_FORBIDDEN'
        ) {
          const msg =
            err.message ||
            `Teachers can only mark attendance for the current school date (${err.payload?.school_today || schoolToday}).`;
          setMessage(null);
          setAttDateWarning(msg);
          setError(msg);
          attSave.exitEditMode();
          throw err;
        }
        if (isAttendanceAlreadySavedConflict(err)) {
          await handleAttendanceAlreadySavedConflict(err, {
            classId: attClassId,
            date: attDate,
            setMessage,
            setError,
            loadAttendanceSheet,
          });
          throw err;
        }
        throw err;
      }
    },
  });

  const attMap = attSave.draft.records;
  const attRemarksMap = attSave.draft.remarks;
  const attIsEditing = canMarkSelectedDate && attSave.isEditing;

  const resultsSave = useSaveState<TeacherResultsDraft>({
    initialValue: { marks: {}, remarks: {} },
    enabled: !resultsLocked,
    warnOnUnload: !resultsLocked && resStudents.length > 0,
    initialEditing: false,
    exitEditOnCleanSave: true,
    onSave: async (submitted) => {
      if (!resClassId || !resSubjId || !resExamId) {
        throw new Error('Select class, subject, and examination before saving marks.');
      }
      const action = pendingResultsActionRef.current;
      setActiveResultsAction(action);
      setError(null);
      setMessage(null);
      try {
        const res = await apiFetch(
          `/api/teacher/results/${resClassId}/${resSubjId}/${resExamId}`,
          {
            method: 'POST',
            body: JSON.stringify({
              marks: submitted.marks,
              remarks: submitted.remarks,
              action,
            }),
          }
        );
        setMessage(
          res.message ||
            (action === 'submit_for_approval'
              ? 'Marks submitted for administrator approval.'
              : 'Marks saved as draft.')
        );
        await loadResultsSheet({ syncDraft: false });
        return {
          marks: submitted.marks,
          remarks: submitted.remarks,
        };
      } finally {
        setActiveResultsAction(null);
      }
    },
  });

  const marksMap = resultsSave.draft.marks;
  const resRemarksMap = resultsSave.draft.remarks;
  const resultsIsEditing = !resultsLocked && resultsSave.isEditing;
  const enterResultsEditMode = resultsSave.enterEditMode;

  useEffect(() => {
    if (!pendingResultsAutoEdit) return;
    if (
      shouldAutoEnterResultsEditMode({
        pendingAutoEdit: pendingResultsAutoEdit,
        overallStatus: resOverallStatus,
        resultsLocked,
        hasStudents: resStudents.length > 0,
      })
    ) {
      enterResultsEditMode();
    }
    setPendingResultsAutoEdit(false);
  }, [
    pendingResultsAutoEdit,
    resOverallStatus,
    resultsLocked,
    resStudents.length,
    enterResultsEditMode,
  ]);

  const confirmDiscardAttendance = (context: string): boolean => {
    if (
      !(
        canMarkSelectedDate &&
        attStudents.length > 0 &&
        (attSave.isDirty || attSave.isSaving)
      )
    ) {
      return true;
    }
    const leave = window.confirm(
      `You have unsaved attendance changes. ${context} and discard your unsaved changes?`
    );
    if (leave) {
      attSave.syncFromServer({ recorded: false, records: {}, remarks: {} }, { force: true });
      attSave.exitEditMode();
    }
    return leave;
  };

  const confirmDiscardResults = (context: string): boolean => {
    if (
      !(
        !resultsLocked &&
        resStudents.length > 0 &&
        (resultsSave.isDirty || resultsSave.isSaving)
      )
    ) {
      return true;
    }
    const leave = window.confirm(
      `You have unsaved exam marks. ${context} and discard your unsaved changes?`
    );
    if (leave) {
      resultsSave.syncFromServer({ marks: {}, remarks: {} }, { force: true });
      resultsSave.exitEditMode();
    }
    return leave;
  };

  const handleSelectTab = (nextTab: string) => {
    if (nextTab === activeTab) return;
    if (activeTab === 'attendance' && !confirmDiscardAttendance('Leave this tab')) {
      return;
    }
    if (activeTab === 'results' && !confirmDiscardResults('Leave this tab')) {
      return;
    }
    setActiveTab(nextTab);
  };

  const loadAttendanceSheet = async (
    classId: string,
    date: string,
    options?: { syncDraft?: boolean; clearError?: boolean }
  ) => {
    if (!classId) return;
    const shouldSyncDraft = options?.syncDraft !== false;
    if (options?.clearError !== false) {
      setError(null);
    }
    try {
      const res = await apiFetch(`/api/teacher/attendance/${classId}?date=${date}`);
      const serverToday = res.school_today || schoolToday;
      setSchoolToday(serverToday);
      const canMark =
        res.can_mark_date !== undefined ? Boolean(res.can_mark_date) : date === serverToday;
      setAttStudents(res.students || []);
      const nextMap: Record<number, string> = {};
      const nextRemarks: Record<number, string> = {};
      (res.students || []).forEach((s: any) => {
        nextMap[s.id] = s.status || 'Present';
        nextRemarks[s.id] = s.remarks || '';
      });
      setAttInfo({
        already_recorded: Boolean(res.already_recorded),
        can_mark_date: canMark,
        present_count: res.present_count || 0,
        absent_count: res.absent_count || 0,
        recorded_by_name: res.recorded_by_name || null,
        updated_at: res.updated_at || null,
      });
      if (!canMark) {
        if (shouldSyncDraft) {
          attSave.syncFromServer(
            { recorded: Boolean(res.already_recorded), records: nextMap, remarks: nextRemarks },
            { force: true }
          );
        }
        attSave.exitEditMode();
        setAttDateWarning(
          date < serverToday
            ? `Viewing historical attendance for ${date} (read-only). Teachers can only mark attendance for today (${serverToday}). Contact an administrator for past corrections.`
            : `Future date (${date}) cannot be marked. Teachers can only mark attendance for today (${serverToday}).`
        );
      } else {
        setAttDateWarning(null);
        if (shouldSyncDraft) {
          if (res.already_recorded) {
            attSave.syncFromServer(
              { recorded: true, records: nextMap, remarks: nextRemarks },
              { force: true }
            );
            attSave.exitEditMode();
          } else {
            // Unrecorded today sheet: baseline is recorded:false so prefilled all-Present sheet is immediately dirty & submittable
            attSave.syncFromServer(
              { recorded: false, records: {}, remarks: {} },
              { force: true }
            );
            attSave.setDraft({ recorded: true, records: nextMap, remarks: nextRemarks });
            attSave.enterEditMode();
          }
        }
      }
    } catch (err: any) {
      setError(err.message);
    }
  };

  const saveAttendance = async () => {
    await attSave.save();
  };

  const markAllStatus = (status: 'Present' | 'Absent' | 'Late' | 'Excused' | 'Sick') => {
    const updated: Record<number, string> = {};
    attStudents.forEach((s) => {
      updated[s.id] = status;
    });
    attSave.setDraft((prev) => ({
      ...prev,
      records: updated,
    }));
  };

  const resetUnrecordedAttendance = () => {
    const defaultRecords: Record<number, string> = {};
    const defaultRemarks: Record<number, string> = {};
    attStudents.forEach((s) => {
      defaultRecords[s.id] = 'Present';
      defaultRemarks[s.id] = '';
    });
    attSave.setDraft({
      recorded: true,
      records: defaultRecords,
      remarks: defaultRemarks,
    });
  };

  const loadResultsSheet = async (options?: { syncDraft?: boolean }) => {
    if (!resClassId || !resSubjId || !resExamId) return;
    const shouldSyncDraft = options?.syncDraft !== false;
    try {
      const res = await apiFetch(
        `/api/teacher/results/${resClassId}/${resSubjId}/${resExamId}`
      );
      const nextStatus = res.overall_status || 'unrecorded';
      setResStudents(res.students || []);
      setResOverallStatus(nextStatus);
      setResScaleLabel(res.grading_scale_label || 'ECZ CBC (1–5)');
      if (shouldSyncDraft) {
        const m: Record<number, string> = {};
        const rem: Record<number, string> = {};
        (res.students || []).forEach((s: any) => {
          m[s.id] = s.marks !== '' && s.marks !== undefined ? String(s.marks) : '';
          rem[s.id] = s.remarks || '';
        });
        resultsSave.syncFromServer({ marks: m, remarks: rem }, { force: true });
        if (nextStatus === 'unrecorded') {
          setPendingResultsAutoEdit(true);
        } else {
          setPendingResultsAutoEdit(false);
          resultsSave.exitEditMode();
        }
      }
    } catch (err: any) {
      setError(err.message);
    }
  };

  const saveResults = async (action: 'save_draft' | 'submit_for_approval' = 'submit_for_approval') => {
    if (resultsSave.isSaving || resultsLocked) return;
    pendingResultsActionRef.current = action;
    const allowClean = action === 'submit_for_approval' && resOverallStatus === 'draft';
    await resultsSave.save({ allowClean });
  };

  const loadTimetable = useCallback(async () => {
    setTimetableLoading(true);
    try {
      const res = await apiFetch('/api/teacher/timetable');
      setTimetableData(res.timetable || []);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setTimetableLoading(false);
    }
  }, []);

  useEffect(() => {
    if (activeTab === 'timetable') {
      loadTimetable();
    }
  }, [activeTab, loadTimetable]);

  const handleCreateAssignment = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setMessage(null);
    setSavingAssign(true);
    setUploadProgress(null);
    try {
      const fd = new FormData();
      fd.append('title', assignForm.title);
      fd.append('description', assignForm.description);
      fd.append('class_id', assignForm.class_id);
      fd.append('subject_id', assignForm.subject_id);
      fd.append('assignment_date', assignForm.assignment_date);
      fd.append('due_date', assignForm.due_date);
      fd.append('max_marks', assignForm.max_marks || '100');
      fd.append('max_file_size_mb', assignForm.max_file_size_mb || '15');
      fd.append('allow_resubmission', String(assignForm.allow_resubmission));
      fd.append('allow_late_submission', String(assignForm.allow_late_submission));
      fd.append('allow_zip', String(assignForm.allow_zip));
      if (assignFile) {
        const prep = await preparePrivateFileUpload(assignFile, {
          category: 'assignments',
          classId: assignForm.class_id,
          subjectId: assignForm.subject_id,
          maxBytes: 10 * 1024 * 1024,
          onProgress: setUploadProgress,
        });
        if (prep.mode === 'client' && prep.uploaded_blob_url) {
          fd.append('uploaded_blob_url', prep.uploaded_blob_url);
          fd.append('uploaded_file_name', prep.uploaded_file_name || assignFile.name);
        } else {
          fd.append('file', assignFile);
        }
      }
      const res = await apiFetch('/api/teacher/assignments', {
        method: 'POST',
        body: fd,
      });
      setUploadProgress(100);
      setMessage(res.message);
      setAssignForm({
        title: '',
        description: '',
        class_id: '',
        subject_id: '',
        assignment_date: new Date().toISOString().slice(0, 10),
        due_date: '',
        max_marks: '100',
        max_file_size_mb: '15',
        allow_resubmission: true,
        allow_late_submission: true,
        allow_zip: false,
      });
      setAssignFile(null);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSavingAssign(false);
      setUploadProgress(null);
    }
  };

  const handleMaterialUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!matFile) return;
    setError(null);
    setMessage(null);
    setSavingMat(true);
    setUploadProgress(null);
    try {
      const fd = new FormData();
      fd.append('title', matTitle);
      fd.append('description', matDesc);
      fd.append('class_id', matClassId);
      fd.append('subject_id', matSubjId);

      const prep = await preparePrivateFileUpload(matFile, {
        category: 'materials',
        classId: matClassId,
        subjectId: matSubjId,
        maxBytes: 15 * 1024 * 1024,
        onProgress: setUploadProgress,
      });
      if (prep.mode === 'client' && prep.uploaded_blob_url) {
        fd.append('uploaded_blob_url', prep.uploaded_blob_url);
        fd.append('uploaded_file_name', prep.uploaded_file_name || matFile.name);
      } else {
        fd.append('file', matFile);
      }

      const res = await apiFetch('/api/teacher/materials', {
        method: 'POST',
        body: fd,
      });
      setUploadProgress(100);
      setMessage(res.message || 'Study material uploaded successfully.');
      setMatTitle('');
      setMatDesc('');
      setMatFile(null);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSavingMat(false);
      setUploadProgress(null);
    }
  };

  const handleArchiveMaterial = async (materialId: number, currentStatus: boolean) => {
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/materials/${materialId}/archive`, {
        method: 'POST',
        body: JSON.stringify({ is_archived: !currentStatus }),
      });
      setMessage(res.message);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    }
  };

  const handleCreateNote = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setMessage(null);
    setSavingNote(true);
    setUploadProgress(null);
    try {
      const fd = new FormData();
      fd.append('title', noteForm.title);
      fd.append('description', noteForm.description);
      fd.append('topic', noteForm.topic);
      fd.append('class_id', noteForm.class_id);
      fd.append('subject_id', noteForm.subject_id);
      fd.append('publication_date', noteForm.publication_date);
      fd.append('is_published', String(noteForm.is_published));
      if (noteFile) {
        const prep = await preparePrivateFileUpload(noteFile, {
          category: 'classroom_notes',
          classId: noteForm.class_id,
          subjectId: noteForm.subject_id,
          maxBytes: 15 * 1024 * 1024,
          onProgress: setUploadProgress,
        });
        if (prep.mode === 'client' && prep.uploaded_blob_url) {
          fd.append('uploaded_blob_url', prep.uploaded_blob_url);
          fd.append('uploaded_file_name', prep.uploaded_file_name || noteFile.name);
        } else {
          fd.append('file', noteFile);
        }
      }

      const res = await apiFetch('/api/teacher/notes', {
        method: 'POST',
        body: fd,
      });
      setUploadProgress(100);
      setMessage(res.message || 'Classroom note uploaded successfully.');
      setNoteForm({
        title: '',
        description: '',
        topic: '',
        class_id: '',
        subject_id: '',
        publication_date: new Date().toISOString().slice(0, 10),
        is_published: true,
      });
      setNoteFile(null);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSavingNote(false);
      setUploadProgress(null);
    }
  };

  const handleUpdateNote = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editingNote) return;
    setError(null);
    setMessage(null);
    setSavingNote(true);
    setUploadProgress(null);
    try {
      const fd = new FormData();
      fd.append('title', editingNote.title || '');
      fd.append('description', editingNote.description || '');
      fd.append('topic', editingNote.topic || '');
      fd.append('is_published', String(Boolean(editingNote.is_published)));
      if (editingNote.publication_date) {
        fd.append('publication_date', editingNote.publication_date);
      }
      if (editNoteFile) {
        const prep = await preparePrivateFileUpload(editNoteFile, {
          category: 'classroom_notes',
          classId: editingNote.class_id,
          subjectId: editingNote.subject_id,
          maxBytes: 15 * 1024 * 1024,
          onProgress: setUploadProgress,
        });
        if (prep.mode === 'client' && prep.uploaded_blob_url) {
          fd.append('uploaded_blob_url', prep.uploaded_blob_url);
          fd.append('uploaded_file_name', prep.uploaded_file_name || editNoteFile.name);
        } else {
          fd.append('file', editNoteFile);
        }
      }

      const res = await apiFetch(`/api/teacher/notes/${editingNote.id}`, {
        method: 'PUT',
        body: fd,
      });
      setUploadProgress(100);
      setMessage(res.message || 'Classroom note updated.');
      setEditingNote(null);
      setEditNoteFile(null);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSavingNote(false);
      setUploadProgress(null);
    }
  };

  const handleArchiveNote = async (noteId: number, currentStatus: boolean) => {
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/teacher/notes/${noteId}/archive`, {
        method: 'POST',
        body: JSON.stringify({ is_archived: !currentStatus }),
      });
      setMessage(res.message);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    }
  };

  const handleDeleteNote = async (noteId: number) => {
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/teacher/notes/${noteId}`, {
        method: 'DELETE',
      });
      setMessage(res.message);
      await loadOverview();
    } catch (err: any) {
      setError(err.message);
    }
  };

  if (loading) return <LoadingState message="Loading Teacher Portal..." />;

  const classes = data?.classes || [];
  const subjects = data?.subjects || [];
  const exams = data?.exams || [];
  const assignments = data?.assignments || [];
  const materials = data?.materials || [];
  const classroomNotes = data?.classroom_notes || [];
  const announcements = data?.announcements || [];
  const classSubjectMap: Record<number, number[]> = data?.class_subject_map || {};

  // Cascading subject lists
  const availableResSubjects =
    resClassId && classSubjectMap[Number(resClassId)]
      ? subjects.filter((s: any) => classSubjectMap[Number(resClassId)].includes(s.id))
      : subjects;

  const availableAssignSubjects =
    assignForm.class_id && classSubjectMap[Number(assignForm.class_id)]
      ? subjects.filter((s: any) => classSubjectMap[Number(assignForm.class_id)].includes(s.id))
      : subjects;

  const availableMatSubjects =
    matClassId && classSubjectMap[Number(matClassId)]
      ? subjects.filter((s: any) => classSubjectMap[Number(matClassId)].includes(s.id))
      : subjects;

  const availableNoteSubjects =
    noteForm.class_id && classSubjectMap[Number(noteForm.class_id)]
      ? subjects.filter((s: any) => classSubjectMap[Number(noteForm.class_id)].includes(s.id))
      : subjects;

  // Live attendance counts
  const presentCount = Object.values(attMap).filter((v) => v === 'Present').length;
  const absentCount = Object.values(attMap).filter((v) => v === 'Absent').length;

  return (
    <AppLayout
      title="Teacher Portal"
      subtitle={`Specialization: ${data?.teacher?.specialization || 'General'} • Assigned Classes: ${classes.length}`}
      navItems={
        user?.is_librarian || user?.has_library_access
          ? [
              ...TEACHER_NAV.slice(0, -1),
              { id: 'library', label: 'Library Inventory', icon: 'bi-book-half', section: 'LIBRARY' },
              TEACHER_NAV[TEACHER_NAV.length - 1],
            ]
          : TEACHER_NAV
      }
      activeTab={activeTab}
      onSelectTab={handleSelectTab}
    >
      <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />

      {classes.length === 0 && (
        <div className="alert alert-warning d-flex align-items-center gap-2 mb-4">
          <i className="bi bi-info-circle-fill fs-5" />
          <div>
            <strong>Teaching Schedule Pending:</strong> You have not been assigned to any classes or subjects in the school timetable yet. Please contact your school administrator to configure your teaching allocation.
          </div>
        </div>
      )}

      {activeTab === 'dashboard' && (
        <>
          <DashboardHeader
            title="Teacher Academic Workspace"
            userName={user?.username || 'Teacher'}
            userRole={
              data?.assigned_class
                ? data.assigned_class.is_substitute
                  ? 'Active Substitute Class Teacher'
                  : 'Designated Class Teacher'
                : 'Teaching Faculty'
            }
            schoolName={school?.name || 'SchoolStacks Academy'}
            academicTerm={data?.active_term?.name || 'Term 1'}
            academicYear={data?.active_term?.academic_year || '2026'}
            badgeText={data?.assigned_class ? `Class Teacher: ${data.assigned_class.name}` : 'Faculty Member'}
            badgeVariant="gold"
            quickStats={[
              {
                label: 'Assigned Roll',
                value: data?.assigned_class?.total_students || 0,
                icon: 'bi-people-fill',
              },
              {
                label: "Today's Roll Call",
                value: data?.assigned_class?.attendance_status === 'submitted' ? 'Submitted' : 'Pending',
                icon: 'bi-calendar-check',
              },
            ]}
            actions={
              data?.assigned_class && (
                <Button
                  size="sm"
                  variant="accent"
                  icon="bi-clipboard2-check-fill"
                  onClick={() => {
                    setAttClassId(String(data.assigned_class.id));
                    setActiveTab('attendance');
                    loadAttendanceSheet(String(data.assigned_class.id), attDate);
                  }}
                >
                  Take Roll Call
                </Button>
              )
            }
          />

          {/* Quick Actions Grid */}
          <div className="mb-4">
            <QuickActionGrid
              columns={4}
              actions={[
                {
                  icon: 'bi-clipboard2-check-fill',
                  label: 'Mark Attendance',
                  description: 'Daily classroom register',
                  color: '#002583',
                  badge: data?.assigned_class?.attendance_status !== 'submitted' ? 'Due' : undefined,
                  onClick: () => {
                    if (data?.assigned_class?.id) {
                      setAttClassId(String(data.assigned_class.id));
                      loadAttendanceSheet(String(data.assigned_class.id), attDate);
                    }
                    setActiveTab('attendance');
                  },
                },
                {
                  icon: 'bi-journal-plus',
                  label: 'Record Exam Marks',
                  description: 'Enter term test scores',
                  color: '#059669',
                  onClick: () => setActiveTab('results'),
                },
                {
                  icon: 'bi-calendar3-week',
                  label: 'View Timetable',
                  description: 'Weekly schedule & periods',
                  color: '#7C3AED',
                  onClick: () => setActiveTab('timetable'),
                },
                {
                  icon: 'bi-file-earmark-plus',
                  label: 'New Assignment',
                  description: 'Post student coursework',
                  color: '#D97706',
                  onClick: () => setActiveTab('assignments'),
                },
              ]}
            />
          </div>

          {/* Modern Statistic Cards */}
          <div className="row g-3 mb-4">
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-door-open-fill"
                label="Assigned Classes"
                value={classes.length}
                variant="blue"
                trend={{
                  text: data?.assigned_class ? `Class Teacher: ${data.assigned_class.name}` : `${classes.length} Teaching Groups`,
                  positive: true,
                }}
                onClick={() => setActiveTab('timetable')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-book-fill"
                label="Teaching Subjects"
                value={subjects.length}
                variant="purple"
                trend={{
                  text: 'Curriculum Subjects',
                  positive: null,
                }}
                onClick={() => setActiveTab('results')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-calendar2-check-fill"
                label="Class Attendance"
                value={
                  data?.assigned_class?.attendance_status === 'submitted'
                    ? 'Marked'
                    : 'Pending'
                }
                variant={data?.assigned_class?.attendance_status === 'submitted' ? 'emerald' : 'amber'}
                trend={{
                  text: data?.assigned_class
                    ? `${data.assigned_class.present_count || 0} Present / ${data.assigned_class.absent_count || 0} Absent`
                    : 'No Classroom Assigned',
                  positive: data?.assigned_class?.attendance_status === 'submitted',
                }}
                onClick={() => setActiveTab('attendance')}
              />
            </div>
            <div className="col-sm-6 col-xl-3">
              <ModernStatCard
                icon="bi-clipboard2-check-fill"
                label="Active Assignments"
                value={assignments.length}
                variant="amber"
                trend={{
                  text: `${assignments.reduce((sum: number, a: any) => sum + (a.submissions_count || 0), 0)} Submissions`,
                  positive: true,
                }}
                onClick={() => setActiveTab('assignments')}
              />
            </div>
          </div>

          {/* Assigned Classroom Card & Gender/Attendance Donut */}
          {data?.assigned_class && (
            <div className="row g-4 mb-4">
              <div className="col-lg-7">
                <Card
                  title={`Assigned Class: ${data.assigned_class.name}`}
                  subtitle={`Designated classroom overview & timetable schedule`}
                  actions={
                    <Button
                      size="sm"
                      variant="accent"
                      icon="bi-calendar-check"
                      onClick={() => {
                        setAttClassId(String(data.assigned_class.id));
                        setActiveTab('attendance');
                        loadAttendanceSheet(String(data.assigned_class.id), attDate);
                      }}
                    >
                      Take Roll Call
                    </Button>
                  }
                >
                  <div className="d-flex align-items-center justify-content-between flex-wrap gap-2 pb-3 border-bottom mb-3">
                    <div>
                      <span className="badge bg-primary-subtle text-primary border border-primary-subtle me-2">
                        {data.assigned_class.is_substitute ? 'Substitute Teacher' : 'Class Teacher'}
                      </span>
                      <span className="fw-semibold text-dark">
                        Total Roll: {data.assigned_class.total_students} Students
                      </span>
                    </div>
                    {data.assigned_class.attendance_status === 'submitted' ? (
                      <span className="badge bg-success-subtle text-success border border-success-subtle px-2 py-1">
                        <i className="bi bi-check-circle-fill me-1" />
                        Today Marked ({data.assigned_class.present_count} Present, {data.assigned_class.absent_count} Absent)
                      </span>
                    ) : (
                      <span className="badge bg-warning-subtle text-warning-emphasis border border-warning px-2 py-1">
                        <i className="bi bi-exclamation-triangle-fill me-1" />
                        Today's Attendance Pending
                      </span>
                    )}
                  </div>

                  {data.assigned_class.timetable && data.assigned_class.timetable.length > 0 ? (
                    <div>
                      <div className="text-uppercase text-muted fw-bold small mb-2" style={{ fontSize: '11px', letterSpacing: '0.05em' }}>
                        <i className="bi bi-calendar3-week me-1" /> Daily Schedule & Periods
                      </div>
                      <div className="d-flex gap-2 flex-wrap">
                        {data.assigned_class.timetable.slice(0, 6).map((tt: any) => (
                          <div key={tt.id} className="p-2.5 border rounded-3 bg-light small flex-grow-1" style={{ minWidth: 140 }}>
                            <div className="fw-semibold text-dark text-truncate">{tt.subject_name}</div>
                            <div className="text-muted" style={{ fontSize: '11px' }}>
                              {tt.day} &bull; {tt.start_time} - {tt.end_time}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  ) : (
                    <div className="text-muted small py-2">No timetable entries registered for this class.</div>
                  )}
                </Card>
              </div>

              <div className="col-lg-5">
                <Card title="Student Demographics & Attendance" subtitle="Class composition">
                  <DonutChart
                    data={[
                      {
                        label: 'Boys',
                        value: data.assigned_class.boys_count || 0,
                        color: '#3B82F6',
                      },
                      {
                        label: 'Girls',
                        value: data.assigned_class.girls_count || 0,
                        color: '#EC4899',
                      },
                      {
                        label: 'Present Today',
                        value: data.assigned_class.present_count || 0,
                        color: '#10B981',
                      },
                      {
                        label: 'Absent Today',
                        value: data.assigned_class.absent_count || 0,
                        color: '#EF4444',
                      },
                    ]}
                    centerValue={data.assigned_class.total_students}
                    centerLabel="Total Roll"
                  />
                </Card>
              </div>
            </div>
          )}

          {/* Assignments & Announcements Row */}
          <div className="row g-4 mb-4">
            <div className="col-lg-7">
              <Card
                title="Recent Assignments & Submissions"
                actions={
                  <Button size="sm" variant="accent" onClick={() => setActiveTab('assignments')}>
                    Manage Assignments
                  </Button>
                }
              >
                <DataTable
                  rows={assignments}
                  columns={[
                    { header: 'Title', render: (a) => <span className="fw-bold">{a.title}</span> },
                    { header: 'Class', render: (a) => a.class_name },
                    { header: 'Subject', render: (a) => a.subject_name },
                    {
                      header: 'Attachment',
                      render: (a) =>
                        a.has_attachment ? (
                          <a
                            href={`/api/assignments/${a.id}/attachment`}
                            download
                            className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                          >
                            <i className="bi bi-paperclip" /> File
                          </a>
                        ) : (
                          <span className="text-muted small">None</span>
                        ),
                    },
                    {
                      header: 'Submissions',
                      render: (a) => <Badge variant="mustard">{a.submissions_count} submitted</Badge>,
                    },
                  ]}
                />
              </Card>
            </div>

            <div className="col-lg-5">
              <Card
                title="School Announcements"
                actions={
                  <Button size="sm" variant="outline" onClick={() => setActiveTab('announcements')}>
                    All ({announcements.length})
                  </Button>
                }
              >
                {announcements.length === 0 ? (
                  <div className="text-muted small py-3 text-center">No announcements posted yet.</div>
                ) : (
                  <div className="d-flex flex-column gap-2.5">
                    {announcements.slice(0, 3).map((ann: any) => (
                      <div
                        key={ann.id}
                        className="p-3 rounded-3 border"
                        style={{ background: '#FFFFFF' }}
                      >
                        <div className="d-flex justify-content-between align-items-center mb-1">
                          <span className="fw-bold text-dark small">{ann.title}</span>
                          <span className="text-muted" style={{ fontSize: '11px' }}>{ann.created_at?.slice(0, 10)}</span>
                        </div>
                        <div className="small text-secondary">{ann.message}</div>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>
        </>
      )}

      {/* ── TIMETABLE TAB ── */}
      {activeTab === 'timetable' && (
        <Card
          title="My Weekly Teaching Timetable"
          subtitle="Assigned lesson periods, classes, subjects and room allocations"
          actions={
            <Button size="sm" variant="outline" onClick={loadTimetable}>
              <i className="bi bi-arrow-clockwise me-1" /> Refresh
            </Button>
          }
        >
          {timetableLoading ? (
            <LoadingState message="Loading weekly timetable schedule..." />
          ) : timetableData.length === 0 ? (
            <div className="text-center py-4 text-muted">
              <i className="bi bi-calendar3-week fs-1 mb-2 d-block" />
              <div className="fw-bold">No Timetable Periods Assigned</div>
              <div className="small">Your school administrator has not scheduled lesson periods for your profile yet.</div>
            </div>
          ) : (
            <div className="d-flex flex-column gap-4">
              {['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'].map((day) => {
                const daySlots = timetableData.filter((t) => t.day.toLowerCase() === day.toLowerCase());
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
                        {daySlots.map((slot) => (
                          <div key={slot.id} className="col-md-6 col-lg-4">
                            <div className="card p-2 shadow-sm border h-100 bg-white">
                              <div className="d-flex justify-content-between align-items-center mb-1">
                                <span className="badge bg-primary-subtle text-primary fw-bold">
                                  {slot.start_time} - {slot.end_time}
                                </span>
                                <span className="small text-muted">
                                  <i className="bi bi-geo-alt me-1" /> {slot.room}
                                </span>
                              </div>
                              <div className="fw-bold fs-6 text-dark">{slot.subject_name}</div>
                              <div className="small text-secondary">
                                <i className="bi bi-door-closed me-1" /> Class: <strong>{slot.class_name}</strong>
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

      {/* ── ATTENDANCE TAB ── */}
      {activeTab === 'attendance' && (
        <Card
          title="Daily Class Attendance Register"
          subtitle="Enforces once-per-day roll call per class. Changes to previously submitted registers require edit mode."
        >
          <div className="row g-2 align-items-end mb-4">
            <div className="col-md-5">
              <label className="edu-label">Assigned Class</label>
              <select
                className="edu-select"
                value={attClassId}
                onChange={(e) => {
                  const nextClassId = e.target.value;
                  if (nextClassId === attClassId) return;
                  if (!confirmDiscardAttendance('Switch class')) return;
                  setAttClassId(nextClassId);
                  setAttStudents([]);
                  setAttInfo(null);
                  attSave.syncFromServer({ recorded: false, records: {}, remarks: {} }, { force: true });
                  attSave.exitEditMode();
                }}
              >
                <option value="">-- Select Your Class --</option>
                {classes.map((c: any) => (
                  <option key={c.id} value={c.id}>
                    {c.name} {data?.assigned_class?.id === c.id ? '★ (My Assigned Class)' : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-4">
              <label className="edu-label">Attendance Date (Today: {schoolToday})</label>
              <input
                type="date"
                className="edu-input"
                value={attDate}
                min={schoolToday}
                max={schoolToday}
                onChange={(e) => {
                  const nextDate = e.target.value;
                  if (nextDate === attDate) return;
                  if (!confirmDiscardAttendance('Change attendance date')) return;
                  setAttDateTouched(true);
                  setAttDate(nextDate);
                  setAttStudents([]);
                  setAttInfo(null);
                  attSave.syncFromServer({ recorded: false, records: {}, remarks: {} }, { force: true });
                  attSave.exitEditMode();
                  if (nextDate && nextDate !== schoolToday) {
                    setAttDateWarning(
                      nextDate < schoolToday
                        ? `Teachers can only mark attendance for the current school date (${schoolToday}). Past dates are read-only; contact a school administrator for corrections.`
                        : `Teachers can only mark attendance for the current school date (${schoolToday}). Future dates are not permitted.`
                    );
                  } else {
                    setAttDateWarning(null);
                  }
                }}
              />
            </div>
            <div className="col-md-3">
              <Button
                variant="primary"
                className="w-100"
                disabled={!attClassId || attSave.isSaving}
                icon="bi-search"
                onClick={() => {
                  if (!confirmDiscardAttendance('Reload the register')) return;
                  void loadAttendanceSheet(attClassId, attDate);
                }}
              >
                Load Register
              </Button>
            </div>
          </div>

          {attDateWarning && (
            <div className="alert alert-warning d-flex align-items-center justify-content-between gap-2 mb-3" role="alert">
              <div>
                <i className="bi bi-exclamation-triangle-fill me-2" />
                {attDateWarning}
              </div>
              {attDate !== schoolToday && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setAttDate(schoolToday);
                    setAttDateWarning(null);
                    setAttStudents([]);
                    setAttInfo(null);
                  }}
                >
                  Jump to Today
                </Button>
              )}
            </div>
          )}

          {attInfo?.already_recorded && (
            <div
              className="p-3 rounded-3 mb-3 d-flex flex-wrap align-items-center justify-content-between gap-2"
              style={{ background: '#FFF8E1', border: '1px solid #FFE082' }}
            >
              <div>
                <i className="bi bi-shield-check text-success me-2 fs-5" />
                <strong>Attendance Already Recorded:</strong> {attInfo.present_count} Present,{' '}
                {attInfo.absent_count} Absent on {attDate}.
                {attInfo.recorded_by_name && (
                  <span className="ms-1 text-muted small">
                    (Saved by {attInfo.recorded_by_name}
                    {attInfo.updated_at ? ` at ${attInfo.updated_at.slice(11, 16)}` : ''})
                  </span>
                )}
              </div>
              {canMarkSelectedDate && (
                attIsEditing ? (
                  <Button
                    size="sm"
                    variant="outline"
                    icon="bi-x-circle"
                    disabled={attSave.isSaving}
                    onClick={attSave.cancelEdit}
                  >
                    Cancel Edit
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    icon="bi-pencil-square"
                    disabled={attSave.isSaving}
                    onClick={attSave.enterEditMode}
                  >
                    Edit Attendance
                  </Button>
                )
              )}
            </div>
          )}

          {attStudents.length > 0 && (
            <>
              {/* Quick Actions & Live Indicator */}
              <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3 p-2 bg-light border rounded">
                <div className="d-flex flex-wrap align-items-center gap-2">
                  <span className="small fw-semibold text-muted">Roll Call Count:</span>
                  <span className="badge bg-success-subtle text-success border border-success-subtle">
                    <i className="bi bi-check-circle-fill me-1" /> {presentCount} Present
                  </span>
                  <span className="badge bg-danger-subtle text-danger border border-danger-subtle">
                    <i className="bi bi-x-circle-fill me-1" /> {absentCount} Absent
                  </span>
                  <span className="badge bg-secondary-subtle text-dark border">
                    Total: {attStudents.length}
                  </span>
                  {canMarkSelectedDate && (
                    <SaveStateIndicator
                      status={attSave.status}
                      error={attSave.error}
                      lastSavedAt={attSave.lastSavedAt}
                    />
                  )}
                </div>
                <div className="d-flex gap-2">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={!attIsEditing || attSave.isSaving}
                    onClick={() => markAllStatus('Present')}
                  >
                    Mark All Present
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={!attIsEditing || attSave.isSaving}
                    onClick={() => markAllStatus('Absent')}
                  >
                    Mark All Absent
                  </Button>
                </div>
              </div>

              <div className="edu-table-wrap mb-3">
                <table className="edu-table">
                  <thead>
                    <tr>
                      <th style={{ width: '15%' }}>Admission No</th>
                      <th style={{ width: '30%' }}>Student Name</th>
                      <th style={{ width: '25%' }}>Status</th>
                      <th style={{ width: '30%' }}>Remarks</th>
                    </tr>
                  </thead>
                  <tbody>
                    {attStudents.map((s) => {
                      return (
                        <tr key={s.id}>
                          <td>
                            <Badge variant="blue">{s.admission_no}</Badge>
                          </td>
                          <td className="fw-bold">
                            {s.first_name} {s.last_name}
                          </td>
                          <td>
                            <select
                              className="edu-select py-1"
                              disabled={!attIsEditing || attSave.isSaving}
                              value={attMap[s.id] || 'Present'}
                              onChange={(e) =>
                                attSave.setDraft((prev) => ({
                                  ...prev,
                                  records: { ...prev.records, [s.id]: e.target.value },
                                }))
                              }
                            >
                              <option value="Present">Present</option>
                              <option value="Late">Late</option>
                              <option value="Absent">Absent</option>
                              <option value="Excused">Excused</option>
                              <option value="Sick">Sick</option>
                            </select>
                          </td>
                          <td>
                            <input
                              className="edu-input py-1"
                              placeholder="Optional note"
                              disabled={!attIsEditing || attSave.isSaving}
                              value={attRemarksMap[s.id] || ''}
                              onChange={(e) =>
                                attSave.setDraft((prev) => ({
                                  ...prev,
                                  remarks: { ...prev.remarks, [s.id]: e.target.value },
                                }))
                              }
                            />
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
                <div>
                  {canMarkSelectedDate && (
                    <SaveStateIndicator
                      status={attSave.status}
                      error={attSave.error}
                      lastSavedAt={attSave.lastSavedAt}
                    />
                  )}
                </div>
                <div className="d-flex justify-content-end gap-2">
                  {canMarkSelectedDate ? (
                    <>
                      {attInfo?.already_recorded && attIsEditing && (
                        <Button
                          variant="outline"
                          icon="bi-x-circle"
                          disabled={attSave.isSaving}
                          onClick={attSave.cancelEdit}
                        >
                          Cancel
                        </Button>
                      )}
                      {!attInfo?.already_recorded && (
                        <Button
                          variant="outline"
                          icon="bi-arrow-counterclockwise"
                          disabled={attSave.isSaving}
                          onClick={resetUnrecordedAttendance}
                        >
                          Reset to Present
                        </Button>
                      )}
                      <Button
                        variant={attInfo?.already_recorded && !attIsEditing ? 'outline' : 'accent'}
                        icon={
                          attInfo?.already_recorded && !attIsEditing
                            ? 'bi-lock-fill'
                            : 'bi-check2-circle'
                        }
                        disabled={!attIsEditing || attSave.isSaving || !attSave.isDirty}
                        aria-busy={attSave.isSaving}
                        onClick={saveAttendance}
                      >
                        {attSave.isSaving
                          ? 'Saving Attendance...'
                          : attInfo?.already_recorded
                          ? attIsEditing
                            ? 'Update Register Changes'
                            : 'Attendance Already Saved'
                          : 'Save Daily Attendance'}
                      </Button>
                    </>
                  ) : (
                    <span className="text-muted small align-self-center">
                      <i className="bi bi-lock-fill me-1" />
                      Read-only view — attendance can only be marked for {schoolToday}
                    </span>
                  )}
                </div>
              </div>
            </>
          )}
        </Card>
      )}

      {/* ── EXAM MARKS TAB ── */}
      {activeTab === 'results' && (
        <Card title="Enter Student Exam Marks" subtitle="Scores automatically compute ECZ grades">
          <div className="row g-2 align-items-end mb-4">
            <div className="col-md-3">
              <label className="edu-label">Assigned Class</label>
              <select
                className="edu-select"
                value={resClassId}
                onChange={(e) => {
                  const nextClass = e.target.value;
                  if (nextClass === resClassId) return;
                  if (!confirmDiscardResults('Switch class')) return;
                  setResClassId(nextClass);
                  setResSubjId('');
                  setResStudents([]);
                  setResOverallStatus('unrecorded');
                  setPendingResultsAutoEdit(false);
                  resultsSave.syncFromServer({ marks: {}, remarks: {} }, { force: true });
                  resultsSave.exitEditMode();
                }}
              >
                <option value="">-- Class --</option>
                {classes.map((c: any) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-3">
              <label className="edu-label">Assigned Subject</label>
              <select
                className="edu-select"
                value={resSubjId}
                onChange={(e) => {
                  const nextSubj = e.target.value;
                  if (nextSubj === resSubjId) return;
                  if (!confirmDiscardResults('Switch subject')) return;
                  setResSubjId(nextSubj);
                  setResStudents([]);
                  setResOverallStatus('unrecorded');
                  setPendingResultsAutoEdit(false);
                  resultsSave.syncFromServer({ marks: {}, remarks: {} }, { force: true });
                  resultsSave.exitEditMode();
                }}
                disabled={!resClassId}
              >
                <option value="">-- Subject --</option>
                {availableResSubjects.map((s: any) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-3">
              <label className="edu-label">Examination</label>
              <select
                className="edu-select"
                value={resExamId}
                onChange={(e) => {
                  const nextExam = e.target.value;
                  if (nextExam === resExamId) return;
                  if (!confirmDiscardResults('Switch examination')) return;
                  setResExamId(nextExam);
                  setResStudents([]);
                  setResOverallStatus('unrecorded');
                  setPendingResultsAutoEdit(false);
                  resultsSave.syncFromServer({ marks: {}, remarks: {} }, { force: true });
                  resultsSave.exitEditMode();
                }}
              >
                <option value="">-- Examination --</option>
                {exams.map((ex: any) => (
                  <option key={ex.id} value={ex.id}>
                    {ex.name} {ex.start_date ? `(${ex.start_date})` : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-3">
              <Button
                variant="primary"
                className="w-100"
                disabled={!resClassId || !resSubjId || !resExamId || resultsSave.isSaving}
                icon="bi-search"
                onClick={() => {
                  if (!confirmDiscardResults('Reload student marks')) return;
                  void loadResultsSheet();
                }}
              >
                Load Students
              </Button>
            </div>
          </div>

          {resStudents.length > 0 && (
            <>
              <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3 p-2 bg-light border rounded">
                <div className="d-flex flex-wrap align-items-center gap-2">
                  <span className="small fw-bold">Submission Status:</span>
                  <Badge
                    variant={
                      resOverallStatus === 'published'
                        ? 'success'
                        : resOverallStatus === 'submitted'
                        ? 'mustard'
                        : 'neutral'
                    }
                  >
                    {resOverallStatus.toUpperCase()}
                  </Badge>
                  <Badge variant="blue">Scale: {resScaleLabel}</Badge>
                  {resOverallStatus === 'submitted' && (
                    <span className="small text-muted fst-italic">
                      Submitted for Administrator Approval (Read-Only)
                    </span>
                  )}
                  {resOverallStatus === 'published' && (
                    <span className="small text-success fst-italic">
                      Approved & Published to Students / Parents (Read-Only)
                    </span>
                  )}
                  {!resultsLocked && (
                    <SaveStateIndicator
                      status={resultsSave.status}
                      error={resultsSave.error}
                      lastSavedAt={resultsSave.lastSavedAt}
                    />
                  )}
                </div>
                {!resultsLocked && (
                  <div className="d-flex flex-wrap gap-2">
                    {!resultsIsEditing ? (
                      <>
                        <Button
                          variant="outline"
                          icon="bi-pencil-square"
                          disabled={resultsSave.isSaving}
                          onClick={resultsSave.enterEditMode}
                        >
                          Edit Marks
                        </Button>
                        {resOverallStatus === 'draft' && (
                          <Button
                            variant="accent"
                            icon="bi-send-check-fill"
                            disabled={resultsSave.isSaving}
                            aria-busy={
                              resultsSave.isSaving && activeResultsAction === 'submit_for_approval'
                            }
                            onClick={() => saveResults('submit_for_approval')}
                          >
                            {resultsSave.isSaving && activeResultsAction === 'submit_for_approval'
                              ? 'Submitting...'
                              : 'Submit for Approval'}
                          </Button>
                        )}
                      </>
                    ) : (
                      <>
                        <Button
                          variant="outline"
                          icon="bi-x-circle"
                          disabled={resultsSave.isSaving}
                          onClick={() => {
                            if (resOverallStatus === 'draft') {
                              resultsSave.cancelEdit();
                            } else {
                              resultsSave.resetToSaved();
                            }
                          }}
                        >
                          Cancel
                        </Button>
                        <Button
                          variant="outline"
                          icon="bi-save"
                          disabled={resultsSave.isSaving || !resultsSave.isDirty}
                          aria-busy={resultsSave.isSaving && activeResultsAction === 'save_draft'}
                          onClick={() => saveResults('save_draft')}
                        >
                          {resultsSave.isSaving && activeResultsAction === 'save_draft'
                            ? 'Saving Draft...'
                            : 'Save as Draft'}
                        </Button>
                        <Button
                          variant="accent"
                          icon="bi-send-check-fill"
                          disabled={
                            resultsSave.isSaving ||
                            (!resultsSave.isDirty && resOverallStatus !== 'draft')
                          }
                          aria-busy={
                            resultsSave.isSaving && activeResultsAction === 'submit_for_approval'
                          }
                          onClick={() => saveResults('submit_for_approval')}
                        >
                          {resultsSave.isSaving && activeResultsAction === 'submit_for_approval'
                            ? 'Submitting...'
                            : 'Submit for Approval'}
                        </Button>
                      </>
                    )}
                  </div>
                )}
              </div>

              <div className="edu-table-wrap mb-3">
                <table className="edu-table">
                  <thead>
                    <tr>
                      <th style={{ width: '13%' }}>Admission No</th>
                      <th style={{ width: '23%' }}>Student Name</th>
                      <th style={{ width: '16%' }}>Score (0 - 100%)</th>
                      <th style={{ width: '20%' }}>ECZ Grade & Description</th>
                      <th style={{ width: '28%' }}>Performance Remarks</th>
                    </tr>
                  </thead>
                  <tbody>
                    {resStudents.map((s) => (
                      <tr key={s.id}>
                        <td>{s.admission_no}</td>
                        <td className="fw-bold">
                          {s.first_name} {s.last_name}
                        </td>
                        <td style={{ maxWidth: 140 }}>
                          <input
                            type="number"
                            min={0}
                            max={100}
                            className="edu-input py-1"
                            disabled={!resultsIsEditing || resultsSave.isSaving}
                            value={marksMap[s.id] ?? ''}
                            onChange={(e) =>
                              resultsSave.setDraft((prev) => ({
                                ...prev,
                                marks: { ...prev.marks, [s.id]: e.target.value },
                              }))
                            }
                          />
                        </td>
                        <td>
                          <div className="d-flex align-items-center gap-2">
                            <Badge variant="mustard">{s.grade}</Badge>
                            {s.grade_description && s.grade_description !== '—' && (
                              <span className="small text-muted">{s.grade_description}</span>
                            )}
                          </div>
                        </td>
                        <td>
                          <input
                            className="edu-input py-1"
                            placeholder="Student remarks"
                            disabled={!resultsIsEditing || resultsSave.isSaving}
                            value={resRemarksMap[s.id] ?? ''}
                            onChange={(e) =>
                              resultsSave.setDraft((prev) => ({
                                ...prev,
                                remarks: { ...prev.remarks, [s.id]: e.target.value },
                              }))
                            }
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {!resultsLocked && resultsSave.error && (
                <div className="d-flex justify-content-end">
                  <SaveStateIndicator
                    status={resultsSave.status}
                    error={resultsSave.error}
                    lastSavedAt={resultsSave.lastSavedAt}
                  />
                </div>
              )}
            </>
          )}
        </Card>
      )}

      {/* ── ASSIGNMENTS TAB ── */}
      {activeTab === 'assignments' && (
        <div className="row g-4">
          <div className="col-lg-5">
            <Card title="Create Assignment" subtitle="Publish coursework with optional file attachments (up to 10MB)">
              <form onSubmit={handleCreateAssignment}>
                <FormField label="Assignment Title" required>
                  <input
                    className="edu-input"
                    value={assignForm.title}
                    onChange={(e) => setAssignForm({ ...assignForm, title: e.target.value })}
                    placeholder="e.g. Algebra Quadratic Equations Worksheet"
                    required
                  />
                </FormField>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Assigned Class" required>
                      <select
                        className="edu-select"
                        value={assignForm.class_id}
                        onChange={(e) => {
                          setAssignForm({ ...assignForm, class_id: e.target.value, subject_id: '' });
                        }}
                        required
                      >
                        <option value="">-- Class --</option>
                        {classes.map((c: any) => (
                          <option key={c.id} value={c.id}>
                            {c.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Assigned Subject" required>
                      <select
                        className="edu-select"
                        value={assignForm.subject_id}
                        onChange={(e) =>
                          setAssignForm({ ...assignForm, subject_id: e.target.value })
                        }
                        disabled={!assignForm.class_id}
                        required
                      >
                        <option value="">-- Subject --</option>
                        {availableAssignSubjects.map((s: any) => (
                          <option key={s.id} value={s.id}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                </div>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Assignment Date" required>
                      <input
                        type="date"
                        className="edu-input"
                        value={assignForm.assignment_date}
                        onChange={(e) => setAssignForm({ ...assignForm, assignment_date: e.target.value })}
                        required
                      />
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Submission Deadline" required>
                      <input
                        type="date"
                        className="edu-input"
                        value={assignForm.due_date}
                        onChange={(e) => setAssignForm({ ...assignForm, due_date: e.target.value })}
                        required
                      />
                    </FormField>
                  </div>
                </div>
                <FormField label="Instructions & Description" required>
                  <textarea
                    rows={3}
                    className="edu-textarea"
                    value={assignForm.description}
                    onChange={(e) =>
                      setAssignForm({ ...assignForm, description: e.target.value })
                    }
                    placeholder="Provide detailed instructions or rubric..."
                    required
                  />
                </FormField>
                <div className="row g-2 mb-2">
                  <div className="col-6">
                    <FormField label="Max Marks">
                      <input
                        type="number"
                        min={1}
                        max={1000}
                        className="edu-input"
                        value={assignForm.max_marks}
                        onChange={(e) => setAssignForm({ ...assignForm, max_marks: e.target.value })}
                      />
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Max File Size (MB)">
                      <input
                        type="number"
                        min={1}
                        max={50}
                        className="edu-input"
                        value={assignForm.max_file_size_mb}
                        onChange={(e) => setAssignForm({ ...assignForm, max_file_size_mb: e.target.value })}
                      />
                    </FormField>
                  </div>
                </div>
                <div className="d-flex flex-wrap gap-3 mb-3 small">
                  <label className="d-inline-flex align-items-center gap-1.5" style={{ cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={assignForm.allow_resubmission}
                      onChange={(e) => setAssignForm({ ...assignForm, allow_resubmission: e.target.checked })}
                    />
                    <span>Allow Resubmission</span>
                  </label>
                  <label className="d-inline-flex align-items-center gap-1.5" style={{ cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={assignForm.allow_late_submission}
                      onChange={(e) => setAssignForm({ ...assignForm, allow_late_submission: e.target.checked })}
                    />
                    <span>Allow Late</span>
                  </label>
                  <label className="d-inline-flex align-items-center gap-1.5" style={{ cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={assignForm.allow_zip}
                      onChange={(e) => setAssignForm({ ...assignForm, allow_zip: e.target.checked })}
                    />
                    <span>Allow ZIP</span>
                  </label>
                </div>
                <FormField label="Attachment (PDF, DOCX, DOC, PNG, JPG — max 10MB)">
                  <input
                    type="file"
                    className="edu-input"
                    accept=".pdf,.doc,.docx,.png,.jpg,.jpeg,.txt"
                    onChange={(e) => setAssignFile(e.target.files?.[0] || null)}
                  />
                  {assignFile && (
                    <div className="d-flex align-items-center justify-content-between mt-1 p-2 bg-light rounded border">
                      <span className="small text-truncate me-2">
                        <i className="bi bi-paperclip me-1" />
                        {assignFile.name} ({(assignFile.size / 1024 / 1024).toFixed(2)} MB)
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-link text-danger p-0 text-decoration-none"
                        onClick={() => setAssignFile(null)}
                      >
                        Remove
                      </button>
                    </div>
                  )}
                </FormField>
                {savingAssign && uploadProgress !== null && (
                  <div className="mb-3">
                    <div className="d-flex justify-content-between small text-muted mb-1">
                      <span>Uploading attachment to private storage...</span>
                      <span>{uploadProgress}%</span>
                    </div>
                    <div className="progress" style={{ height: 6 }}>
                      <div
                        className="progress-bar bg-primary"
                        role="progressbar"
                        style={{ width: `${uploadProgress}%` }}
                        aria-valuenow={uploadProgress}
                        aria-valuemin={0}
                        aria-valuemax={100}
                      />
                    </div>
                  </div>
                )}
                <Button type="submit" variant="accent" className="w-100" icon="bi-send-fill" disabled={savingAssign}>
                  {savingAssign ? 'Publishing Assignment...' : 'Publish Assignment'}
                </Button>
              </form>
            </Card>
          </div>
          <div className="col-lg-7">
            <Card title="My Published Assignments & Submissions" subtitle="Only assignments authored by you appear here">
              <DataTable
                rows={assignments}
                columns={[
                  {
                    header: 'Title & Description',
                    render: (a) => (
                      <div>
                        <div className="fw-bold text-dark">{a.title}</div>
                        {a.description && <div className="small text-muted">{a.description}</div>}
                        <div className="small text-secondary mt-1">
                          <i className="bi bi-person me-1" />
                          {a.teacher_name || `${data?.teacher?.first_name || ''} ${data?.teacher?.last_name || ''}`.trim() || 'You'}
                        </div>
                      </div>
                    ),
                  },
                  { header: 'Class / Subject', render: (a) => `${a.class_name} • ${a.subject_name}` },
                  {
                    header: 'Deadline',
                    render: (a) => {
                      const dl = getDeadlineStatus(a.deadline);
                      return <Badge variant={dl.variant}>{dl.label}</Badge>;
                    },
                  },
                  {
                    header: 'Attachment',
                    render: (a) =>
                      a.has_attachment ? (
                        <a
                          href={`/api/assignments/${a.id}/attachment`}
                          download
                          className="edu-btn edu-btn-outline edu-btn-sm"
                          title={a.attachment_name || 'Download'}
                        >
                          <i className="bi bi-paperclip" /> File
                        </a>
                      ) : (
                        <span className="text-muted small">None</span>
                      ),
                  },
                  {
                    header: 'Submissions',
                    render: (a) => (
                      <div className="d-flex flex-column gap-1">
                        <div className="d-flex flex-wrap gap-1" style={{ fontSize: '0.72rem' }}>
                          <Badge variant="blue">
                            {a.submissions_count ?? 0}/{a.total_students ?? 0} Sent
                          </Badge>
                          {(a.pending_count ?? 0) > 0 && (
                            <Badge variant="mustard">{a.pending_count} Pending</Badge>
                          )}
                          {(a.graded_count ?? 0) > 0 && (
                            <Badge variant="success">{a.graded_count} Graded</Badge>
                          )}
                        </div>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={async () => {
                            const res = await apiFetch(`/api/teacher/submissions/${a.id}`);
                            setSubsModal(res);
                          }}
                        >
                          Manage &amp; Grade
                        </Button>
                      </div>
                    ),
                  },
                ]}
              />
            </Card>
          </div>
        </div>
      )}

      {/* ── CLASSROOM NOTES TAB ── */}
      {activeTab === 'notes' && (
        <div className="row g-4">
          <div className="col-lg-5">
            <Card
              title="Upload Classroom Notes"
              subtitle="Share lesson notes with your assigned classes (PDF, DOC/DOCX, PPT/PPTX, JPG, PNG)"
            >
              <form onSubmit={handleCreateNote}>
                <FormField label="Note Title" required>
                  <input
                    className="edu-input"
                    value={noteForm.title}
                    onChange={(e) => setNoteForm({ ...noteForm, title: e.target.value })}
                    placeholder="e.g. Week 4 — Quadratic Equations Summary"
                    required
                  />
                </FormField>
                <FormField label="Topic / Chapter (Optional)">
                  <input
                    className="edu-input"
                    value={noteForm.topic}
                    onChange={(e) => setNoteForm({ ...noteForm, topic: e.target.value })}
                    placeholder="e.g. Chapter 3: Algebra"
                  />
                </FormField>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Assigned Class" required>
                      <select
                        className="edu-select"
                        value={noteForm.class_id}
                        onChange={(e) =>
                          setNoteForm({ ...noteForm, class_id: e.target.value, subject_id: '' })
                        }
                        required
                      >
                        <option value="">-- Class --</option>
                        {classes.map((c: any) => (
                          <option key={c.id} value={c.id}>
                            {c.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Assigned Subject" required>
                      <select
                        className="edu-select"
                        value={noteForm.subject_id}
                        onChange={(e) => setNoteForm({ ...noteForm, subject_id: e.target.value })}
                        disabled={!noteForm.class_id}
                        required
                      >
                        <option value="">-- Subject --</option>
                        {availableNoteSubjects.map((s: any) => (
                          <option key={s.id} value={s.id}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                </div>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Publication Date">
                      <input
                        type="date"
                        className="edu-input"
                        value={noteForm.publication_date}
                        onChange={(e) =>
                          setNoteForm({ ...noteForm, publication_date: e.target.value })
                        }
                      />
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Visibility">
                      <select
                        className="edu-select"
                        value={noteForm.is_published ? 'published' : 'draft'}
                        onChange={(e) =>
                          setNoteForm({ ...noteForm, is_published: e.target.value === 'published' })
                        }
                      >
                        <option value="published">Published (Visible to Class)</option>
                        <option value="draft">Draft (Private)</option>
                      </select>
                    </FormField>
                  </div>
                </div>
                <FormField label="Lesson Description / Notes Summary">
                  <textarea
                    rows={3}
                    className="edu-textarea"
                    value={noteForm.description}
                    onChange={(e) => setNoteForm({ ...noteForm, description: e.target.value })}
                    placeholder="Key takeaways, board summary, or reading instructions..."
                  />
                </FormField>
                <FormField label="Attachment (PDF, DOC, DOCX, PPT, PPTX, JPG, PNG — max 15MB)">
                  <input
                    type="file"
                    className="edu-input"
                    accept=".pdf,.doc,.docx,.ppt,.pptx,.jpg,.jpeg,.png"
                    onChange={(e) => setNoteFile(e.target.files?.[0] || null)}
                  />
                  {noteFile && (
                    <div className="d-flex align-items-center justify-content-between mt-1 p-2 bg-light rounded border small">
                      <span className="text-truncate me-2">
                        <i className="bi bi-paperclip me-1" />
                        {noteFile.name} ({formatFileSize(noteFile.size)})
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-link text-danger p-0 text-decoration-none"
                        onClick={() => setNoteFile(null)}
                      >
                        Remove
                      </button>
                    </div>
                  )}
                </FormField>
                {savingNote && uploadProgress !== null && (
                  <div className="mb-3">
                    <div className="d-flex justify-content-between small text-muted mb-1">
                      <span>Uploading to private storage...</span>
                      <span>{uploadProgress}%</span>
                    </div>
                    <div className="progress" style={{ height: 6 }}>
                      <div
                        className="progress-bar bg-primary"
                        role="progressbar"
                        style={{ width: `${uploadProgress}%` }}
                        aria-valuenow={uploadProgress}
                        aria-valuemin={0}
                        aria-valuemax={100}
                      />
                    </div>
                  </div>
                )}
                <Button
                  type="submit"
                  variant="accent"
                  className="w-100"
                  icon="bi-journal-plus"
                  disabled={savingNote}
                >
                  {savingNote ? 'Uploading Note...' : 'Upload Classroom Note'}
                </Button>
              </form>
            </Card>
          </div>

          <div className="col-lg-7">
            <Card
              title="My Uploaded Classroom Notes"
              subtitle="Only classroom notes authored by you appear here"
            >
              {classroomNotes.length === 0 ? (
                <div className="text-center py-5 text-muted">
                  <i className="bi bi-journal-bookmark fs-1 d-block mb-2 opacity-50" />
                  <div className="fw-semibold">No Classroom Notes Uploaded Yet</div>
                  <div className="small">
                    Upload your first classroom note using the form to share lesson notes with your students.
                  </div>
                </div>
              ) : (
                <DataTable
                  rows={classroomNotes}
                  columns={[
                    {
                      header: 'Note Details',
                      render: (n) => (
                        <div>
                          <div className="fw-bold text-dark">
                            {n.title}{' '}
                            {!n.is_published && <Badge variant="mustard">Draft</Badge>}
                            {n.is_archived && <Badge variant="neutral">Archived</Badge>}
                          </div>
                          {n.topic && <div className="small text-primary">Topic: {n.topic}</div>}
                          {n.description && <div className="small text-muted">{n.description}</div>}
                          <div className="small text-secondary mt-1">
                            <i className="bi bi-person me-1" />
                            {n.teacher_name || 'You'}
                          </div>
                        </div>
                      ),
                    },
                    { header: 'Class / Subject', render: (n) => `${n.class_name} • ${n.subject_name}` },
                    {
                      header: 'Date',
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
                      header: 'Actions',
                      render: (n) => (
                        <div className="d-flex flex-wrap gap-1">
                          {n.has_attachment && (
                            <a
                              href={`/api/notes/${n.id}/download`}
                              className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                              title="Download attachment"
                            >
                              <i className="bi bi-download" />
                            </a>
                          )}
                          <Button
                            size="sm"
                            variant="outline"
                            title="Edit note"
                            onClick={() => {
                              setEditingNote({ ...n });
                              setEditNoteFile(null);
                            }}
                          >
                            <i className="bi bi-pencil" />
                          </Button>
                          <Button
                            size="sm"
                            variant={n.is_archived ? 'primary' : 'outline'}
                            title={n.is_archived ? 'Restore note' : 'Archive note'}
                            onClick={() => handleArchiveNote(n.id, n.is_archived)}
                          >
                            <i className={`bi ${n.is_archived ? 'bi-arrow-clockwise' : 'bi-archive'}`} />
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            title="Delete note"
                            onClick={() => handleDeleteNote(n.id)}
                          >
                            <i className="bi bi-trash text-danger" />
                          </Button>
                        </div>
                      ),
                    },
                  ]}
                />
              )}
            </Card>
          </div>
        </div>
      )}

      {/* ── MATERIALS TAB ── */}
      {activeTab === 'materials' && (
        <div className="row g-4">
          <div className="col-lg-5">
            <Card title="Upload Study Material" subtitle="Scoped to your assigned classes and subjects">
              <form onSubmit={handleMaterialUpload}>
                <FormField label="Material Title" required>
                  <input
                    className="edu-input"
                    value={matTitle}
                    onChange={(e) => setMatTitle(e.target.value)}
                    placeholder="e.g. Geometry Revision Notes"
                    required
                  />
                </FormField>
                <div className="row g-2">
                  <div className="col-6">
                    <FormField label="Assigned Class" required>
                      <select
                        className="edu-select"
                        value={matClassId}
                        onChange={(e) => {
                          setMatClassId(e.target.value);
                          setMatSubjId('');
                        }}
                        required
                      >
                        <option value="">-- Class --</option>
                        {classes.map((c: any) => (
                          <option key={c.id} value={c.id}>
                            {c.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                  <div className="col-6">
                    <FormField label="Assigned Subject" required>
                      <select
                        className="edu-select"
                        value={matSubjId}
                        onChange={(e) => setMatSubjId(e.target.value)}
                        disabled={!matClassId}
                        required
                      >
                        <option value="">-- Subject --</option>
                        {availableMatSubjects.map((s: any) => (
                          <option key={s.id} value={s.id}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  </div>
                </div>
                <FormField label="Description" required>
                  <textarea
                    rows={2}
                    className="edu-textarea"
                    value={matDesc}
                    onChange={(e) => setMatDesc(e.target.value)}
                    placeholder="Brief description or chapter syllabus..."
                    required
                  />
                </FormField>
                <FormField label="Document File (PDF, DOCX, PPTX, Image — max 15MB)" required>
                  <input
                    type="file"
                    className="edu-input"
                    accept=".pdf,.doc,.docx,.ppt,.pptx,.jpg,.jpeg,.png,.txt"
                    onChange={(e) => setMatFile(e.target.files?.[0] || null)}
                    required
                  />
                  {matFile && (
                    <div className="d-flex align-items-center justify-content-between mt-1 p-2 bg-light rounded border small">
                      <span className="text-truncate me-2">
                        <i className="bi bi-paperclip me-1" />
                        {matFile.name} ({formatFileSize(matFile.size)})
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm btn-link text-danger p-0 text-decoration-none"
                        onClick={() => setMatFile(null)}
                      >
                        Remove
                      </button>
                    </div>
                  )}
                </FormField>
                {savingMat && uploadProgress !== null && (
                  <div className="mb-3">
                    <div className="d-flex justify-content-between small text-muted mb-1">
                      <span>Uploading to private storage...</span>
                      <span>{uploadProgress}%</span>
                    </div>
                    <div className="progress" style={{ height: 6 }}>
                      <div
                        className="progress-bar bg-primary"
                        role="progressbar"
                        style={{ width: `${uploadProgress}%` }}
                        aria-valuenow={uploadProgress}
                        aria-valuemin={0}
                        aria-valuemax={100}
                      />
                    </div>
                  </div>
                )}
                <Button type="submit" variant="accent" className="w-100" icon="bi-upload" disabled={savingMat}>
                  {savingMat ? 'Uploading Material...' : 'Upload Material'}
                </Button>
              </form>
            </Card>
          </div>
          <div className="col-lg-7">
            <Card title="My Study Materials" subtitle="Only study materials uploaded by you appear here">
              <DataTable
                rows={materials}
                columns={[
                  {
                    header: 'Title & Description',
                    render: (m) => (
                      <div>
                        <span className="fw-bold">{m.title}</span>
                        {m.is_archived && <span className="badge bg-secondary ms-1">Archived</span>}
                        <div className="small text-muted">{m.description}</div>
                        <div className="small text-secondary mt-1">
                          <i className="bi bi-person me-1" />
                          {m.teacher_name || 'You'}
                        </div>
                      </div>
                    ),
                  },
                  { header: 'Class / Subject', render: (m) => `${m.class_name} • ${m.subject_name}` },
                  {
                    header: 'Deadline',
                    render: () => <Badge variant="neutral">No deadline</Badge>,
                  },
                  {
                    header: 'Actions',
                    render: (m) => (
                      <div className="d-flex gap-1">
                        <a
                          href={`/api/materials/${m.id}/download`}
                          className="edu-btn edu-btn-outline edu-btn-sm"
                          download
                        >
                          <i className="bi bi-download" /> Download
                        </a>
                        <Button
                          size="sm"
                          variant={m.is_archived ? 'primary' : 'outline'}
                          title={m.is_archived ? 'Restore material' : 'Archive material'}
                          onClick={() => handleArchiveMaterial(m.id, m.is_archived)}
                        >
                          <i className={`bi ${m.is_archived ? 'bi-arrow-clockwise' : 'bi-archive'}`} />
                        </Button>
                      </div>
                    ),
                  },
                ]}
              />
            </Card>
          </div>
        </div>
      )}

      {/* Edit Classroom Note Modal */}
      <Modal
        open={Boolean(editingNote)}
        title="Edit Classroom Note"
        onClose={() => {
          setEditingNote(null);
          setEditNoteFile(null);
        }}
      >
        {editingNote && (
          <form onSubmit={handleUpdateNote}>
            <FormField label="Note Title" required>
              <input
                className="edu-input"
                value={editingNote.title || ''}
                onChange={(e) => setEditingNote({ ...editingNote, title: e.target.value })}
                required
              />
            </FormField>
            <FormField label="Topic / Chapter">
              <input
                className="edu-input"
                value={editingNote.topic || ''}
                onChange={(e) => setEditingNote({ ...editingNote, topic: e.target.value })}
              />
            </FormField>
            <FormField label="Description">
              <textarea
                rows={3}
                className="edu-textarea"
                value={editingNote.description || ''}
                onChange={(e) => setEditingNote({ ...editingNote, description: e.target.value })}
              />
            </FormField>
            <div className="row g-2">
              <div className="col-6">
                <FormField label="Publication Date">
                  <input
                    type="date"
                    className="edu-input"
                    value={editingNote.publication_date || ''}
                    onChange={(e) =>
                      setEditingNote({ ...editingNote, publication_date: e.target.value })
                    }
                  />
                </FormField>
              </div>
              <div className="col-6">
                <FormField label="Visibility">
                  <select
                    className="edu-select"
                    value={editingNote.is_published ? 'published' : 'draft'}
                    onChange={(e) =>
                      setEditingNote({
                        ...editingNote,
                        is_published: e.target.value === 'published',
                      })
                    }
                  >
                    <option value="published">Published</option>
                    <option value="draft">Draft</option>
                  </select>
                </FormField>
              </div>
            </div>
            <FormField label="Replace Attachment (Optional)">
              <input
                type="file"
                className="edu-input"
                accept=".pdf,.doc,.docx,.ppt,.pptx,.jpg,.jpeg,.png"
                onChange={(e) => setEditNoteFile(e.target.files?.[0] || null)}
              />
            </FormField>
            <div className="d-flex justify-content-end gap-2 mt-3">
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  setEditingNote(null);
                  setEditNoteFile(null);
                }}
              >
                Cancel
              </Button>
              <Button type="submit" variant="accent" disabled={savingNote}>
                {savingNote ? 'Saving...' : 'Save Changes'}
              </Button>
            </div>
          </form>
        )}
      </Modal>

      {/* ── ANNOUNCEMENTS TAB ── */}
      {activeTab === 'announcements' && (
        <Card
          title="School Announcements"
          subtitle="Official administrative memos and class notices published by administration"
        >
          {announcements.length === 0 ? (
            <div className="text-muted small p-4 text-center">No announcements have been published yet.</div>
          ) : (
            <div className="d-flex flex-column gap-3">
              {announcements.map((ann: any) => (
                <div
                  key={ann.id}
                  className="p-3 rounded-3 border"
                  style={{ background: 'var(--color-surface)' }}
                >
                  <div className="d-flex justify-content-between align-items-start mb-2">
                    <div>
                      <h5 className="mb-0 fw-bold text-primary">{ann.title}</h5>
                      <span className="small text-muted">
                        Published: {ann.created_at ? new Date(ann.created_at).toLocaleDateString() : '—'}
                      </span>
                    </div>
                    {ann.priority && ann.priority !== 'Normal' && (
                      <Badge variant="mustard">{ann.priority}</Badge>
                    )}
                  </div>
                  <div className="edu-body mb-0" style={{ whiteSpace: 'pre-line' }}>
                    {ann.message}
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>
      )}

      {/* ── Academic Calendar Tab ── */}
      {!loading && activeTab === 'calendar' && (
        <AcademicCalendarPanel
          title="Academic Calendar"
          subtitle="School events, class activities, exams, and assignment deadlines"
        />
      )}

      {/* ── Physical Library Inventory Tab (Authorized Librarians Only) ── */}
      {!loading && activeTab === 'library' && (user?.is_librarian || user?.has_library_access) && (
        <LibraryInventoryPanel
          schoolName={school?.name || 'SchoolStacks Library'}
          canManageLibrarians={false}
        />
      )}

      {/* ── My Profile Tab ── */}
      {!loading && activeTab === 'profile' && (
        <UnifiedProfilePanel readOnly onProfileSaved={loadOverview} />
      )}

      {/* ── Submissions & Grading Modal ── */}
      <TeacherSubmissionsModal
        subsModal={subsModal}
        onClose={() => setSubsModal(null)}
        onUpdated={(fresh) => setSubsModal(fresh)}
        onRefreshOverview={loadOverview}
      />
    </AppLayout>
  );
};
