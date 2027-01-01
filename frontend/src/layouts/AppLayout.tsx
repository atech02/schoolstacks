import React, { useState, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';
import { apiFetch } from '../services/api';
import { Badge, Button, Modal } from '../components/ui';
import { BrandLogo } from '../components/BrandLogo';
import { UserAvatar } from '../components/ProfileAvatar';
import { UnifiedProfilePanel } from '../components/UnifiedProfilePanel';
import {
  NotificationItem,
  NotificationListResponse,
  emitNotificationsChanged,
  getNotificationVisualMeta,
  markNotificationReadAndResolve,
} from '../utils/notifications';

export interface NavItem {
  id: string;
  label: string;
  icon: string;
  section?: string;
  badge?: string | number;
}

export const AppLayout: React.FC<{
  title: string;
  subtitle?: string;
  navItems: NavItem[];
  activeTab: string;
  onSelectTab: (id: string) => void;
  actions?: React.ReactNode;
  children: React.ReactNode;
}> = ({ title, subtitle, navItems, activeTab, onSelectTab, actions, children }) => {
  const { user, school, unreadNotifications, setUnreadNotifications, logout, refreshBootstrap } = useAuth();
  const navigate = useNavigate();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [isCollapsed, setIsCollapsed] = useState(() => {
    try {
      return localStorage.getItem('schoolstacks_sidebar_collapsed') === 'true';
    } catch {
      return false;
    }
  });
  const [notifOpen, setNotifOpen] = useState(false);
  const [profileMenuOpen, setProfileMenuOpen] = useState(false);
  const [profileModalOpen, setProfileModalOpen] = useState(false);
  const profileMenuRef = useRef<HTMLDivElement | null>(null);
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [notifLoading, setNotifLoading] = useState(false);
  const [notifError, setNotifError] = useState<string | null>(null);
  const [openingNotifId, setOpeningNotifId] = useState<number | null>(null);
  const [markingAllRead, setMarkingAllRead] = useState(false);
  const inFlightNotifIds = useRef<Set<number>>(new Set());

  useEffect(() => {
    if (!profileMenuOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      if (profileMenuRef.current && !profileMenuRef.current.contains(e.target as Node)) {
        setProfileMenuOpen(false);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setProfileMenuOpen(false);
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [profileMenuOpen]);

  const roleDisplayName = React.useMemo(() => {
    switch (user?.role) {
      case 'superadmin':
        return 'Platform Superadmin';
      case 'admin':
        return 'School Admin';
      case 'teacher':
        return 'Staff / Teacher';
      case 'student':
        return 'Student';
      case 'parent':
        return 'Parent / Guardian';
      default:
        return user?.role || 'User';
    }
  }, [user?.role]);

  const displayName = user?.full_name || user?.username || 'User';
  const showSubscriptionBadge = user?.role === 'admin' || user?.role === 'superadmin';

  const toggleSidebarCollapse = () => {
    setIsCollapsed((prev) => {
      const next = !prev;
      try {
        localStorage.setItem('schoolstacks_sidebar_collapsed', String(next));
      } catch {}
      return next;
    });
  };

  const openNotifications = async () => {
    setNotifOpen(true);
    setNotifError(null);
    setNotifLoading(true);
    try {
      const res = await apiFetch<NotificationListResponse>('/api/notifications');
      setNotifications(res.notifications || []);
      if (typeof res.unread_notifications === 'number') {
        setUnreadNotifications(res.unread_notifications);
      }
    } catch {
      setNotifError('Could not load notifications right now. Please try again.');
    } finally {
      setNotifLoading(false);
    }
  };

  const handleNotificationClick = async (note: NotificationItem) => {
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
      } else if (!note.is_read) {
        setUnreadNotifications(Math.max(0, unreadNotifications - 1));
      }
      setNotifOpen(false);
      navigate(targetUrl);
    } catch {
      setNotifError('Unable to open this notification right now. Please try again.');
    } finally {
      inFlightNotifIds.current.delete(note.id);
      setOpeningNotifId(null);
    }
  };

  const handleMarkAllRead = async () => {
    if (markingAllRead) return;
    setMarkingAllRead(true);
    setNotifError(null);
    try {
      await apiFetch('/api/notifications/read-all', { method: 'POST' });
      setNotifications((prev) => prev.map((n) => ({ ...n, is_read: true })));
      emitNotificationsChanged({ allRead: true });
      setUnreadNotifications(0);
      await refreshBootstrap();
    } catch {
      setNotifError('Could not mark all notifications as read. Please try again.');
    } finally {
      setMarkingAllRead(false);
    }
  };

  useEffect(() => {
    setSidebarOpen(false);
  }, [activeTab]);

  const handleLogout = async () => {
    await logout();
    navigate('/login');
  };

  // Group navigation items by section if present
  const groupedNav = React.useMemo(() => {
    const hasSections = navItems.some((item) => item.section);
    if (!hasSections) {
      return [{ section: user?.role ? `${user.role.toUpperCase()} PORTAL` : 'NAVIGATION', items: navItems }];
    }
    const map = new Map<string, NavItem[]>();
    navItems.forEach((item) => {
      const sec = item.section || 'GENERAL';
      if (!map.has(sec)) map.set(sec, []);
      map.get(sec)!.push(item);
    });
    return Array.from(map.entries()).map(([section, items]) => ({ section, items }));
  }, [navItems, user?.role]);

  const formattedDate = new Date().toLocaleDateString('en-GB', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
  });

  return (
    <div className={`edu-app-shell ${isCollapsed ? 'sidebar-collapsed' : ''}`}>
      <div
        className={`edu-sidebar-backdrop ${sidebarOpen ? 'show' : ''}`}
        onClick={() => setSidebarOpen(false)}
      />

      {/* Strong Blue (#002583) Sidebar */}
      <aside
        className={`edu-sidebar ${sidebarOpen ? 'open' : ''} ${isCollapsed ? 'collapsed' : ''}`}
        aria-label="Sidebar Navigation"
      >
        <div className="edu-sidebar-brand">
          <BrandLogo showSlogan={!isCollapsed} theme="light" size="sm" />
          <button
            type="button"
            className="btn btn-sm d-lg-none text-white p-1"
            onClick={() => setSidebarOpen(false)}
            aria-label="Close navigation menu"
          >
            <i className="bi bi-x-lg" />
          </button>
        </div>

        {school && !isCollapsed && (
          <div className="edu-sidebar-school">
            <div className="fw-semibold text-white text-truncate" style={{ fontSize: 'var(--font-size-sm)' }}>
              {school.name}
            </div>
            <div className="d-flex align-items-center justify-content-between mt-1">
              <span style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-cool-gray)' }}>
                /s/{school.subdomain}
              </span>
              {showSubscriptionBadge && (
                <span
                  className="px-2 py-0 rounded-pill fw-bold text-uppercase"
                  data-testid="sidebar-plan-badge"
                  style={{
                    fontSize: '11px',
                    background: 'var(--color-mustard)',
                    color: 'var(--color-strong-blue)',
                  }}
                >
                  {school.plan}
                </span>
              )}
            </div>
          </div>
        )}

        <nav className="edu-sidebar-nav">
          {groupedNav.map((group, gIdx) => (
            <div key={gIdx} className="edu-sidebar-nav-group">
              <div className="edu-sidebar-nav-group-header">
                {group.section}
              </div>
              {group.items.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`edu-nav-item ${activeTab === item.id ? 'active' : ''}`}
                  onClick={() => onSelectTab(item.id)}
                  title={isCollapsed ? item.label : undefined}
                >
                  <i className={`bi ${item.icon}`} aria-hidden="true" />
                  <span>{item.label}</span>
                  {item.badge !== undefined && !isCollapsed && (
                    <span className="edu-nav-badge">{item.badge}</span>
                  )}
                </button>
              ))}
            </div>
          ))}

          {user?.role === 'admin' && (
            <div className="edu-sidebar-nav-group mt-2">
              <div className="edu-sidebar-nav-group-header">SUBSCRIPTION &amp; BILLING</div>
              <button
                type="button"
                className="edu-nav-item"
                onClick={() => navigate('/billing/plans')}
                title={isCollapsed ? 'Subscription & Billing' : undefined}
              >
                <i className="bi bi-credit-card-2-front" aria-hidden="true" />
                <span>Subscription &amp; Billing</span>
              </button>
            </div>
          )}
        </nav>

        <div className="edu-sidebar-footer">
          <button
            type="button"
            className="edu-nav-item"
            onClick={() => navigate('/change-password')}
            title={isCollapsed ? 'Change Password' : undefined}
          >
            <i className="bi bi-shield-lock" aria-hidden="true" />
            <span>Change Password</span>
          </button>
          <button
            type="button"
            className="edu-nav-item"
            onClick={handleLogout}
            title={isCollapsed ? 'Sign Out' : undefined}
          >
            <i className="bi bi-box-arrow-right" aria-hidden="true" />
            <span>Sign Out</span>
          </button>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="edu-main-wrapper">
        <header className="edu-topbar">
          <div className="d-flex align-items-center gap-2 gap-sm-3">
            {/* Mobile menu button */}
            <button
              type="button"
              className="edu-btn edu-btn-outline edu-btn-sm d-lg-none"
              onClick={() => setSidebarOpen(true)}
              aria-label="Open navigation menu"
            >
              <i className="bi bi-list fs-5" />
            </button>

            {/* Desktop collapse toggle */}
            <button
              type="button"
              className="edu-btn edu-btn-outline edu-btn-sm d-none d-lg-inline-flex"
              onClick={toggleSidebarCollapse}
              title={isCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
              aria-label={isCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            >
              <i className={`bi ${isCollapsed ? 'bi-layout-sidebar-inset' : 'bi-layout-sidebar'}`} />
            </button>

            <div>
              <div className="text-muted d-none d-sm-flex align-items-center gap-2" style={{ fontSize: 'var(--font-size-xs)' }}>
                <span>{school ? school.name : 'Platform Administration'}</span>
                <span className="d-none d-md-inline">&bull;</span>
                <span className="d-none d-md-inline text-secondary">
                  <i className="bi bi-calendar-event me-1" />
                  {formattedDate}
                </span>
              </div>
              <h1 className="fw-bold mb-0" style={{ color: 'var(--color-strong-blue)', fontSize: '1.25rem' }}>
                {title}
              </h1>
            </div>
          </div>

          <div className="d-flex align-items-center gap-2 gap-sm-3">
            <button
              type="button"
              className="edu-btn edu-btn-outline edu-btn-sm position-relative shadow-none"
              onClick={openNotifications}
              aria-label="Notifications"
            >
              <i className="bi bi-bell-fill text-secondary" />
              {unreadNotifications > 0 && (
                <span
                  className="position-absolute top-0 start-100 translate-middle badge rounded-pill"
                  style={{
                    background: 'var(--color-mustard)',
                    color: 'var(--color-strong-blue)',
                    fontSize: '11px',
                    fontWeight: 700,
                  }}
                >
                  {unreadNotifications}
                </span>
              )}
            </button>

            {/* Interactive Global Profile Button & Popover */}
            <div className="position-relative" ref={profileMenuRef}>
              <button
                type="button"
                className="d-flex align-items-center gap-2 px-2 py-1 rounded-pill border bg-white"
                onClick={() => setProfileMenuOpen((prev) => !prev)}
                aria-expanded={profileMenuOpen}
                aria-haspopup="menu"
                aria-label="Open account profile menu"
                style={{
                  borderColor: profileMenuOpen ? 'var(--color-strong-blue)' : 'var(--color-border)',
                  boxShadow: profileMenuOpen ? '0 4px 12px rgba(0,37,131,0.14)' : '0 2px 6px rgba(0,0,0,0.04)',
                  cursor: 'pointer',
                  transition: 'all 0.15s ease',
                }}
              >
                <UserAvatar src={user?.avatar_url} name={displayName} size={34} variant="navy" />
                <div className="d-none d-md-block text-start pe-1">
                  <div
                    className="fw-semibold lh-1 text-truncate"
                    style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-strong-blue)', maxWidth: 140 }}
                  >
                    {displayName}
                  </div>
                  <div className="text-muted mt-1" style={{ fontSize: '11px' }}>
                    {roleDisplayName}
                  </div>
                </div>
                <i
                  className={`bi bi-chevron-${profileMenuOpen ? 'up' : 'down'} small text-muted d-none d-sm-inline pe-1`}
                  aria-hidden="true"
                />
              </button>

              {profileMenuOpen && (
                <div
                  role="menu"
                  aria-label="Account Profile Menu"
                  className="position-absolute end-0 mt-2 rounded-3 bg-white border shadow-lg overflow-hidden"
                  style={{ width: 290, maxWidth: 'calc(100vw - 24px)', zIndex: 1080 }}
                >
                  <div
                    className="p-3"
                    style={{
                      background: 'linear-gradient(135deg, #002583 0%, #0A38B0 100%)',
                      color: '#FFFFFF',
                    }}
                  >
                    <div className="d-flex align-items-center gap-2.5">
                      <UserAvatar src={user?.avatar_url} name={displayName} size={42} variant="light" />
                      <div className="min-w-0">
                        <div className="fw-bold text-truncate" style={{ fontSize: '0.95rem' }}>
                          {displayName}
                        </div>
                        <div className="small opacity-75 text-truncate">{roleDisplayName}</div>
                      </div>
                    </div>
                  </div>

                  <div className="p-3 border-bottom small">
                    {user?.email && (
                      <div className="d-flex justify-content-between gap-2 py-1">
                        <span className="text-muted">Email</span>
                        <span className="fw-medium text-dark text-truncate">{user.email}</span>
                      </div>
                    )}
                    <div className="d-flex justify-content-between gap-2 py-1">
                      <span className="text-muted">
                        {user?.role === 'student' ? 'Admission No' : user?.role === 'teacher' ? 'Staff ID' : 'Username'}
                      </span>
                      <span className="fw-medium text-dark text-truncate">
                        {user?.identifier || user?.username}
                      </span>
                    </div>
                    <div className="d-flex justify-content-between gap-2 py-1">
                      <span className="text-muted">School</span>
                      <span className="fw-medium text-dark text-truncate">
                        {school?.name || user?.school_name || 'SchoolStacks Platform'}
                      </span>
                    </div>
                    <div className="d-flex justify-content-between align-items-center gap-2 py-1">
                      <span className="text-muted">Status</span>
                      <Badge variant={user?.account_status === 'inactive' ? 'danger' : 'success'}>
                        {user?.account_status || 'Active'}
                      </Badge>
                    </div>
                  </div>

                  <div className="p-2 d-flex flex-column gap-1">
                    <button
                      type="button"
                      role="menuitem"
                      className="btn btn-sm text-start d-flex align-items-center gap-2 px-2.5 py-2 rounded-2 text-dark"
                      onClick={() => {
                        setProfileMenuOpen(false);
                        setProfileModalOpen(true);
                      }}
                    >
                      <i className="bi bi-person-badge text-primary" />
                      <span>View Profile</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="btn btn-sm text-start d-flex align-items-center gap-2 px-2.5 py-2 rounded-2 text-dark"
                      onClick={() => {
                        setProfileMenuOpen(false);
                        navigate('/change-password');
                      }}
                    >
                      <i className="bi bi-shield-lock text-primary" />
                      <span>Change Password</span>
                    </button>
                    <hr className="my-1" />
                    <button
                      type="button"
                      role="menuitem"
                      className="btn btn-sm text-start d-flex align-items-center gap-2 px-2.5 py-2 rounded-2 text-danger fw-semibold"
                      onClick={() => {
                        setProfileMenuOpen(false);
                        handleLogout();
                      }}
                    >
                      <i className="bi bi-box-arrow-right" />
                      <span>Sign Out</span>
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>
        </header>

        <main className="edu-content">
          {user?.must_change_password && (
            <div
              className="alert alert-warning d-flex align-items-center justify-content-between flex-wrap gap-2 mb-4 p-3 rounded-3"
              role="alert"
              style={{
                border: '1.5px solid var(--color-mustard)',
                background: 'rgba(255, 184, 0, 0.12)',
              }}
            >
              <div className="d-flex align-items-center gap-2">
                <i className="bi bi-shield-exclamation text-warning fs-5" aria-hidden="true" />
                <span className="small text-dark">
                  <strong>Security Notice:</strong> You are currently using a temporary bootstrap password. Please update your password to secure this account.
                </span>
              </div>
              <button
                type="button"
                className="edu-btn edu-btn-accent edu-btn-sm"
                onClick={() => navigate('/change-password')}
              >
                Change Password Now
              </button>
            </div>
          )}
          {(subtitle || actions) && (
            <div className="d-flex justify-content-between align-items-center flex-wrap gap-3 mb-4">
              {subtitle ? (
                <p className="text-muted mb-0">{subtitle}</p>
              ) : (
                <div />
              )}
              {actions && <div className="d-flex gap-2 flex-wrap">{actions}</div>}
            </div>
          )}
          {children}
        </main>
      </div>

      {/* Mobile Bottom Navigation */}
      <nav className="edu-mobile-bottom-nav" aria-label="Mobile Quick Navigation">
        {navItems.slice(0, 4).map((item) => (
          <button
            key={item.id}
            type="button"
            className={`edu-mobile-tab ${activeTab === item.id ? 'active' : ''}`}
            onClick={() => onSelectTab(item.id)}
          >
            <i className={`bi ${item.icon}`} />
            <span>{item.label.split(' ')[0]}</span>
          </button>
        ))}
        <button
          type="button"
          className="edu-mobile-tab"
          onClick={() => setSidebarOpen(true)}
        >
          <i className="bi bi-grid-fill" />
          <span>More</span>
        </button>
      </nav>

      {/* Notifications Modal */}
      <Modal
        open={notifOpen}
        title="Notifications & Alerts"
        onClose={() => {
          if (openingNotifId === null) setNotifOpen(false);
        }}
      >
        {notifError && (
          <div className="alert alert-danger py-2 px-3 small mb-3 d-flex align-items-center justify-content-between gap-2">
            <span>{notifError}</span>
            <button
              type="button"
              className="btn-close btn-close-sm"
              aria-label="Dismiss"
              onClick={() => setNotifError(null)}
            />
          </div>
        )}
        {notifications.some((n) => !n.is_read) && (
          <div className="d-flex justify-content-between align-items-center mb-3 pb-2 border-bottom">
            <span className="text-muted small">Click any notification to open it directly</span>
            <Button
              size="sm"
              variant="outline"
              disabled={markingAllRead || openingNotifId !== null}
              onClick={handleMarkAllRead}
            >
              {markingAllRead ? 'Updating...' : 'Mark All Read'}
            </Button>
          </div>
        )}
        {notifLoading && notifications.length === 0 ? (
          <div className="text-center py-4 text-muted small">Loading notifications...</div>
        ) : notifications.length === 0 ? (
          <div className="text-center py-4 text-muted small">
            You have no notifications yet.
          </div>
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
                  onClick={() => handleNotificationClick(n)}
                  className="p-3 rounded-3 d-flex justify-content-between align-items-start gap-3 text-start w-100"
                  style={{
                    background: n.is_read ? '#F8FAFC' : 'rgba(255, 184, 0, 0.14)',
                    border: n.is_read
                      ? '1px solid #E5E8EF'
                      : '1px solid rgba(255, 184, 0, 0.55)',
                    cursor: openingNotifId !== null ? 'wait' : 'pointer',
                    transition: 'transform 0.12s ease, box-shadow 0.12s ease, border-color 0.12s ease',
                    opacity: openingNotifId !== null && !isOpening ? 0.65 : 1,
                    fontFamily: 'Inter, sans-serif',
                  }}
                >
                  <div className="d-flex align-items-start gap-2 flex-grow-1 min-w-0">
                    <span
                      className="d-inline-flex align-items-center justify-content-center rounded-circle flex-shrink-0 mt-1"
                      style={{
                        width: 30,
                        height: 30,
                        background: n.is_read ? '#E5E8EF' : '#002583',
                        color: n.is_read ? '#002583' : '#FFB800',
                      }}
                    >
                      <i className={`bi ${meta.icon}`} style={{ fontSize: 13 }} />
                    </span>
                    <div className="min-w-0 flex-grow-1">
                      <div className="d-flex align-items-center gap-2 mb-1 flex-wrap">
                        <span
                          className="fw-semibold"
                          style={{
                            fontSize: '11px',
                            color: '#002583',
                            textTransform: 'uppercase',
                            letterSpacing: '0.03em',
                          }}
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
                      <div
                        className={n.is_read ? 'small text-dark' : 'fw-semibold small'}
                        style={{ color: n.is_read ? undefined : '#002583' }}
                      >
                        {n.message}
                      </div>
                      <div className="text-muted mt-1" style={{ fontSize: 'var(--font-size-xs)' }}>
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
                    <i
                      className="bi bi-chevron-right text-muted"
                      style={{ fontSize: 14 }}
                      aria-hidden="true"
                    />
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </Modal>
      {/* Account Profile Modal */}
      <Modal
        open={profileModalOpen}
        title="My Account Profile"
        onClose={() => setProfileModalOpen(false)}
      >
        <UnifiedProfilePanel compact />

        <div className="d-flex justify-content-end gap-2 mt-4 pt-3 border-top">
          <Button
            variant="outline"
            icon="bi-shield-lock"
            onClick={() => {
              setProfileModalOpen(false);
              navigate('/change-password');
            }}
          >
            Change Password
          </Button>
          <Button
            variant="danger"
            icon="bi-box-arrow-right"
            onClick={() => {
              setProfileModalOpen(false);
              handleLogout();
            }}
          >
            Sign Out
          </Button>
        </div>
      </Modal>
    </div>
  );
};
