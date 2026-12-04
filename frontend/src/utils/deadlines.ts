export interface DeadlineStatusInfo {
  label: string;
  statusText: string;
  formattedDate: string;
  variant: 'danger' | 'mustard' | 'blue' | 'neutral';
  isOverdue: boolean;
  isDueSoon: boolean;
}

/**
 * Computes consistent deadline status indicator:
 * - No deadline: neutral ("No deadline")
 * - Past deadline: red/danger ("Overdue")
 * - Within 48 hours: amber/mustard ("Due Soon")
 * - Future (> 48 hours): blue ("Upcoming")
 */
export function getDeadlineStatus(deadline?: string | null): DeadlineStatusInfo {
  if (!deadline) {
    return {
      label: 'No deadline',
      statusText: 'No deadline',
      formattedDate: '—',
      variant: 'neutral',
      isOverdue: false,
      isDueSoon: false,
    };
  }

  const parsed = new Date(deadline);
  if (Number.isNaN(parsed.getTime())) {
    return {
      label: deadline,
      statusText: 'Scheduled',
      formattedDate: deadline,
      variant: 'blue',
      isOverdue: false,
      isDueSoon: false,
    };
  }

  // Treat date-only deadlines (YYYY-MM-DD or midnight UTC) as end-of-day so today isn't prematurely overdue
  const endOfDueDay = new Date(parsed);
  if (endOfDueDay.getHours() === 0 && endOfDueDay.getMinutes() === 0 && endOfDueDay.getSeconds() === 0) {
    endOfDueDay.setHours(23, 59, 59, 999);
  }

  const now = new Date();
  const diffMs = endOfDueDay.getTime() - now.getTime();
  const formattedDate = parsed.toLocaleDateString('en-GB', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  });

  if (diffMs < 0) {
    return {
      label: `Overdue (${formattedDate})`,
      statusText: 'Overdue',
      formattedDate,
      variant: 'danger',
      isOverdue: true,
      isDueSoon: false,
    };
  }

  const hoursLeft = diffMs / (1000 * 60 * 60);
  if (hoursLeft <= 48) {
    return {
      label: `Due Soon (${formattedDate})`,
      statusText: 'Due Soon',
      formattedDate,
      variant: 'mustard',
      isOverdue: false,
      isDueSoon: true,
    };
  }

  return {
    label: formattedDate,
    statusText: 'Upcoming',
    formattedDate,
    variant: 'blue',
    isOverdue: false,
    isDueSoon: false,
  };
}
