import React, { useEffect, useState } from 'react';
import { useAuth } from '../hooks/useAuth';
import { apiFetch, UserInfo } from '../services/api';
import { Badge, Button, Card } from './ui';
import { ProfilePictureUploader, UserAvatar } from './ProfileAvatar';

interface ProfileResponse {
  profile: UserInfo;
  role_details?: Record<string, any>;
}

export const UnifiedProfilePanel: React.FC<{
  onProfileSaved?: () => void;
  compact?: boolean;
}> = ({ onProfileSaved, compact = false }) => {
  const { user, refreshBootstrap } = useAuth();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const [profile, setProfile] = useState<UserInfo | null>(user);
  const [roleDetails, setRoleDetails] = useState<Record<string, any>>({});

  const [form, setForm] = useState({
    first_name: '',
    middle_name: '',
    last_name: '',
    dob: '',
    gender: '',
    email: '',
    phone: '',
    street_address: '',
    city: '',
    country: '',
    date_of_entry: '',
    subject_specialization: '',
  });

  const loadProfile = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<ProfileResponse>('/api/profile');
      setProfile(res.profile);
      setRoleDetails(res.role_details || {});
      setForm({
        first_name: res.profile.first_name || '',
        middle_name: res.profile.middle_name || '',
        last_name: res.profile.last_name || '',
        dob: res.profile.dob || '',
        gender: res.profile.gender || '',
        email: res.profile.email || '',
        phone: res.profile.phone || '',
        street_address: res.profile.street_address || '',
        city: res.profile.city || '',
        country: res.profile.country || '',
        date_of_entry: res.profile.date_of_entry || '',
        subject_specialization: res.role_details?.subject_specialization || '',
      });
    } catch (err: any) {
      setError(err?.message || 'Unable to load profile details.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadProfile();
  }, []);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      const payload: Record<string, any> = {
        first_name: form.first_name,
        middle_name: form.middle_name,
        last_name: form.last_name,
        dob: form.dob,
        gender: form.gender,
        email: form.email,
        phone: form.phone,
        street_address: form.street_address,
        city: form.city,
        country: form.country,
      };
      if (profile?.role !== 'student') {
        payload.date_of_entry = form.date_of_entry;
      }
      if (profile?.role === 'teacher') {
        payload.subject_specialization = form.subject_specialization;
      }
      const res = await apiFetch<{ message: string; profile: UserInfo }>('/api/profile', {
        method: 'PUT',
        body: JSON.stringify(payload),
      });
      setProfile(res.profile);
      setSuccess(res.message || 'Profile updated successfully.');
      await refreshBootstrap();
      onProfileSaved?.();
    } catch (err: any) {
      setError(err?.message || 'Failed to update profile.');
    } finally {
      setSaving(false);
    }
  };

  const handleAvatarUpdated = async (newUrl: string | null) => {
    setProfile((prev) => (prev ? { ...prev, avatar_url: newUrl, has_avatar: Boolean(newUrl) } : prev));
    await refreshBootstrap();
    onProfileSaved?.();
  };

  if (loading && !profile) {
    return (
      <div className="text-center py-4 text-muted small">
        <div className="spinner-border spinner-border-sm me-2" role="status" />
        Loading profile...
      </div>
    );
  }

  const displayName = profile?.full_name || profile?.username || 'User';
  const isStudent = profile?.role === 'student';
  const isTeacher = profile?.role === 'teacher';
  const isParent = profile?.role === 'parent';

  const body = (
    <div className="d-flex flex-column gap-4">
      {/* Header + Avatar Manager */}
      <div
        className="p-3 rounded-3 d-flex flex-column gap-3"
        style={{ background: '#F5F7FB', border: '1px solid var(--color-border)' }}
      >
        <div className="d-flex justify-content-between align-items-start flex-wrap gap-2">
          <div>
            <h5 className="fw-bold mb-1" style={{ color: 'var(--color-strong-blue)' }}>
              {displayName}
            </h5>
            <div className="d-flex align-items-center gap-2 flex-wrap small text-muted">
              <Badge variant="blue">{(profile?.role || 'user').toUpperCase()}</Badge>
              <span>
                {isStudent ? 'Admission No: ' : isTeacher ? 'Staff No: ' : 'Username: '}
                <strong className="text-dark">{profile?.identifier || profile?.username}</strong>
              </span>
              {profile?.school_name && (
                <span>
                  &bull; <strong className="text-dark">{profile.school_name}</strong>
                </span>
              )}
            </div>
          </div>
          <Badge variant={profile?.account_status === 'inactive' ? 'danger' : 'success'}>
            {profile?.account_status || 'Active'}
          </Badge>
        </div>

        <ProfilePictureUploader
          avatarUrl={profile?.avatar_url}
          name={displayName}
          uploadEndpoint="/api/profile/avatar"
          onUpdated={handleAvatarUpdated}
          compact={compact}
        />
      </div>

      {error && (
        <div className="alert alert-danger py-2 px-3 small mb-0" role="alert">
          <i className="bi bi-exclamation-triangle-fill me-1" />
          {error}
        </div>
      )}
      {success && (
        <div className="alert alert-success py-2 px-3 small mb-0" role="status">
          <i className="bi bi-check-circle-fill me-1" />
          {success}
        </div>
      )}

      {/* Personal Information Form */}
      <form onSubmit={handleSave}>
        <div className="row g-3">
          <div className="col-md-4">
            <label className="form-label small fw-semibold">First Name</label>
            <input
              type="text"
              className="form-control form-control-sm"
              value={form.first_name}
              onChange={(e) => setForm({ ...form, first_name: e.target.value })}
              required={profile?.role !== 'admin' && profile?.role !== 'superadmin'}
            />
          </div>
          <div className="col-md-4">
            <label className="form-label small fw-semibold">Middle Name</label>
            <input
              type="text"
              className="form-control form-control-sm"
              placeholder="Optional"
              value={form.middle_name}
              onChange={(e) => setForm({ ...form, middle_name: e.target.value })}
            />
          </div>
          <div className="col-md-4">
            <label className="form-label small fw-semibold">Last Name</label>
            <input
              type="text"
              className="form-control form-control-sm"
              value={form.last_name}
              onChange={(e) => setForm({ ...form, last_name: e.target.value })}
              required={profile?.role !== 'admin' && profile?.role !== 'superadmin'}
            />
          </div>

          <div className="col-md-4">
            <label className="form-label small fw-semibold">Date of Birth</label>
            <input
              type="date"
              className="form-control form-control-sm"
              value={form.dob}
              onChange={(e) => setForm({ ...form, dob: e.target.value })}
            />
          </div>
          <div className="col-md-4">
            <label className="form-label small fw-semibold">Gender</label>
            <select
              className="form-select form-select-sm"
              value={form.gender}
              onChange={(e) => setForm({ ...form, gender: e.target.value })}
            >
              <option value="">Select gender...</option>
              <option value="Female">Female</option>
              <option value="Male">Male</option>
              <option value="Other">Other</option>
            </select>
          </div>
          <div className="col-md-4">
            <label className="form-label small fw-semibold">Date of Entry</label>
            <input
              type="date"
              className="form-control form-control-sm"
              value={form.date_of_entry}
              disabled={isStudent}
              onChange={(e) => setForm({ ...form, date_of_entry: e.target.value })}
            />
            {isStudent && (
              <div className="form-text" style={{ fontSize: '0.72rem' }}>
                Managed by school administration.
              </div>
            )}
          </div>

          <div className="col-md-6">
            <label className="form-label small fw-semibold">Email Address</label>
            <input
              type="email"
              className="form-control form-control-sm"
              placeholder="name@example.com"
              value={form.email}
              onChange={(e) => setForm({ ...form, email: e.target.value })}
            />
          </div>
          <div className="col-md-6">
            <label className="form-label small fw-semibold">Phone Number</label>
            <input
              type="tel"
              className="form-control form-control-sm"
              placeholder="e.g. 0977123456"
              value={form.phone}
              onChange={(e) => setForm({ ...form, phone: e.target.value })}
            />
          </div>

          <div className="col-12">
            <label className="form-label small fw-semibold">Street Address</label>
            <input
              type="text"
              className="form-control form-control-sm"
              placeholder="House / Plot No., Street Name"
              value={form.street_address}
              onChange={(e) => setForm({ ...form, street_address: e.target.value })}
            />
          </div>

          <div className="col-md-6">
            <label className="form-label small fw-semibold">City</label>
            <input
              type="text"
              className="form-control form-control-sm"
              placeholder="e.g. Lusaka"
              value={form.city}
              onChange={(e) => setForm({ ...form, city: e.target.value })}
            />
          </div>
          <div className="col-md-6">
            <label className="form-label small fw-semibold">Country</label>
            <input
              type="text"
              className="form-control form-control-sm"
              placeholder="e.g. Zambia"
              value={form.country}
              onChange={(e) => setForm({ ...form, country: e.target.value })}
            />
          </div>

          {isTeacher && (
            <div className="col-12">
              <label className="form-label small fw-semibold">Subject Specialization</label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="e.g. Mathematics & Physics"
                value={form.subject_specialization}
                onChange={(e) => setForm({ ...form, subject_specialization: e.target.value })}
              />
            </div>
          )}
        </div>

        <div className="d-flex justify-content-end mt-3">
          <Button type="submit" variant="primary" icon="bi-check2-circle" disabled={saving}>
            {saving ? 'Saving Changes...' : 'Save Profile Changes'}
          </Button>
        </div>
      </form>

      {/* Role-Specific Read-Only Relationships */}
      {isStudent && Array.isArray(roleDetails.guardians) && roleDetails.guardians.length > 0 && (
        <div className="border-top pt-3">
          <h6 className="fw-bold small text-uppercase text-muted mb-2">Linked Parents / Guardians</h6>
          <div className="d-flex flex-column gap-2">
            {roleDetails.guardians.map((g: any) => (
              <div
                key={g.id}
                className="d-flex align-items-center justify-content-between gap-2 p-2 rounded-3 border bg-white"
              >
                <div className="d-flex align-items-center gap-2 min-w-0">
                  <UserAvatar src={g.avatar_url} name={g.full_name} size={34} />
                  <div className="min-w-0">
                    <div className="fw-semibold small text-truncate">{g.full_name}</div>
                    <div className="text-muted" style={{ fontSize: '0.75rem' }}>
                      {g.relationship_type || 'Parent / Guardian'}
                      {g.phone ? ` • ${g.phone}` : ''}
                    </div>
                  </div>
                </div>
                {g.email && <span className="small text-muted d-none sm-inline">{g.email}</span>}
              </div>
            ))}
          </div>
        </div>
      )}

      {isParent && Array.isArray(roleDetails.linked_students) && roleDetails.linked_students.length > 0 && (
        <div className="border-top pt-3">
          <h6 className="fw-bold small text-uppercase text-muted mb-2">Linked Children</h6>
          <div className="d-flex flex-column gap-2">
            {roleDetails.linked_students.map((st: any) => (
              <div
                key={st.id}
                className="d-flex align-items-center justify-content-between gap-2 p-2 rounded-3 border bg-white"
              >
                <div className="d-flex align-items-center gap-2 min-w-0">
                  <UserAvatar src={st.avatar_url} name={st.full_name} size={34} />
                  <div className="min-w-0">
                    <div className="fw-semibold small text-truncate">{st.full_name}</div>
                    <div className="text-muted" style={{ fontSize: '0.75rem' }}>
                      {st.admission_no} &bull; {st.class_name}
                    </div>
                  </div>
                </div>
                <Badge variant="blue">{st.relationship_type || 'Child'}</Badge>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );

  if (compact) return body;

  return (
    <Card title="Personal Profile & Account Details" subtitle="Manage your personal information and profile picture.">
      {body}
    </Card>
  );
};
