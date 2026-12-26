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

  constructor(message: string, status: number, subscriptionExpired = false, code?: string, data?: any) {
    super(message);
    this.status = status;
    this.subscriptionExpired = subscriptionExpired;
    this.code = code;
    this.data = data;
  }
}

export async function apiFetch<T = any>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (!(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const response = await fetch(path, {
    ...options,
    headers,
    credentials: 'include',
  });

  let payload: any = null;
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
      const titleMatch = text.match(/<title>([^<]+)<\/title>/i);
      const cleanTitle = titleMatch ? titleMatch[1].trim() : `HTTP ${response.status}`;
      payload = {
        message: `Server returned an error (${cleanTitle}). Please try again later.`,
        error: cleanTitle,
      };
    } else {
      payload = { message: text.slice(0, 300) };
    }
  }

  if (!response.ok) {
    throw new ApiError(
      payload?.error || payload?.message || `Request failed (${response.status})`,
      response.status,
      Boolean(payload?.subscription_expired),
      payload?.code,
      payload?.data
    );
  }

  return payload as T;
}
