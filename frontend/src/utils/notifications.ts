import { apiFetch } from '../services/api';

export interface NotificationItem {
  id: number;
  message: string;
  type?: string | null;
  is_read: boolean;
  created_at?: string | null;
  target_url?: string | null;
  target_type?: string | null;
  target_id?: number | null;
  entity_type?: string | null;
  entity_id?: number | null;
  destination?: string | null;
  destination_params?: Record<string, string | number>;
  category?: string | null;
  fallback_used?: boolean;
  resolution_source?: 'structured' | 'legacy_text' | 'fallback';
}

export interface NotificationListResponse {
  notifications: NotificationItem[];
  unread_notifications?: number;
}

export interface NotificationReadResponse {
  message: string;
  notification?: NotificationItem;
  target_url?: string;
  unread_notifications?: number;
}

export function getRoleFallbackUrl(role?: string | null): string {
  switch ((role || '').toLowerCase()) {
    case 'superadmin':
      return '/superadmin';
    case 'admin':
      return '/admin/dashboard';
    case 'teacher':
      return '/teacher/dashboard';
    case 'student':
      return '/student/dashboard';
    case 'parent':
      return '/parent/dashboard';
    default:
      return '/portal';
  }
}

/**
 * Defense-in-depth client check ensuring notification navigation never redirects
 * to external origins, protocol-relative URLs, or javascript:/data: schemes.
 */
export function isSafeInternalUrl(url?: string | null): boolean {
  if (!url || typeof url !== 'string') return false;
  const trimmed = url.trim();
  if (!trimmed.startsWith('/')) return false;
  if (trimmed.startsWith('//') || trimmed.includes('\\')) return false;
  const pathOnly = trimmed.split('?')[0].split('#')[0];
  if (pathOnly.includes(':') || pathOnly.split('/').includes('..')) return false;
  return true;
}

export function resolveSafeClientTargetUrl(
  candidateUrl?: string | null,
  role?: string | null
): string {
  if (isSafeInternalUrl(candidateUrl)) {
    return candidateUrl!.trim();
  }
  return getRoleFallbackUrl(role);
}

export function getNotificationVisualMeta(type?: string | null, category?: string | null): {
  icon: string;
  label: string;
} {
  const t = (type || '').toLowerCase();
  if (t.startsWith('assignment')) {
    return { icon: 'bi-clipboard2-check-fill', label: category || 'Assignment' };
  }
  if (t === 'exam' || t === 'result' || t === 'report_card' || t === 'exam_approval') {
    return { icon: 'bi-award-fill', label: category || 'Exam Results' };
  }
  if (t === 'exam_reminder' || t === 'calendar_reminder' || t === 'calendar') {
    return { icon: 'bi-calendar-event-fill', label: category || 'Calendar' };
  }
  if (t === 'fee' || t === 'payment' || t === 'fee_reminder') {
    return { icon: 'bi-cash-coin', label: category || 'Fees & Payments' };
  }
  if (t === 'announcement') {
    return { icon: 'bi-megaphone-fill', label: category || 'Announcement' };
  }
  if (t === 'attendance') {
    return { icon: 'bi-calendar2-check-fill', label: category || 'Attendance' };
  }
  if (t.startsWith('library')) {
    return { icon: 'bi-book-half', label: category || 'Library' };
  }
  if (t === 'material') {
    return { icon: 'bi-folder-symlink-fill', label: category || 'Study Materials' };
  }
  if (t === 'subscription_expiry_warning' || t === 'subscription' || t === 'billing') {
    return { icon: 'bi-stars', label: category || 'Subscription' };
  }
  if (t.includes('reconciliation')) {
    return { icon: 'bi-check2-square', label: category || 'Reconciliation' };
  }
  if (t === 'readiness' || t === 'system' || t === 'config') {
    return { icon: 'bi-shield-check', label: category || 'Readiness' };
  }
  return { icon: 'bi-bell-fill', label: category || 'Notification' };
}

export const NOTIFICATIONS_SYNC_EVENT = 'schoolstacks:notifications-changed';

export interface NotificationSyncDetail {
  id?: number;
  allRead?: boolean;
}

export function emitNotificationsChanged(detail: NotificationSyncDetail): void {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent<NotificationSyncDetail>(NOTIFICATIONS_SYNC_EVENT, { detail }));
  }
}

export async function markNotificationReadAndResolve(
  note: NotificationItem,
  role?: string | null
): Promise<{ targetUrl: string; unreadCount?: number; updatedNote: NotificationItem }> {
  if (!note.is_read) {
    const res = await apiFetch<NotificationReadResponse>(`/api/notifications/${note.id}/read`, {
      method: 'POST',
    });
    const resolvedUrl = resolveSafeClientTargetUrl(
      res.target_url || res.notification?.target_url || note.target_url,
      role
    );
    const updatedNote: NotificationItem = {
      ...note,
      ...(res.notification || {}),
      is_read: true,
      target_url: resolvedUrl,
    };
    return {
      targetUrl: resolvedUrl,
      unreadCount: typeof res.unread_notifications === 'number' ? res.unread_notifications : undefined,
      updatedNote,
    };
  }

  const resolvedUrl = resolveSafeClientTargetUrl(note.target_url, role);
  return {
    targetUrl: resolvedUrl,
    updatedNote: { ...note, target_url: resolvedUrl },
  };
}
