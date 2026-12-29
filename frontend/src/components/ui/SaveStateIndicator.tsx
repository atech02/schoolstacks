import React from 'react';
import { SaveStatus } from '../../hooks/useSaveState';

export interface SaveStateIndicatorProps {
  status: SaveStatus;
  error?: string | null;
  lastSavedAt?: Date | null;
  savedLabel?: string;
  unsavedLabel?: string;
  savingLabel?: string;
  showSavedWhenClean?: boolean;
  className?: string;
}

function formatSavedTime(date: Date | null | undefined): string | null {
  if (!date) return null;
  try {
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return null;
  }
}

export const SaveStateIndicator: React.FC<SaveStateIndicatorProps> = ({
  status,
  error,
  lastSavedAt,
  savedLabel = 'Saved',
  unsavedLabel = 'Unsaved changes',
  savingLabel = 'Saving...',
  showSavedWhenClean = true,
  className = '',
}) => {
  if (status === 'saved' && !showSavedWhenClean) {
    return null;
  }

  if (status === 'error') {
    return (
      <div
        role="alert"
        aria-live="assertive"
        className={`d-inline-flex align-items-center gap-2 px-2 py-1 rounded-2 small fw-semibold ${className}`}
        style={{
          backgroundColor: '#FEF2F2',
          color: '#B91C1C',
          border: '1px solid #FECACA',
          fontFamily: 'var(--font-sans, Inter, sans-serif)',
          maxWidth: '100%',
        }}
        data-save-status="error"
      >
        <i className="bi bi-exclamation-triangle-fill flex-shrink-0" aria-hidden="true" />
        <span className="text-break">{error || 'Save failed. Please try again.'}</span>
      </div>
    );
  }

  if (status === 'saving') {
    return (
      <div
        role="status"
        aria-live="polite"
        aria-busy="true"
        className={`d-inline-flex align-items-center gap-2 px-2 py-1 rounded-2 small fw-semibold ${className}`}
        style={{
          backgroundColor: '#EFF6FF',
          color: '#002583',
          border: '1px solid #BFDBFE',
          fontFamily: 'var(--font-sans, Inter, sans-serif)',
        }}
        data-save-status="saving"
      >
        <span
          className="spinner-border spinner-border-sm flex-shrink-0"
          style={{ width: '0.85rem', height: '0.85rem', borderWidth: '0.14em' }}
          aria-hidden="true"
        />
        <span>{savingLabel}</span>
      </div>
    );
  }

  if (status === 'unsaved') {
    return (
      <div
        role="status"
        aria-live="polite"
        className={`d-inline-flex align-items-center gap-2 px-2 py-1 rounded-2 small fw-semibold ${className}`}
        style={{
          backgroundColor: '#FFFBEB',
          color: '#92400E',
          border: '1px solid #FFB800',
          fontFamily: 'var(--font-sans, Inter, sans-serif)',
        }}
        data-save-status="unsaved"
      >
        <i className="bi bi-pencil-fill flex-shrink-0" style={{ fontSize: '0.75rem' }} aria-hidden="true" />
        <span>{unsavedLabel}</span>
      </div>
    );
  }

  const timeText = formatSavedTime(lastSavedAt);
  return (
    <div
      role="status"
      aria-live="polite"
      className={`d-inline-flex align-items-center gap-2 px-2 py-1 rounded-2 small fw-semibold ${className}`}
      style={{
        backgroundColor: '#F0FDF4',
        color: '#166534',
        border: '1px solid #BBF7D0',
        fontFamily: 'var(--font-sans, Inter, sans-serif)',
      }}
      data-save-status="saved"
    >
      <i className="bi bi-check-circle-fill flex-shrink-0" aria-hidden="true" />
      <span>{timeText ? `${savedLabel} • ${timeText}` : savedLabel}</span>
    </div>
  );
};
