export interface UserInfo {
  id: number;
  username: string;
  first_name?: string;
  middle_name?: string;
  last_name?: string;
  full_name?: string;
  identifier?: string;
  email: string | null;
  phone?: string | null;
  dob?: string | null;
  gender?: string;
  street_address?: string;
  city?: string;
  country?: string;
  date_of_entry?: string | null;
  has_avatar?: boolean;
  avatar_url?: string | null;
  role: 'superadmin' | 'admin' | 'teacher' | 'student' | 'parent';
  is_librarian?: boolean;
  has_library_access?: boolean;
  school_id: number | null;
  school_name?: string | null;
  student_id: number | null;
  account_status?: string;
  is_verified: boolean;
  must_change_password?: boolean;
}

export interface SchoolInfo {
  id: number;
  name: string;
  subdomain: string;
  email: string;
  phone: string | null;
  address: string | null;
  plan: 'free' | 'starter' | 'growth' | 'enterprise';
  billing_cycle: 'monthly' | 'yearly';
  currency?: string;
  boarding_enabled?: boolean;
  is_active: boolean;
  on_trial: boolean;
  subscription_active: boolean;
  trial_ends_at: string | null;
  subscription_ends_at: string | null;
}

export interface BootstrapPayload {
  authenticated: boolean;
  csrf_token: string;
  user: UserInfo | null;
  school: SchoolInfo | null;
  schools: Array<{ id: number; name: string; subdomain: string }>;
  unread_notifications: number;
  pricing: {
    prices: Record<string, { name: string; amount_monthly: number; amount_yearly: number; currency: string }>;
    limits: Record<string, { students: number | null; teachers: number | null }>;
    features: Record<string, string[]>;
    simulator_enabled: boolean;
  };
}

export class ApiError extends Error {
  status: number;
  subscriptionExpired?: boolean;
  code?: string;
  data?: any;
  payload?: Record<string, any>;
  requires_override?: boolean;
  conflict_class?: string;

  constructor(
    message: string,
    status: number,
    subscriptionExpired = false,
    code?: string,
    data?: any,
    payload?: Record<string, any>
  ) {
    super(message);
    this.status = status;
    this.subscriptionExpired = subscriptionExpired;
    this.code = code;
    this.data = data;
    this.payload = payload;
    this.requires_override = Boolean(payload?.requires_override);
    this.conflict_class = payload?.conflict_class;
  }
}

let _cachedCsrfToken: string | null = null;

export function setCsrfToken(token: string | null) {
  _cachedCsrfToken = token ? String(token).trim() : null;
}

export function getCsrfToken(): string | null {
  return _cachedCsrfToken;
}

export async function apiFetch<T = any>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (!(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const method = (options.method || 'GET').toUpperCase();
  if (
    _cachedCsrfToken &&
    method !== 'GET' &&
    method !== 'HEAD' &&
    method !== 'OPTIONS' &&
    !headers.has('X-CSRFToken')
  ) {
    headers.set('X-CSRFToken', _cachedCsrfToken);
  }

  const response = await fetch(path, {
    ...options,
    headers,
    credentials: 'include',
  });

  let payload: any = null;
  let unexpectedHtml = false;
  const contentType = response.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    try {
      payload = await response.json();
    } catch {
      payload = { message: 'Invalid JSON response from server' };
    }
  } else {
    const text = await response.text();
    if (text.includes('<html') || text.includes('<!doctype') || text.includes('<body')) {
      unexpectedHtml = true;
      const redirectedToLogin =
        response.redirected &&
        typeof response.url === 'string' &&
        /\/login(?:[/?#]|$)/.test(response.url);
      if (redirectedToLogin) {
        throw new ApiError(
          'Your session has expired. Please sign in again.',
          401,
          false,
          'AUTH_REQUIRED'
        );
      }
      const titleMatch = text.match(/<title>([^<]+)<\/title>/i);
      const cleanTitle = titleMatch ? titleMatch[1].trim() : `HTTP ${response.status}`;
      payload = {
        message: `Server returned an unexpected HTML response (${cleanTitle}). Please sign in again or retry.`,
        error: `Unexpected HTML response (${cleanTitle})`,
      };
    } else {
      payload = { message: text.slice(0, 300) };
    }
  }

  if (!response.ok || unexpectedHtml) {
    throw new ApiError(
      payload?.error || payload?.message || `Request failed (${response.status})`,
      response.ok ? 502 : response.status,
      Boolean(payload?.subscription_expired),
      unexpectedHtml ? 'UNEXPECTED_HTML_RESPONSE' : payload?.code,
      payload?.data,
      payload && typeof payload === 'object' ? payload : undefined
    );
  }

  if (payload && typeof payload === 'object' && typeof payload.csrf_token === 'string') {
    setCsrfToken(payload.csrf_token);
  }

  return payload as T;
}
