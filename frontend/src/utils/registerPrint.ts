import { SchoolInfo } from '../services/api';

export interface PrintColumn<T = any> {
  header: string;
  accessor: (row: T, index: number) => string | number | null | undefined;
  width?: string;
}

export interface PrintRegisterOptions<T = any> {
  title: string;
  school?: Partial<SchoolInfo> | null;
  filterSummary: string[];
  columns: PrintColumn<T>[];
  rows: T[];
}

export const PRINT_IFRAME_CLEANUP_FALLBACK_MS = 60_000;

export const SUPPORTED_PARENT_RELATIONSHIPS = [
  'Parent / Guardian',
  'Mother',
  'Father',
  'Legal Guardian',
] as const;

export function escapeHtml(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * Escape a dynamic value for safe interpolation inside a double-quoted CSS string literal
 * (e.g., `@bottom-left { content: "..."; }`). Does NOT use HTML entities, so apostrophes,
 * ampersands, and quotes render accurately in CSS while preventing CSS/style-tag breakout.
 */
export function escapeCssString(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/'/g, "\\'")
    .replace(/\r/g, '\\D ')
    .replace(/\n/g, '\\A ')
    .replace(/\f/g, '\\C ')
    .replace(/<\//g, '<\\/');
}

export function getTeacherAssignedClasses(
  teacher: any,
  fallbackMap?: Record<number, string[]>
): string[] {
  if (Array.isArray(teacher?.assigned_classes) && teacher.assigned_classes.length > 0) {
    return Array.from(
      new Set<string>(teacher.assigned_classes.filter(Boolean).map((c: unknown) => String(c)))
    ).sort();
  }
  const fallback = fallbackMap?.[Number(teacher?.id)] || [];
  return Array.from(new Set<string>(fallback.filter(Boolean).map((c) => String(c)))).sort();
}

export function matchesStudentSearch(student: any, normalizedQuery: string): boolean {
  const q = normalizedQuery.trim().toLowerCase();
  if (!q) return true;
  const fullName =
    student.full_name ||
    [student.first_name, student.middle_name, student.last_name].filter(Boolean).join(' ');
  const guardianText = Array.isArray(student.guardians)
    ? student.guardians.map((g: any) => `${g.full_name || ''} ${g.phone || ''}`).join(' ')
    : '';
  const haystack = [
    student.first_name,
    student.middle_name,
    student.last_name,
    fullName,
    student.admission_no,
    student.class_name,
    student.phone,
    student.email,
    student.parent_phone,
    guardianText,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  return haystack.includes(q);
}

export function matchesTeacherSearch(
  teacher: any,
  normalizedQuery: string,
  fallbackAssignedMap?: Record<number, string[]>
): boolean {
  const q = normalizedQuery.trim().toLowerCase();
  if (!q) return true;
  const fullName =
    teacher.full_name ||
    [teacher.first_name, teacher.middle_name, teacher.last_name].filter(Boolean).join(' ');
  const assignedClasses = getTeacherAssignedClasses(teacher, fallbackAssignedMap).join(', ');
  const haystack = [
    teacher.first_name,
    teacher.middle_name,
    teacher.last_name,
    fullName,
    teacher.staff_no,
    teacher.subject_specialization,
    teacher.phone,
    teacher.email,
    assignedClasses,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  return haystack.includes(q);
}

export function matchesParentSearch(parent: any, normalizedQuery: string): boolean {
  const q = normalizedQuery.trim().toLowerCase();
  if (!q) return true;
  const fullName =
    parent.full_name ||
    [parent.first_name, parent.middle_name, parent.last_name].filter(Boolean).join(' ');
  const linked = Array.isArray(parent.linked_students) ? parent.linked_students : [];
  const childrenText = linked
    .map((st: any) => {
      const childName =
        st.full_name || st.name || `${st.first_name || ''} ${st.last_name || ''}`.trim();
      return `${childName} ${st.admission_no || ''} ${st.class_name || ''} ${
        st.relationship_type || 'Parent / Guardian'
      }`;
    })
    .join(' ');
  const haystack = [
    parent.first_name,
    parent.middle_name,
    parent.last_name,
    fullName,
    parent.phone,
    parent.email,
    parent.username,
    childrenText,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  return haystack.includes(q);
}

export function buildRegisterPrintHtml<T = any>({
  title,
  school,
  filterSummary,
  columns,
  rows,
}: PrintRegisterOptions<T>): string {
  const schoolName = school?.name || 'SchoolStacks School';
  const schoolMetaParts = [school?.address, school?.phone, school?.email].filter(Boolean);
  const generatedAt = new Date().toLocaleString('en-GB', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
  const activeFiltersText =
    filterSummary.length > 0 ? filterSummary.join('  •  ') : 'None (All matching records)';

  const cssFooterLabel = `${escapeCssString(schoolName)} — ${escapeCssString(title)}`;

  const headerCells = columns
    .map(
      (col) =>
        `<th${col.width ? ` style="width:${escapeHtml(col.width)}"` : ''}>${escapeHtml(col.header)}</th>`
    )
    .join('');

  const bodyRows =
    rows.length === 0
      ? `<tr><td colspan="${columns.length}" class="empty-cell">No records match the current filters.</td></tr>`
      : rows
          .map((row, idx) => {
            const cells = columns
              .map((col) => {
                const raw = col.accessor(row, idx);
                const text = raw === null || raw === undefined || raw === '' ? '—' : String(raw);
                return `<td>${escapeHtml(text)}</td>`;
              })
              .join('');
            return `<tr>${cells}</tr>`;
          })
          .join('');

  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>${escapeHtml(schoolName)} — ${escapeHtml(title)}</title>
  <style>
    @page {
      size: A4 landscape;
      margin: 12mm 10mm 14mm 10mm;
      @bottom-left {
        content: "${cssFooterLabel}";
        font-size: 8pt;
        color: #64748B;
      }
      @bottom-right {
        content: "Page " counter(page) " of " counter(pages);
        font-size: 8pt;
        color: #64748B;
      }
    }
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
      color: #0F172A;
      margin: 0;
      padding: 0;
      font-size: 9pt;
      line-height: 1.35;
      background: #FFFFFF;
    }
    .print-header {
      border-bottom: 2px solid #002583;
      padding-bottom: 8px;
      margin-bottom: 10px;
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
      gap: 12px;
    }
    .school-name {
      font-size: 14pt;
      font-weight: 800;
      color: #002583;
      margin: 0 0 2px 0;
    }
    .school-meta {
      font-size: 8.5pt;
      color: #475569;
      margin: 0;
    }
    .report-title-block {
      text-align: right;
    }
    .report-title {
      font-size: 12pt;
      font-weight: 700;
      color: #0F172A;
      margin: 0 0 2px 0;
    }
    .report-date {
      font-size: 8pt;
      color: #475569;
      margin: 0;
    }
    .meta-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      background: #F8FAFC;
      border: 1px solid #CBD5E1;
      border-radius: 4px;
      padding: 6px 10px;
      margin-bottom: 10px;
      font-size: 8.5pt;
    }
    .meta-bar strong { color: #0F172A; }
    table {
      width: 100%;
      border-collapse: collapse;
      table-layout: auto;
    }
    thead {
      display: table-header-group;
    }
    tfoot {
      display: table-footer-group;
    }
    tr {
      page-break-inside: avoid;
      break-inside: avoid;
    }
    th {
      background: #002583;
      color: #FFFFFF;
      font-weight: 700;
      text-align: left;
      padding: 6px 7px;
      border: 1px solid #002583;
      font-size: 8pt;
      white-space: nowrap;
    }
    td {
      padding: 5px 7px;
      border: 1px solid #CBD5E1;
      vertical-align: top;
      word-break: break-word;
      overflow-wrap: anywhere;
      font-size: 8.2pt;
    }
    tbody tr:nth-child(even) {
      background: #F8FAFC;
    }
    .empty-cell {
      text-align: center;
      padding: 18px;
      color: #64748B;
      font-style: italic;
    }
    .print-footer {
      margin-top: 10px;
      padding-top: 6px;
      border-top: 1px solid #E2E8F0;
      display: flex;
      justify-content: space-between;
      font-size: 7.5pt;
      color: #64748B;
    }
    @media print {
      body { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    }
  </style>
</head>
<body>
  <header class="print-header">
    <div>
      <h1 class="school-name">${escapeHtml(schoolName)}</h1>
      ${schoolMetaParts.length > 0 ? `<p class="school-meta">${escapeHtml(schoolMetaParts.join(' • '))}</p>` : ''}
    </div>
    <div class="report-title-block">
      <div class="report-title">${escapeHtml(title)}</div>
      <div class="report-date">Generated: ${escapeHtml(generatedAt)}</div>
    </div>
  </header>

  <section class="meta-bar" aria-label="Register summary and active filters">
    <div><strong>Active Filters:</strong> ${escapeHtml(activeFiltersText)}</div>
    <div><strong>Total Records:</strong> ${rows.length}</div>
  </section>

  <table>
    <thead>
      <tr>${headerCells}</tr>
    </thead>
    <tbody>
      ${bodyRows}
    </tbody>
  </table>

  <footer class="print-footer">
    <span>${escapeHtml(schoolName)} — Official Register Printout</span>
    <span>Total Records: ${rows.length} • Printed ${escapeHtml(generatedAt)}</span>
  </footer>
</body>
</html>`;
}

export function printRegisterReport<T = any>(
  options: PrintRegisterOptions<T>,
  fallbackCleanupMs: number = PRINT_IFRAME_CLEANUP_FALLBACK_MS
): () => void {
  const html = buildRegisterPrintHtml(options);
  const iframe = document.createElement('iframe');
  iframe.setAttribute('aria-hidden', 'true');
  iframe.setAttribute('data-register-print-frame', 'true');
  iframe.style.position = 'fixed';
  iframe.style.right = '0';
  iframe.style.bottom = '0';
  iframe.style.width = '0';
  iframe.style.height = '0';
  iframe.style.border = '0';
  document.body.appendChild(iframe);

  const win = iframe.contentWindow;
  const doc = win?.document;
  if (!win || !doc) {
    if (iframe.parentNode) {
      iframe.parentNode.removeChild(iframe);
    }
    window.print();
    return () => {};
  }

  let cleaned = false;
  let printTimer: ReturnType<typeof setTimeout> | null = null;
  let fallbackTimer: ReturnType<typeof setTimeout> | null = null;

  const cleanup = () => {
    if (cleaned) return;
    cleaned = true;
    if (printTimer !== null) {
      clearTimeout(printTimer);
      printTimer = null;
    }
    if (fallbackTimer !== null) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    try {
      win.removeEventListener('afterprint', cleanup);
    } catch {
      // ignore if window already detached
    }
    try {
      win.onafterprint = null;
    } catch {
      // ignore if window already detached
    }
    if (iframe.parentNode) {
      iframe.parentNode.removeChild(iframe);
    }
  };

  doc.open();
  doc.write(html);
  doc.close();

  win.addEventListener('afterprint', cleanup);
  win.onafterprint = cleanup;

  // Fallback cleanup only after a generous delay for browsers that do not fire afterprint
  fallbackTimer = setTimeout(cleanup, fallbackCleanupMs);

  printTimer = setTimeout(() => {
    if (cleaned) return;
    win.focus();
    win.print();
  }, 150);

  return cleanup;
}

export async function downloadRegisterCsv(
  endpointPath: string,
  params: Record<string, string | undefined | null>,
  fallbackFilename: string
): Promise<void> {
  const query = new URLSearchParams();
  Object.entries(params).forEach(([key, val]) => {
    if (val !== undefined && val !== null && String(val).trim() !== '') {
      query.set(key, String(val).trim());
    }
  });
  const qs = query.toString();
  const url = qs ? `${endpointPath}?${qs}` : endpointPath;

  const response = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    headers: {
      Accept: 'text/csv, application/json',
    },
  });

  if (!response.ok) {
    let message = `Failed to download CSV (HTTP ${response.status})`;
    try {
      const errJson = await response.json();
      if (errJson?.error) message = errJson.error;
    } catch {
      // ignore non-JSON error body
    }
    throw new Error(message);
  }

  const blob = await response.blob();
  const disposition = response.headers.get('Content-Disposition') || '';
  const match = disposition.match(/filename="?([^"]+)"?/i);
  const filename = match?.[1] || fallbackFilename;

  const objectUrl = window.URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  window.URL.revokeObjectURL(objectUrl);
}
