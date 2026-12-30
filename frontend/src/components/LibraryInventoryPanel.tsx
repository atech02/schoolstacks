import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { useSaveState } from '../hooks/useSaveState';
import { AlertBanner, Badge, Button, Card, FormField, LoadingState, Modal } from './ui';
import { SaveStateIndicator } from './ui/SaveStateIndicator';
import {
  BarcodeLabelPrintModal,
  BarcodeScannerModal,
  Code128BarcodeSvg,
  PrintableCopyLabel,
  QrCodeSvg,
} from './LibraryBarcodeTools';
import { LibraryCirculationPanel } from './LibraryCirculationPanel';

type LibrarySubTab =
  | 'dashboard'
  | 'circulation'
  | 'overdue'
  | 'catalogue'
  | 'categories_shelves'
  | 'accession'
  | 'import'
  | 'stocktakes'
  | 'reports'
  | 'librarians';

const STATUS_BADGE: Record<string, 'success' | 'danger' | 'blue' | 'mustard' | 'neutral'> = {
  available: 'success',
  issued: 'blue',
  under_repair: 'mustard',
  damaged: 'mustard',
  lost: 'danger',
  missing: 'danger',
  withdrawn: 'neutral',
};

const REPORT_OPTIONS = [
  { id: 'catalogue', label: 'Complete Catalogue Report' },
  { id: 'copies', label: 'Physical Copy Register' },
  { id: 'accession', label: 'Accession Register' },
  { id: 'loans', label: 'Borrowing & Loan Register' },
  { id: 'overdue_loans', label: 'Overdue Loans Report' },
  { id: 'by_category', label: 'Inventory by Category' },
  { id: 'by_shelf', label: 'Inventory by Shelf' },
  { id: 'by_condition', label: 'Inventory by Condition' },
  { id: 'acquisitions', label: 'Acquisitions Report' },
  { id: 'donations', label: 'Donations Report' },
  { id: 'lost_withdrawn', label: 'Lost & Withdrawn Books' },
  { id: 'missing', label: 'Missing Copies Report' },
  { id: 'stocktake', label: 'Stocktake Reconciliation' },
];

export const LibraryInventoryPanel: React.FC<{
  schoolName?: string;
  canManageLibrarians?: boolean;
}> = ({ schoolName = 'SchoolStacks Library', canManageLibrarians = false }) => {
  const [subTab, setSubTab] = useState<LibrarySubTab>('dashboard');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  // Dashboard
  const [dashboard, setDashboard] = useState<any>(null);
  const [copySaving, setCopySaving] = useState(false);

  const seqSave = useSaveState<{ prefix: string; pad_width: string }>({
    initialValue: { prefix: 'LIB', pad_width: '6' },
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      setError(null);
      setMessage(null);
      const r = await apiFetch('/api/library/sequence', {
        method: 'PUT',
        body: JSON.stringify(submitted),
      });
      setMessage(r.message);
      const fresh = await apiFetch('/api/library/dashboard');
      setDashboard(fresh);
      return {
        prefix: fresh?.sequence?.prefix || submitted.prefix,
        pad_width: String(fresh?.sequence?.pad_width || submitted.pad_width),
      };
    },
  });
  const seqForm = seqSave.draft;
  const setSeqForm = seqSave.setDraft;
  const syncSeqFromServer = seqSave.syncFromServer;

  // Categories & Shelves
  const [categories, setCategories] = useState<any[]>([]);
  const [shelves, setShelves] = useState<any[]>([]);
  const [catForm, setCatForm] = useState({ name: '', code: '', description: '' });
  const [shelfForm, setShelfForm] = useState({
    library_name: 'Main Library',
    section: '',
    room: '',
    rack: '',
    shelf_code: '',
    capacity: '',
    notes: '',
  });

  // Catalogue & Copies
  const [books, setBooks] = useState<any[]>([]);
  const [bookSearch, setBookSearch] = useState('');
  const [bookCatFilter, setBookCatFilter] = useState('');
  const [bookShelfFilter, setBookShelfFilter] = useState('');
  const [bookModalOpen, setBookModalOpen] = useState(false);
  const [editingBook, setEditingBook] = useState<any | null>(null);
  const [bookForm, setBookForm] = useState({
    title: '',
    subtitle: '',
    authors: '',
    isbn_13: '',
    isbn_10: '',
    publisher: '',
    publication_year: '',
    edition: '',
    language: 'English',
    category_id: '',
    subject_name: '',
    classification_number: '',
    description: '',
  });

  const [selectedBookDetail, setSelectedBookDetail] = useState<any | null>(null);
  const [copyForm, setCopyForm] = useState({
    quantity: '1',
    acquisition_type: 'purchased',
    acquisition_date: new Date().toISOString().slice(0, 10),
    supplier_or_donor: '',
    purchase_price: '',
    currency: 'ZMW',
    condition: 'good',
    shelf_id: '',
    status: 'available',
    notes: '',
  });
  const [editingCopy, setEditingCopy] = useState<any | null>(null);

  // Scanner & Barcode Labels
  const [scannerOpen, setScannerOpen] = useState(false);
  const [scannerMode, setScannerMode] = useState<'lookup' | 'stocktake'>('lookup');
  const [lookupCopy, setLookupCopy] = useState<any | null>(null);
  const [printLabels, setPrintLabels] = useState<PrintableCopyLabel[]>([]);

  // Accession Register
  const [accessionRows, setAccessionRows] = useState<any[]>([]);
  const [accSearch, setAccSearch] = useState('');
  const [accStatusFilter, setAccStatusFilter] = useState('');

  // Import
  const [importFile, setImportFile] = useState<File | null>(null);
  const [importPreview, setImportPreview] = useState<any | null>(null);
  const [duplicateStrategy, setDuplicateStrategy] = useState('skip');
  const [importResult, setImportResult] = useState<any | null>(null);

  // Stocktakes
  const [stocktakes, setStocktakes] = useState<any[]>([]);
  const [activeStocktakeDetail, setActiveStocktakeDetail] = useState<any | null>(null);
  const [newStForm, setNewStForm] = useState({
    title: `Physical Stocktake ${new Date().toISOString().slice(0, 10)}`,
    scope_type: 'all',
    scope_value: '',
    notes: '',
  });
  const [scanInput, setScanInput] = useState('');
  const [scanCondition, setScanCondition] = useState('good');

  // Reports
  const [selectedReport, setSelectedReport] = useState('catalogue');
  const [reportData, setReportData] = useState<any | null>(null);

  // Librarians (Admin only)
  const [librariansData, setLibrariansData] = useState<{ librarians: any[]; eligible_staff: any[] }>({
    librarians: [],
    eligible_staff: [],
  });
  const [appointTeacherId, setAppointTeacherId] = useState('');

  const flashError = (err: any) => {
    setMessage(null);
    setError(err?.message || 'An unexpected library error occurred.');
  };

  const loadDashboard = useCallback(async () => {
    const res = await apiFetch('/api/library/dashboard');
    setDashboard(res);
    if (res?.sequence) {
      syncSeqFromServer({
        prefix: res.sequence.prefix || 'LIB',
        pad_width: String(res.sequence.pad_width || 6),
      });
    }
  }, [syncSeqFromServer]);

  const loadCategoriesAndShelves = useCallback(async () => {
    const [cRes, sRes] = await Promise.all([
      apiFetch('/api/library/categories'),
      apiFetch('/api/library/shelves'),
    ]);
    setCategories(cRes.categories || []);
    setShelves(sRes.shelves || []);
  }, []);

  const loadBooks = useCallback(async () => {
    const params = new URLSearchParams();
    if (bookSearch.trim()) params.set('q', bookSearch.trim());
    if (bookCatFilter) params.set('category_id', bookCatFilter);
    if (bookShelfFilter) params.set('shelf_id', bookShelfFilter);
    const res = await apiFetch(`/api/library/books?${params.toString()}`);
    setBooks(res.books || []);
  }, [bookSearch, bookCatFilter, bookShelfFilter]);

  const loadAccession = useCallback(async () => {
    const params = new URLSearchParams();
    if (accSearch.trim()) params.set('q', accSearch.trim());
    if (accStatusFilter) params.set('status', accStatusFilter);
    const res = await apiFetch(`/api/library/accession-register?${params.toString()}`);
    setAccessionRows(res.entries || []);
  }, [accSearch, accStatusFilter]);

  const loadStocktakes = useCallback(async () => {
    const res = await apiFetch('/api/library/stocktakes');
    setStocktakes(res.stocktakes || []);
  }, []);

  const loadStocktakeDetail = useCallback(async (stId: number) => {
    const res = await apiFetch(`/api/library/stocktakes/${stId}`);
    setActiveStocktakeDetail(res);
  }, []);

  const loadReport = useCallback(async (rt: string) => {
    const res = await apiFetch(`/api/library/reports/${rt}`);
    setReportData(res);
  }, []);

  const loadLibrarians = useCallback(async () => {
    if (!canManageLibrarians) return;
    const res = await apiFetch('/api/library/librarians');
    setLibrariansData(res);
  }, [canManageLibrarians]);

  useEffect(() => {
    setLoading(true);
    setError(null);
    Promise.all([loadDashboard(), loadCategoriesAndShelves()])
      .catch(flashError)
      .finally(() => setLoading(false));
  }, [loadDashboard, loadCategoriesAndShelves]);

  useEffect(() => {
    if (subTab === 'catalogue') loadBooks().catch(flashError);
    else if (subTab === 'accession') loadAccession().catch(flashError);
    else if (subTab === 'stocktakes') loadStocktakes().catch(flashError);
    else if (subTab === 'reports') loadReport(selectedReport).catch(flashError);
    else if (subTab === 'librarians' && canManageLibrarians) loadLibrarians().catch(flashError);
  }, [subTab, loadBooks, loadAccession, loadStocktakes, loadReport, selectedReport, loadLibrarians, canManageLibrarians]);

  const openBookDetail = async (bookId: number) => {
    try {
      const res = await apiFetch(`/api/library/books/${bookId}`);
      setSelectedBookDetail(res.book);
    } catch (err) {
      flashError(err);
    }
  };

  const handleSaveBook = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      const path = editingBook ? `/api/library/books/${editingBook.id}` : '/api/library/books';
      const res = await apiFetch(path, {
        method: editingBook ? 'PUT' : 'POST',
        body: JSON.stringify(bookForm),
      });
      setMessage(res.message);
      setBookModalOpen(false);
      setEditingBook(null);
      await Promise.all([loadBooks(), loadDashboard()]);
    } catch (err) {
      flashError(err);
    }
  };

  const handleRegisterCopies = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedBookDetail) return;
    setError(null);
    try {
      const res = await apiFetch('/api/library/copies', {
        method: 'POST',
        body: JSON.stringify({ ...copyForm, book_id: selectedBookDetail.id }),
      });
      setMessage(res.message);
      await Promise.all([openBookDetail(selectedBookDetail.id), loadBooks(), loadDashboard()]);
    } catch (err) {
      flashError(err);
    }
  };

  const handleScanDetected = async (code: string) => {
    setError(null);
    if (scannerMode === 'stocktake' && activeStocktakeDetail?.stocktake?.id) {
      await handleStocktakeScan(activeStocktakeDetail.stocktake.id, code);
      return;
    }
    try {
      const res = await apiFetch(`/api/library/copies/lookup?code=${encodeURIComponent(code)}`);
      setLookupCopy(res.copy);
    } catch (err) {
      flashError(err);
    }
  };

  const handleStocktakeScan = async (stId: number, code: string) => {
    const trimmed = code.trim();
    if (!trimmed) return;
    setError(null);
    try {
      const res = await apiFetch(`/api/library/stocktakes/${stId}/scan`, {
        method: 'POST',
        body: JSON.stringify({ code: trimmed, observed_condition: scanCondition }),
      });
      setMessage(res.message);
      setScanInput('');
      await Promise.all([loadStocktakeDetail(stId), loadStocktakes(), loadDashboard()]);
    } catch (err) {
      flashError(err);
    }
  };

  const navItems: Array<{ id: LibrarySubTab; label: string; icon: string }> = [
    { id: 'dashboard', label: 'Dashboard', icon: 'bi-speedometer2' },
    { id: 'circulation', label: 'Issue & Return', icon: 'bi-arrow-left-right' },
    { id: 'overdue', label: 'Overdue Loans', icon: 'bi-exclamation-octagon' },
    { id: 'catalogue', label: 'Catalogue & Copies', icon: 'bi-book-half' },
    { id: 'categories_shelves', label: 'Categories & Shelves', icon: 'bi-grid-3x3-gap' },
    { id: 'accession', label: 'Accession Register', icon: 'bi-journal-bookmark-fill' },
    { id: 'import', label: 'Import Inventory', icon: 'bi-file-earmark-arrow-up' },
    { id: 'stocktakes', label: 'Stocktaking', icon: 'bi-upc-scan' },
    { id: 'reports', label: 'Reports', icon: 'bi-bar-chart-line' },
    ...(canManageLibrarians ? [{ id: 'librarians' as LibrarySubTab, label: 'Librarians', icon: 'bi-person-badge' }] : []),
  ];

  return (
    <div style={{ maxWidth: '100%', overflowX: 'hidden' }}>
      {/* Header Banner */}
      <div
        className="rounded-4 p-3 p-md-4 mb-3 text-white d-flex flex-column flex-md-row justify-content-between align-items-start align-items-md-center gap-3"
        style={{ background: 'linear-gradient(135deg, #002583 0%, #0A37A8 100%)' }}
      >
        <div>
          <div className="d-flex align-items-center gap-2 mb-1">
            <i className="bi bi-book-half fs-4" style={{ color: '#FFB800' }} />
            <h2 className="h5 fw-bold mb-0">Physical Library Inventory</h2>
          </div>
          <p className="small mb-0 opacity-75">
            {schoolName} &bull; Physical Books Catalogue, Accession Register, Barcodes &amp; Stocktaking
          </p>
        </div>
        <div className="d-flex flex-wrap gap-2 w-100 w-md-auto justify-content-md-end">
          <Button
            size="sm"
            variant="accent"
            icon="bi-upc-scan"
            onClick={() => {
              setScannerMode('lookup');
              setScannerOpen(true);
            }}
            style={{ minHeight: '40px' }}
          >
            Scan Barcode
          </Button>
          <Button
            size="sm"
            variant="outline"
            icon="bi-plus-circle"
            onClick={() => {
              setEditingBook(null);
              setBookForm({
                title: '', subtitle: '', authors: '', isbn_13: '', isbn_10: '',
                publisher: '', publication_year: '', edition: '', language: 'English',
                category_id: '', subject_name: '', classification_number: '', description: '',
              });
              setBookModalOpen(true);
            }}
            style={{ minHeight: '40px', background: '#ffffff', color: '#002583' }}
          >
            Add Book
          </Button>
        </div>
      </div>

      {/* Responsive Scrollable Sub-Navigation */}
      <div
        className="d-flex gap-2 pb-2 mb-3"
        style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch', scrollbarWidth: 'thin' }}
        role="tablist"
        aria-label="Library Inventory sections"
      >
        {navItems.map((tab) => {
          const active = subTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setSubTab(tab.id)}
              className="btn btn-sm d-flex align-items-center gap-2 flex-shrink-0 fw-semibold"
              style={{
                minHeight: '42px',
                borderRadius: '10px',
                padding: '0 14px',
                background: active ? '#002583' : '#ffffff',
                color: active ? '#ffffff' : '#1e293b',
                border: active ? '1px solid #002583' : '1px solid #cbd5e1',
              }}
            >
              <i className={`bi ${tab.icon}`} style={{ color: active ? '#FFB800' : '#002583' }} />
              <span>{tab.label}</span>
            </button>
          );
        })}
      </div>

      <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />
      <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />

      {loading && !dashboard ? <LoadingState message="Loading physical library inventory..." /> : null}

      {/* ── 1. DASHBOARD ─────────────────────────────────────────────────── */}
      {subTab === 'dashboard' && dashboard && (
        <div className="d-flex flex-column gap-3">
          <div className="row g-2 g-md-3">
            {[
              { label: 'Registered Titles', value: dashboard.metrics.total_titles, color: '#002583', icon: 'bi-journal-text' },
              { label: 'Physical Copies', value: dashboard.metrics.total_copies, color: '#0369A1', icon: 'bi-bookshelf' },
              { label: 'Available Copies', value: dashboard.metrics.available_copies, color: '#059669', icon: 'bi-check-circle-fill' },
              { label: 'Currently Issued', value: dashboard.metrics.issued_copies ?? 0, color: '#2563EB', icon: 'bi-journal-arrow-up' },
              { label: 'Overdue Loans', value: dashboard.metrics.overdue_loans ?? 0, color: '#DC2626', icon: 'bi-exclamation-octagon-fill' },
              { label: 'Damaged Copies', value: dashboard.metrics.damaged_copies, color: '#D97706', icon: 'bi-exclamation-triangle-fill' },
              { label: 'Lost Copies', value: dashboard.metrics.lost_copies ?? 0, color: '#475569', icon: 'bi-archive-fill' },
            ].map((kpi) => (
              <div key={kpi.label} className="col-6 col-sm-4 col-lg">
                <div className="bg-white rounded-3 p-3 border h-100 shadow-sm">
                  <div className="d-flex justify-content-between align-items-center mb-1">
                    <span className="small text-muted fw-semibold">{kpi.label}</span>
                    <i className={`bi ${kpi.icon}`} style={{ color: kpi.color }} />
                  </div>
                  <div className="h4 fw-bold mb-0" style={{ color: kpi.color }}>
                    {kpi.value}
                  </div>
                </div>
              </div>
            ))}
          </div>

          {/* Shortcuts & Active Stocktake */}
          <div className="row g-3">
            <div className="col-lg-7">
              <Card title="Quick Library Actions" subtitle="Manage physical books, copies, shelves, and stocktakes">
                <div className="d-flex flex-wrap gap-2">
                  <Button size="sm" variant="primary" icon="bi-journal-arrow-up" onClick={() => setSubTab('circulation')}>Issue / Return Book</Button>
                  <Button size="sm" variant="outline" icon="bi-exclamation-octagon" onClick={() => setSubTab('overdue')}>Overdue Loans</Button>
                  <Button size="sm" variant="outline" icon="bi-plus-lg" onClick={() => { setEditingBook(null); setBookModalOpen(true); }}>Add Book</Button>
                  <Button size="sm" variant="outline" icon="bi-search" onClick={() => setSubTab('catalogue')}>Search Catalogue</Button>
                  <Button size="sm" variant="outline" icon="bi-file-earmark-arrow-up" onClick={() => setSubTab('import')}>Import Inventory</Button>
                  <Button size="sm" variant="outline" icon="bi-grid-3x3-gap" onClick={() => setSubTab('categories_shelves')}>Categories &amp; Shelves</Button>
                  <Button size="sm" variant="accent" icon="bi-upc-scan" onClick={() => setSubTab('stocktakes')}>Start Stocktake</Button>
                  <Button size="sm" variant="outline" icon="bi-bar-chart-line" onClick={() => setSubTab('reports')}>View Reports</Button>
                </div>
                <div className="mt-3 pt-3 border-top">
                  <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-2">
                    <div className="small fw-semibold">School Accession Sequence ({dashboard.sequence?.next_preview})</div>
                    <SaveStateIndicator
                      status={seqSave.status}
                      error={seqSave.error}
                      lastSavedAt={seqSave.lastSavedAt}
                    />
                  </div>
                  <form
                    className="row g-2 align-items-end"
                    onSubmit={async (e) => {
                      e.preventDefault();
                      await seqSave.save();
                    }}
                  >
                    <div className="col-5 col-sm-4">
                      <label className="small text-muted">Prefix</label>
                      <input
                        className="edu-input"
                        disabled={seqSave.isSaving}
                        value={seqForm.prefix}
                        onChange={(e) => setSeqForm({ ...seqForm, prefix: e.target.value })}
                      />
                    </div>
                    <div className="col-4 col-sm-3">
                      <label className="small text-muted">Digits</label>
                      <input
                        type="number"
                        min={4}
                        max={10}
                        className="edu-input"
                        disabled={seqSave.isSaving}
                        value={seqForm.pad_width}
                        onChange={(e) => setSeqForm({ ...seqForm, pad_width: e.target.value })}
                      />
                    </div>
                    <div className="col-3">
                      <Button
                        type="submit"
                        size="sm"
                        variant="outline"
                        disabled={seqSave.isSaving || !seqSave.isDirty}
                        aria-busy={seqSave.isSaving}
                      >
                        {seqSave.isSaving ? 'Saving...' : 'Save'}
                      </Button>
                    </div>
                  </form>
                </div>
              </Card>
            </div>
            <div className="col-lg-5">
              <Card title="Stocktake Status" subtitle={`Last completed: ${dashboard.metrics.last_stocktake_date ? new Date(dashboard.metrics.last_stocktake_date).toLocaleDateString() : 'None yet'}`}>
                {dashboard.active_stocktake ? (
                  <div>
                    <div className="d-flex justify-content-between align-items-center mb-2">
                      <strong>{dashboard.active_stocktake.reference_code}</strong>
                      <Badge variant="mustard">{dashboard.active_stocktake.progress_pct}% Scanned</Badge>
                    </div>
                    <div className="small text-muted mb-2">{dashboard.active_stocktake.scope_label}</div>
                    <div className="progress mb-2" style={{ height: '10px' }}>
                      <div className="progress-bar" style={{ width: `${dashboard.active_stocktake.progress_pct}%`, background: '#002583' }} />
                    </div>
                    <div className="small d-flex justify-content-between text-muted mb-2">
                      <span>Scanned: {dashboard.active_stocktake.scanned_count}/{dashboard.active_stocktake.expected_count}</span>
                      <span>Missing: {dashboard.active_stocktake.missing_count}</span>
                    </div>
                    <Button size="sm" variant="primary" onClick={() => { setSubTab('stocktakes'); loadStocktakeDetail(dashboard.active_stocktake.id); }}>
                      Continue Stocktake
                    </Button>
                  </div>
                ) : (
                  <p className="small text-muted mb-0">No stocktake currently in progress. Start a physical stocktake from the Stocktaking tab.</p>
                )}
              </Card>
            </div>
          </div>

          <div className="row g-3">
            <div className="col-lg-6">
              <Card
                title="Recent Issues"
                subtitle="Latest physical book copies issued to students"
                actions={<Button size="sm" variant="outline" onClick={() => setSubTab('circulation')}>Manage Loans</Button>}
              >
                {(dashboard.recent_issues || []).length === 0 ? (
                  <p className="small text-muted mb-0">No book loans recorded yet.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.recent_issues.slice(0, 6).map((ln: any) => (
                      <div key={ln.id} className="border rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <div className="fw-semibold small">{ln.book_title}</div>
                          <div className="text-muted" style={{ fontSize: '12px' }}>
                            <code>{ln.accession_number}</code> &bull; {ln.student_name} &bull; Due {ln.due_date}
                          </div>
                        </div>
                        <Badge variant={ln.is_overdue ? 'danger' : ln.status === 'issued' ? 'blue' : 'success'}>
                          {ln.is_overdue ? `Overdue (${ln.overdue_days}d)` : ln.status}
                        </Badge>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
            <div className="col-lg-6">
              <Card
                title="Recent Returns"
                subtitle="Recently returned or closed physical book loans"
              >
                {(dashboard.recent_returns || []).length === 0 ? (
                  <p className="small text-muted mb-0">No book returns recorded yet.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.recent_returns.slice(0, 6).map((ln: any) => (
                      <div key={ln.id} className="border rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <div className="fw-semibold small">{ln.book_title}</div>
                          <div className="text-muted" style={{ fontSize: '12px' }}>
                            <code>{ln.accession_number}</code> &bull; {ln.student_name} &bull; Returned {ln.return_date}
                          </div>
                        </div>
                        <Badge variant={ln.return_condition === 'lost' ? 'danger' : ln.return_condition === 'damaged' ? 'mustard' : 'success'}>
                          {ln.return_condition || ln.status}
                        </Badge>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>

          <div className="row g-3">
            <div className="col-lg-6">
              <Card
                title="Overdue Loans"
                subtitle="Active loans past their due date requiring follow-up"
                actions={<Button size="sm" variant="outline" onClick={() => setSubTab('overdue')}>View All Overdue</Button>}
              >
                {(dashboard.overdue_loans_list || []).length === 0 ? (
                  <p className="small text-muted mb-0">No overdue books at the moment.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.overdue_loans_list.slice(0, 6).map((ln: any) => (
                      <div key={ln.id} className="border border-danger-subtle rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <div className="fw-semibold small">{ln.book_title}</div>
                          <div className="text-muted" style={{ fontSize: '12px' }}>
                            <code>{ln.accession_number}</code> &bull; {ln.student_name} ({ln.student_admission_no}) &bull; Due {ln.due_date}
                          </div>
                        </div>
                        <Badge variant="danger">{ln.overdue_days}d overdue</Badge>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
            <div className="col-lg-6">
              <Card title="Inventory Requiring Attention" subtitle="Damaged, lost, under-repair, or missing physical copies">
                {(dashboard.inventory_attention || []).length === 0 ? (
                  <p className="small text-muted mb-0">All physical inventory copies are in good standing.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.inventory_attention.slice(0, 6).map((c: any) => (
                      <div key={c.id} className="border rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <div className="fw-semibold small">{c.book?.title}</div>
                          <div className="text-muted" style={{ fontSize: '12px' }}>
                            <code>{c.accession_number}</code> &bull; Cond: {c.condition} &bull; {c.shelf_label}
                          </div>
                        </div>
                        <Badge variant={STATUS_BADGE[c.status] || 'mustard'}>{c.status}</Badge>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>

          <div className="row g-3">
            <div className="col-lg-7">
              <Card title="Recent Acquisitions" subtitle="Latest physical book copies added to the accession register">
                {(dashboard.recent_acquisitions || []).length === 0 ? (
                  <p className="small text-muted mb-0">No physical copies registered yet.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.recent_acquisitions.map((c: any) => (
                      <div key={c.id} className="border rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                        <div>
                          <div className="fw-semibold small">{c.book?.title}</div>
                          <div className="text-muted" style={{ fontSize: '12px' }}>
                            <code>{c.accession_number}</code> &bull; {c.acquisition_type} &bull; {c.shelf_label}
                          </div>
                        </div>
                        <Badge variant={STATUS_BADGE[c.status] || 'blue'}>{c.status}</Badge>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
            <div className="col-lg-5">
              <Card title="Recent Inventory Activity" subtitle="Audit trail of physical library changes">
                {(dashboard.recent_activities || []).length === 0 ? (
                  <p className="small text-muted mb-0">No library activity recorded yet.</p>
                ) : (
                  <div className="d-flex flex-column gap-2">
                    {dashboard.recent_activities.slice(0, 8).map((a: any) => (
                      <div key={a.id} className="border-bottom pb-2">
                        <div className="small">{a.message}</div>
                        <div className="text-muted" style={{ fontSize: '11px' }}>
                          {a.actor} &bull; {a.created_at ? new Date(a.created_at).toLocaleString() : ''}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>
        </div>
      )}

      {/* ── 1b. CIRCULATION (ISSUE & RETURN) ─────────────────────────────── */}
      {subTab === 'circulation' && (
        <LibraryCirculationPanel mode="circulation" onMutated={() => { loadDashboard().catch(flashError); }} />
      )}

      {/* ── 1c. OVERDUE MONITORING ───────────────────────────────────────── */}
      {subTab === 'overdue' && (
        <LibraryCirculationPanel mode="overdue" onMutated={() => { loadDashboard().catch(flashError); }} />
      )}

      {/* ── 2. CATALOGUE & PHYSICAL COPIES ───────────────────────────────── */}
      {subTab === 'catalogue' && (
        <Card title="Physical Book Catalogue" subtitle="Search by title, author, ISBN, accession number, barcode, or publisher">
          <div className="row g-2 mb-3">
            <div className="col-12 col-md-5">
              <input
                className="edu-input"
                placeholder="Search title, author, ISBN, accession, barcode..."
                value={bookSearch}
                onChange={(e) => setBookSearch(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') loadBooks().catch(flashError); }}
              />
            </div>
            <div className="col-6 col-md-3">
              <select className="edu-select" value={bookCatFilter} onChange={(e) => setBookCatFilter(e.target.value)}>
                <option value="">All Categories</option>
                {categories.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
              </select>
            </div>
            <div className="col-6 col-md-2">
              <select className="edu-select" value={bookShelfFilter} onChange={(e) => setBookShelfFilter(e.target.value)}>
                <option value="">All Shelves</option>
                {shelves.map((s) => <option key={s.id} value={s.id}>{s.display_label}</option>)}
              </select>
            </div>
            <div className="col-12 col-md-2 d-flex gap-1">
              <Button variant="primary" className="w-100" onClick={() => loadBooks().catch(flashError)}>Filter</Button>
            </div>
          </div>

          {books.length === 0 ? (
            <div className="text-center py-4 text-muted small">No matching books found. Click &ldquo;Add Book&rdquo; to catalogue a title.</div>
          ) : (
            <>
              {/* Mobile card layout (zero horizontal overflow) */}
              <div className="d-md-none d-flex flex-column gap-2">
                {books.map((b) => (
                  <div key={b.id} className="border rounded-3 p-3 bg-white">
                    <div className="d-flex justify-content-between align-items-start gap-2 mb-1">
                      <strong className="small">{b.title}</strong>
                      <Badge variant="blue">{b.available_copies}/{b.total_copies} avail</Badge>
                    </div>
                    <div className="text-muted small mb-1">{b.authors_text || 'Unknown Author'}</div>
                    <div className="text-muted mb-2" style={{ fontSize: '12px' }}>
                      {b.category_name} {b.isbn_13 ? `• ISBN: ${b.isbn_13}` : ''}
                    </div>
                    <div className="d-flex flex-wrap gap-2">
                      <Button size="sm" variant="primary" onClick={() => openBookDetail(b.id)}>Copies ({b.total_copies})</Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => {
                          setEditingBook(b);
                          setBookForm({
                            title: b.title || '', subtitle: b.subtitle || '', authors: (b.authors || []).join('; '),
                            isbn_13: b.isbn_13 || '', isbn_10: b.isbn_10 || '', publisher: b.publisher || '',
                            publication_year: b.publication_year ? String(b.publication_year) : '',
                            edition: b.edition || '', language: b.language || 'English',
                            category_id: b.category_id ? String(b.category_id) : '',
                            subject_name: b.subject_name || '', classification_number: b.classification_number || '',
                            description: b.description || '',
                          });
                          setBookModalOpen(true);
                        }}
                      >
                        Edit
                      </Button>
                    </div>
                  </div>
                ))}
              </div>

              {/* Tablet & Desktop Table */}
              <div className="d-none d-md-block table-responsive">
                <table className="table table-hover align-middle small mb-0">
                  <thead className="table-light">
                    <tr>
                      <th>Title &amp; Authors</th>
                      <th>ISBN</th>
                      <th>Category</th>
                      <th>Copies</th>
                      <th className="text-end">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {books.map((b) => (
                      <tr key={b.id}>
                        <td>
                          <div className="fw-bold">{b.title}</div>
                          <div className="text-muted">{b.authors_text || '—'} {b.publisher ? `• ${b.publisher}` : ''}</div>
                        </td>
                        <td><code>{b.isbn_13 || b.isbn_10 || '—'}</code></td>
                        <td><Badge variant="blue">{b.category_name}</Badge></td>
                        <td>
                          <span className="fw-bold text-success">{b.available_copies}</span> / {b.total_copies}
                        </td>
                        <td className="text-end">
                          <div className="d-inline-flex gap-1">
                            <Button size="sm" variant="primary" onClick={() => openBookDetail(b.id)}>Copies</Button>
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                setEditingBook(b);
                                setBookForm({
                                  title: b.title || '', subtitle: b.subtitle || '', authors: (b.authors || []).join('; '),
                                  isbn_13: b.isbn_13 || '', isbn_10: b.isbn_10 || '', publisher: b.publisher || '',
                                  publication_year: b.publication_year ? String(b.publication_year) : '',
                                  edition: b.edition || '', language: b.language || 'English',
                                  category_id: b.category_id ? String(b.category_id) : '',
                                  subject_name: b.subject_name || '', classification_number: b.classification_number || '',
                                  description: b.description || '',
                                });
                                setBookModalOpen(true);
                              }}
                            >
                              Edit
                            </Button>
                            <Button
                              size="sm"
                              variant="danger"
                              onClick={async () => {
                                try {
                                  const r = await apiFetch(`/api/library/books/${b.id}`, { method: 'DELETE' });
                                  setMessage(r.message);
                                  await Promise.all([loadBooks(), loadDashboard()]);
                                } catch (err) {
                                  flashError(err);
                                }
                              }}
                            >
                              Archive
                            </Button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </Card>
      )}

      {/* ── 3. CATEGORIES & SHELVES ──────────────────────────────────────── */}
      {subTab === 'categories_shelves' && (
        <div className="row g-3">
          <div className="col-lg-6">
            <Card
              title="Book Categories"
              subtitle="Editable school-specific categories"
              actions={
                <Button
                  size="sm"
                  variant="outline"
                  onClick={async () => {
                    try {
                      const r = await apiFetch('/api/library/categories/seed-defaults', { method: 'POST' });
                      setMessage(r.message);
                      await loadCategoriesAndShelves();
                    } catch (err) {
                      flashError(err);
                    }
                  }}
                >
                  Seed 16 Defaults
                </Button>
              }
            >
              <form
                className="row g-2 mb-3"
                onSubmit={async (e) => {
                  e.preventDefault();
                  try {
                    const r = await apiFetch('/api/library/categories', { method: 'POST', body: JSON.stringify(catForm) });
                    setMessage(r.message);
                    setCatForm({ name: '', code: '', description: '' });
                    await loadCategoriesAndShelves();
                  } catch (err) {
                    flashError(err);
                  }
                }}
              >
                <div className="col-7">
                  <input className="edu-input" placeholder="Category name (e.g. Biology)" value={catForm.name} onChange={(e) => setCatForm({ ...catForm, name: e.target.value })} required />
                </div>
                <div className="col-3">
                  <input className="edu-input" placeholder="Code" value={catForm.code} onChange={(e) => setCatForm({ ...catForm, code: e.target.value })} />
                </div>
                <div className="col-2">
                  <Button type="submit" size="sm" variant="primary" className="w-100">Add</Button>
                </div>
              </form>
              <div className="d-flex flex-column gap-2">
                {categories.map((c) => (
                  <div key={c.id} className="border rounded-3 px-3 py-2 d-flex justify-content-between align-items-center">
                    <div>
                      <span className="fw-semibold small">{c.name}</span>{' '}
                      {c.code && <code className="small">{c.code}</code>}
                      <span className="text-muted small ms-2">({c.book_count ?? 0} titles)</span>
                    </div>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={async () => {
                        try {
                          const r = await apiFetch(`/api/library/categories/${c.id}`, { method: 'DELETE' });
                          setMessage(r.message);
                          await loadCategoriesAndShelves();
                        } catch (err) {
                          flashError(err);
                        }
                      }}
                    >
                      Archive
                    </Button>
                  </div>
                ))}
              </div>
            </Card>
          </div>

          <div className="col-lg-6">
            <Card title="Shelf Locations" subtitle="Library > Section > Room > Rack > Shelf">
              <form
                className="row g-2 mb-3"
                onSubmit={async (e) => {
                  e.preventDefault();
                  try {
                    const r = await apiFetch('/api/library/shelves', { method: 'POST', body: JSON.stringify(shelfForm) });
                    setMessage(r.message);
                    setShelfForm({ ...shelfForm, shelf_code: '', rack: '', notes: '' });
                    await loadCategoriesAndShelves();
                  } catch (err) {
                    flashError(err);
                  }
                }}
              >
                <div className="col-6">
                  <input className="edu-input" placeholder="Library Name" value={shelfForm.library_name} onChange={(e) => setShelfForm({ ...shelfForm, library_name: e.target.value })} required />
                </div>
                <div className="col-6">
                  <input className="edu-input" placeholder="Section (e.g. Section A)" value={shelfForm.section} onChange={(e) => setShelfForm({ ...shelfForm, section: e.target.value })} />
                </div>
                <div className="col-4">
                  <input className="edu-input" placeholder="Room" value={shelfForm.room} onChange={(e) => setShelfForm({ ...shelfForm, room: e.target.value })} />
                </div>
                <div className="col-4">
                  <input className="edu-input" placeholder="Rack" value={shelfForm.rack} onChange={(e) => setShelfForm({ ...shelfForm, rack: e.target.value })} />
                </div>
                <div className="col-4">
                  <input className="edu-input" placeholder="Shelf (e.g. Shelf 03)" value={shelfForm.shelf_code} onChange={(e) => setShelfForm({ ...shelfForm, shelf_code: e.target.value })} required />
                </div>
                <div className="col-12 text-end">
                  <Button type="submit" size="sm" variant="primary" icon="bi-plus-circle">Add Shelf Location</Button>
                </div>
              </form>
              <div className="d-flex flex-column gap-2">
                {shelves.map((s) => (
                  <div key={s.id} className="border rounded-3 px-3 py-2 d-flex justify-content-between align-items-center gap-2">
                    <div>
                      <div className="fw-semibold small">{s.display_label}</div>
                      <div className="text-muted" style={{ fontSize: '12px' }}>{s.copy_count ?? 0} active copy/copies</div>
                    </div>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={async () => {
                        try {
                          const r = await apiFetch(`/api/library/shelves/${s.id}`, { method: 'DELETE' });
                          setMessage(r.message);
                          await loadCategoriesAndShelves();
                        } catch (err) {
                          flashError(err);
                        }
                      }}
                    >
                      Archive
                    </Button>
                  </div>
                ))}
              </div>
            </Card>
          </div>
        </div>
      )}

      {/* ── 4. ACCESSION REGISTER ────────────────────────────────────────── */}
      {subTab === 'accession' && (
        <Card
          title="Permanent Accession Register"
          subtitle="Historical record of every physical book copy added to the library"
          actions={
            <div className="d-flex gap-2">
              <Button size="sm" variant="outline" icon="bi-printer" onClick={() => window.print()}>Print</Button>
              <a href="/api/library/accession-register?format=csv" className="edu-btn edu-btn-primary edu-btn-sm text-decoration-none">
                <i className="bi bi-download me-1" /> Export CSV
              </a>
            </div>
          }
        >
          <div className="row g-2 mb-3">
            <div className="col-12 col-sm-7">
              <input className="edu-input" placeholder="Search accession no, barcode, title, supplier..." value={accSearch} onChange={(e) => setAccSearch(e.target.value)} />
            </div>
            <div className="col-8 col-sm-3">
              <select className="edu-select" value={accStatusFilter} onChange={(e) => setAccStatusFilter(e.target.value)}>
                <option value="">All Statuses</option>
                <option value="available">Available</option>
                <option value="issued">Issued</option>
                <option value="under_repair">Under Repair</option>
                <option value="damaged">Damaged</option>
                <option value="missing">Missing</option>
                <option value="lost">Lost</option>
                <option value="withdrawn">Withdrawn</option>
              </select>
            </div>
            <div className="col-4 col-sm-2">
              <Button variant="primary" className="w-100" onClick={() => loadAccession().catch(flashError)}>Search</Button>
            </div>
          </div>

          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle small mb-0">
              <thead className="table-light">
                <tr>
                  <th>Accession No</th>
                  <th>Title &amp; Author</th>
                  <th>Acquisition</th>
                  <th>Price</th>
                  <th>Location</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {accessionRows.map((c) => (
                  <tr key={c.id}>
                    <td><code>{c.accession_number}</code></td>
                    <td>
                      <div className="fw-semibold">{c.book?.title}</div>
                      <div className="text-muted" style={{ fontSize: '11px' }}>{c.book?.authors_text}</div>
                    </td>
                    <td>{c.acquisition_type} ({c.acquisition_date || '—'}) {c.supplier_or_donor ? `• ${c.supplier_or_donor}` : ''}</td>
                    <td>{c.purchase_price !== null ? `${c.currency} ${Number(c.purchase_price).toFixed(2)}` : '—'}</td>
                    <td>{c.shelf_label}</td>
                    <td><Badge variant={STATUS_BADGE[c.status] || 'blue'}>{c.status}</Badge></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {/* ── 5. INVENTORY IMPORT (CSV / XLSX) ─────────────────────────────── */}
      {subTab === 'import' && (
        <Card
          title="Import Physical Library Inventory (CSV / XLSX)"
          subtitle="Download template, upload, review row-level validation, choose duplicate handling, and confirm"
          actions={
            <a href="/api/library/import/template" className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none">
              <i className="bi bi-download me-1" /> Sample CSV Template
            </a>
          }
        >
          <form
            className="row g-2 align-items-end mb-3"
            onSubmit={async (e) => {
              e.preventDefault();
              if (!importFile) return;
              setError(null);
              setImportResult(null);
              try {
                const fd = new FormData();
                fd.append('file', importFile);
                const res = await apiFetch('/api/library/import/preview', { method: 'POST', body: fd });
                setImportPreview(res);
              } catch (err) {
                flashError(err);
              }
            }}
          >
            <div className="col-12 col-md-8">
              <label className="form-label small fw-semibold">Upload CSV or XLSX Inventory File (Max 5 MB)</label>
              <input
                type="file"
                accept=".csv,.xlsx"
                className="form-control"
                onChange={(e) => setImportFile(e.target.files?.[0] || null)}
                required
              />
            </div>
            <div className="col-12 col-md-4">
              <Button type="submit" variant="primary" className="w-100" icon="bi-eye">
                Preview &amp; Validate Rows
              </Button>
            </div>
          </form>

          {importPreview && (
            <div className="border rounded-3 p-3 bg-light mb-3">
              <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
                <div className="d-flex flex-wrap gap-2">
                  <Badge variant="blue">Total: {importPreview.summary.total_rows}</Badge>
                  <Badge variant="success">Valid: {importPreview.summary.valid_rows}</Badge>
                  <Badge variant="danger">Errors: {importPreview.summary.error_rows}</Badge>
                  <Badge variant="mustard">Duplicate Warnings: {importPreview.summary.duplicate_warnings}</Badge>
                </div>
                <div className="d-flex flex-wrap align-items-center gap-2">
                  <select className="edu-select" style={{ width: 'auto' }} value={duplicateStrategy} onChange={(e) => setDuplicateStrategy(e.target.value)}>
                    <option value="skip">Duplicates: Skip matching titles</option>
                    <option value="add_copies_to_existing">Duplicates: Add copies to existing title</option>
                    <option value="create_new_title">Duplicates: Create separate catalogue title</option>
                  </select>
                  <Button
                    variant="accent"
                    disabled={importPreview.summary.valid_rows === 0 || importPreview.summary.error_rows > 0}
                    onClick={async () => {
                      try {
                        const res = await apiFetch('/api/library/import/confirm', {
                          method: 'POST',
                          body: JSON.stringify({
                            rows: importPreview.rows,
                            duplicate_strategy: duplicateStrategy,
                            import_token: importPreview.import_token,
                          }),
                        });
                        setImportResult(res);
                        setMessage(res.message);
                        setImportPreview(null);
                        await Promise.all([loadDashboard(), loadBooks()]);
                      } catch (err) {
                        flashError(err);
                      }
                    }}
                  >
                    Confirm Import ({importPreview.summary.valid_rows} valid)
                  </Button>
                </div>
              </div>

              <div className="table-responsive" style={{ maxHeight: '340px' }}>
                <table className="table table-sm bg-white small mb-0">
                  <thead>
                    <tr>
                      <th>Row</th>
                      <th>Title</th>
                      <th>ISBN / Accession</th>
                      <th>Status</th>
                      <th>Validation Messages</th>
                    </tr>
                  </thead>
                  <tbody>
                    {importPreview.rows.map((r: any) => (
                      <tr key={r.row_number} className={r.valid ? '' : 'table-danger'}>
                        <td>{r.row_number}</td>
                        <td className="fw-semibold">{r.normalized.title || '—'}</td>
                        <td>{r.normalized.isbn_13 || r.normalized.accession_number || 'Auto'}</td>
                        <td><Badge variant={r.valid ? 'success' : 'danger'}>{r.valid ? 'Valid' : 'Error'}</Badge></td>
                        <td>
                          {r.errors.map((e: string, i: number) => <div key={i} className="text-danger">{e}</div>)}
                          {r.warnings.map((w: string, i: number) => <div key={i} className="text-warning-emphasis">{w}</div>)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {importResult && (
            <div className="alert alert-info small mb-0">
              <strong>Import Summary:</strong> {importResult.imported_titles} title(s) and {importResult.imported_copies} copy/copies created,{' '}
              {importResult.skipped_count} skipped, {importResult.rejected_count} rejected.
            </div>
          )}
        </Card>
      )}

      {/* ── 6. PHYSICAL STOCKTAKING ──────────────────────────────────────── */}
      {subTab === 'stocktakes' && (
        <div className="row g-3">
          <div className="col-lg-5">
            <Card title="Start Physical Stocktake" subtitle="Prevent overlapping active stocktakes on the same scope">
              <form
                className="d-flex flex-column gap-2"
                onSubmit={async (e) => {
                  e.preventDefault();
                  try {
                    const res = await apiFetch('/api/library/stocktakes', { method: 'POST', body: JSON.stringify(newStForm) });
                    setMessage(res.message);
                    await Promise.all([loadStocktakes(), loadStocktakeDetail(res.stocktake.id), loadDashboard()]);
                  } catch (err) {
                    flashError(err);
                  }
                }}
              >
                <FormField label="Stocktake Title" required>
                  <input className="edu-input" value={newStForm.title} onChange={(e) => setNewStForm({ ...newStForm, title: e.target.value })} required />
                </FormField>
                <FormField label="Inventory Scope">
                  <select className="edu-select" value={newStForm.scope_type} onChange={(e) => setNewStForm({ ...newStForm, scope_type: e.target.value, scope_value: '' })}>
                    <option value="all">Entire Library Inventory</option>
                    <option value="shelf">Specific Shelf Location</option>
                    <option value="category">Specific Category</option>
                    <option value="library">Library Building / Wing</option>
                    <option value="section">Library Section</option>
                  </select>
                </FormField>
                {newStForm.scope_type === 'shelf' && (
                  <FormField label="Select Shelf" required>
                    <select className="edu-select" value={newStForm.scope_value} onChange={(e) => setNewStForm({ ...newStForm, scope_value: e.target.value })} required>
                      <option value="">-- Choose Shelf --</option>
                      {shelves.map((s) => <option key={s.id} value={s.id}>{s.display_label}</option>)}
                    </select>
                  </FormField>
                )}
                {newStForm.scope_type === 'category' && (
                  <FormField label="Select Category" required>
                    <select className="edu-select" value={newStForm.scope_value} onChange={(e) => setNewStForm({ ...newStForm, scope_value: e.target.value })} required>
                      <option value="">-- Choose Category --</option>
                      {categories.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                    </select>
                  </FormField>
                )}
                {(newStForm.scope_type === 'library' || newStForm.scope_type === 'section') && (
                  <FormField label={newStForm.scope_type === 'library' ? 'Library Name' : 'Section Name'} required>
                    <input className="edu-input" value={newStForm.scope_value} onChange={(e) => setNewStForm({ ...newStForm, scope_value: e.target.value })} required />
                  </FormField>
                )}
                <Button type="submit" variant="primary" icon="bi-play-circle-fill">Start Stocktake Session</Button>
              </form>

              <hr />
              <div className="small fw-bold mb-2">Stocktake History</div>
              <div className="d-flex flex-column gap-2">
                {stocktakes.map((st) => (
                  <button
                    key={st.id}
                    type="button"
                    onClick={() => loadStocktakeDetail(st.id).catch(flashError)}
                    className="btn btn-light border text-start p-2"
                  >
                    <div className="d-flex justify-content-between align-items-center">
                      <strong className="small">{st.reference_code}</strong>
                      <Badge variant={st.status === 'completed' ? 'success' : st.status === 'in_progress' ? 'mustard' : 'neutral'}>{st.status}</Badge>
                    </div>
                    <div className="text-muted" style={{ fontSize: '12px' }}>
                      {st.scope_label} &bull; {st.scanned_count}/{st.expected_count} scanned
                    </div>
                  </button>
                ))}
              </div>
            </Card>
          </div>

          <div className="col-lg-7">
            <Card title="Stocktake Scanning & Reconciliation Workspace" subtitle="Scan copies via mobile camera or USB/Bluetooth scanner">
              {!activeStocktakeDetail ? (
                <p className="small text-muted mb-0">Select a stocktake session on the left or start a new one to begin scanning.</p>
              ) : (
                <div className="d-flex flex-column gap-3">
                  <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
                    <div>
                      <h6 className="fw-bold mb-0">{activeStocktakeDetail.stocktake.reference_code} — {activeStocktakeDetail.stocktake.title}</h6>
                      <div className="small text-muted">{activeStocktakeDetail.stocktake.scope_label}</div>
                    </div>
                    <div className="d-flex gap-2">
                      {activeStocktakeDetail.stocktake.status === 'in_progress' && (
                        <Button
                          size="sm"
                          variant="accent"
                          icon="bi-check2-circle"
                          onClick={async () => {
                            try {
                              const r = await apiFetch(`/api/library/stocktakes/${activeStocktakeDetail.stocktake.id}/complete`, { method: 'POST', body: JSON.stringify({}) });
                              setMessage(r.message);
                              await Promise.all([loadStocktakeDetail(activeStocktakeDetail.stocktake.id), loadStocktakes(), loadDashboard()]);
                            } catch (err) {
                              flashError(err);
                            }
                          }}
                        >
                          Complete Stocktake
                        </Button>
                      )}
                      <a
                        href={`/api/library/reports/stocktake?stocktake_id=${activeStocktakeDetail.stocktake.id}&format=csv`}
                        className="edu-btn edu-btn-outline edu-btn-sm text-decoration-none"
                      >
                        <i className="bi bi-download me-1" /> Reconciliation CSV
                      </a>
                    </div>
                  </div>

                  {/* Progress & Counters */}
                  <div className="row g-2 text-center">
                    {[
                      { label: 'Expected', val: activeStocktakeDetail.discrepancies.expected_count, cls: 'bg-light' },
                      { label: 'Scanned', val: activeStocktakeDetail.discrepancies.scanned_count, cls: 'bg-success-subtle text-success' },
                      { label: 'Missing', val: activeStocktakeDetail.discrepancies.missing_count, cls: 'bg-danger-subtle text-danger' },
                      { label: 'Damaged', val: activeStocktakeDetail.discrepancies.damaged_count, cls: 'bg-warning-subtle text-warning-emphasis' },
                      { label: 'Unexpected', val: activeStocktakeDetail.discrepancies.unexpected_count, cls: 'bg-info-subtle text-info-emphasis' },
                    ].map((m) => (
                      <div key={m.label} className="col">
                        <div className={`rounded-3 p-2 ${m.cls}`}>
                          <div className="fw-bold fs-6">{m.val}</div>
                          <div style={{ fontSize: '11px' }}>{m.label}</div>
                        </div>
                      </div>
                    ))}
                  </div>

                  {activeStocktakeDetail.stocktake.status === 'in_progress' && (
                    <form
                      className="row g-2 align-items-end border rounded-3 p-2 bg-light"
                      onSubmit={(e) => {
                        e.preventDefault();
                        handleStocktakeScan(activeStocktakeDetail.stocktake.id, scanInput);
                      }}
                    >
                      <div className="col-12 col-sm-5">
                        <label className="small fw-semibold">Scan Barcode / Accession No</label>
                        <input
                          className="edu-input"
                          placeholder="Scan or type LIB-000001"
                          value={scanInput}
                          onChange={(e) => setScanInput(e.target.value)}
                          style={{ minHeight: '42px' }}
                        />
                      </div>
                      <div className="col-6 col-sm-3">
                        <label className="small fw-semibold">Observed Condition</label>
                        <select className="edu-select" value={scanCondition} onChange={(e) => setScanCondition(e.target.value)} style={{ minHeight: '42px' }}>
                          <option value="good">Good</option>
                          <option value="new">New</option>
                          <option value="fair">Fair</option>
                          <option value="poor">Poor</option>
                          <option value="damaged">Damaged</option>
                        </select>
                      </div>
                      <div className="col-6 col-sm-4 d-flex gap-1">
                        <Button type="submit" variant="primary" className="flex-grow-1" style={{ minHeight: '42px' }}>Record</Button>
                        <Button
                          type="button"
                          variant="accent"
                          icon="bi-camera-fill"
                          onClick={() => {
                            setScannerMode('stocktake');
                            setScannerOpen(true);
                          }}
                          style={{ minHeight: '42px' }}
                        >
                          Cam
                        </Button>
                      </div>
                    </form>
                  )}

                  {/* Missing copies review & explicit reconciliation */}
                  {activeStocktakeDetail.discrepancies.missing_copies.length > 0 && (
                    <div className="border rounded-3 p-3">
                      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                        <strong className="small text-danger">
                          Flagged Missing Copies ({activeStocktakeDetail.discrepancies.missing_copies.length})
                        </strong>
                        <Button
                          size="sm"
                          variant="danger"
                          onClick={async () => {
                            try {
                              const ids = activeStocktakeDetail.discrepancies.missing_copies.map((c: any) => c.id);
                              const r = await apiFetch(`/api/library/stocktakes/${activeStocktakeDetail.stocktake.id}/reconcile`, {
                                method: 'POST',
                                body: JSON.stringify({ mark_missing_copy_ids: ids }),
                              });
                              setMessage(r.message);
                              await Promise.all([loadStocktakeDetail(activeStocktakeDetail.stocktake.id), loadDashboard()]);
                            } catch (err) {
                              flashError(err);
                            }
                          }}
                        >
                          Confirm Mark as Missing
                        </Button>
                      </div>
                      <div className="small text-muted mb-2">
                        Stocktakes never auto-delete or auto-withdraw copies. Confirm above only after physical verification.
                      </div>
                      <div className="d-flex flex-column gap-1" style={{ maxHeight: '180px', overflowY: 'auto' }}>
                        {activeStocktakeDetail.discrepancies.missing_copies.map((m: any) => (
                          <div key={m.id} className="small border-bottom pb-1 d-flex justify-content-between">
                            <span><code>{m.accession_number}</code> — {m.book?.title}</span>
                            <span className="text-muted">{m.shelf_label}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </Card>
          </div>
        </div>
      )}

      {/* ── 7. LIBRARY REPORTS ───────────────────────────────────────────── */}
      {subTab === 'reports' && (
        <Card
          title="Physical Library Reports"
          subtitle="Printable and CSV-exportable inventory reports (physical inventory only)"
          actions={
            <div className="d-flex gap-2">
              <Button size="sm" variant="outline" icon="bi-printer" onClick={() => window.print()}>Print</Button>
              <a href={`/api/library/reports/${selectedReport}?format=csv`} className="edu-btn edu-btn-primary edu-btn-sm text-decoration-none">
                <i className="bi bi-download me-1" /> Export CSV
              </a>
            </div>
          }
        >
          <div className="row g-2 mb-3">
            <div className="col-12 col-md-6">
              <select className="edu-select" value={selectedReport} onChange={(e) => setSelectedReport(e.target.value)}>
                {REPORT_OPTIONS.map((r) => <option key={r.id} value={r.id}>{r.label}</option>)}
              </select>
            </div>
          </div>
          {reportData && (
            <div className="table-responsive">
              <table className="table table-sm table-striped small mb-0">
                <thead className="table-light">
                  <tr>
                    {(reportData.headers || []).map((h: string) => <th key={h}>{h}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {(reportData.rows || []).length === 0 ? (
                    <tr><td colSpan={(reportData.headers || []).length || 1} className="text-center text-muted py-3">No records match this report.</td></tr>
                  ) : (
                    reportData.rows.map((row: any[], idx: number) => (
                      <tr key={idx}>
                        {row.map((cell, ci) => <td key={ci}>{String(cell ?? '')}</td>)}
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}

      {/* ── 8. LIBRARIAN PERMISSION MANAGEMENT (ADMIN ONLY) ──────────────── */}
      {subTab === 'librarians' && canManageLibrarians && (
        <Card
          title="School Librarian Appointments"
          subtitle="Grant or revoke Library Inventory access for existing staff/teacher accounts without elevating them to Admin"
        >
          <form
            className="row g-2 align-items-end mb-3"
            onSubmit={async (e) => {
              e.preventDefault();
              if (!appointTeacherId) return;
              try {
                const r = await apiFetch('/api/library/librarians', {
                  method: 'POST',
                  body: JSON.stringify({ teacher_id: Number(appointTeacherId) }),
                });
                setMessage(r.message);
                setAppointTeacherId('');
                await loadLibrarians();
              } catch (err) {
                flashError(err);
              }
            }}
          >
            <div className="col-12 col-md-8">
              <label className="small fw-semibold">Appoint Existing Staff Member as Librarian</label>
              <select className="edu-select" value={appointTeacherId} onChange={(e) => setAppointTeacherId(e.target.value)} required>
                <option value="">-- Select Staff / Teacher Account --</option>
                {librariansData.eligible_staff
                  .filter((s) => !s.is_librarian)
                  .map((s) => (
                    <option key={s.teacher_id} value={s.teacher_id}>
                      {s.full_name} ({s.staff_no})
                    </option>
                  ))}
              </select>
            </div>
            <div className="col-12 col-md-4">
              <Button type="submit" variant="primary" className="w-100" icon="bi-person-check-fill">
                Appoint Librarian
              </Button>
            </div>
          </form>

          <div className="d-flex flex-column gap-2">
            {librariansData.librarians.length === 0 ? (
              <p className="small text-muted mb-0">No staff members have been appointed as Librarian yet.</p>
            ) : (
              librariansData.librarians.map((lib) => (
                <div key={lib.id} className="border rounded-3 p-3 d-flex justify-content-between align-items-center flex-wrap gap-2">
                  <div>
                    <div className="fw-bold small">
                      {lib.full_name} <span className="text-muted">({lib.staff_no})</span>
                    </div>
                    <div className="text-muted" style={{ fontSize: '12px' }}>
                      Granted by {lib.granted_by} {lib.granted_at ? `on ${new Date(lib.granted_at).toLocaleDateString()}` : ''}
                    </div>
                  </div>
                  <div className="d-flex align-items-center gap-2">
                    <Badge variant={lib.is_active ? 'success' : 'neutral'}>{lib.is_active ? 'Active Librarian' : 'Revoked'}</Badge>
                    {lib.is_active && (
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={async () => {
                          try {
                            const r = await apiFetch(`/api/library/librarians/${lib.user_id}`, { method: 'DELETE' });
                            setMessage(r.message);
                            await loadLibrarians();
                          } catch (err) {
                            flashError(err);
                          }
                        }}
                      >
                        Revoke
                      </Button>
                    )}
                  </div>
                </div>
              ))
            )}
          </div>
        </Card>
      )}

      {/* ── ADD / EDIT BOOK MODAL ────────────────────────────────────────── */}
      <Modal
        open={bookModalOpen}
        title={editingBook ? `Edit Book: ${editingBook.title}` : 'Catalogue New Physical Book'}
        onClose={() => setBookModalOpen(false)}
        size="lg"
      >
        <form onSubmit={handleSaveBook} className="row g-2">
          <div className="col-12 col-md-8">
            <FormField label="Book Title" required>
              <input className="edu-input" value={bookForm.title} onChange={(e) => setBookForm({ ...bookForm, title: e.target.value })} required />
            </FormField>
          </div>
          <div className="col-12 col-md-4">
            <FormField label="Category">
              <select className="edu-select" value={bookForm.category_id} onChange={(e) => setBookForm({ ...bookForm, category_id: e.target.value })}>
                <option value="">-- Select Category --</option>
                {categories.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
              </select>
            </FormField>
          </div>
          <div className="col-12">
            <FormField label="Author(s) (separate multiple authors with semicolons ';')">
              <input className="edu-input" placeholder="e.g. Chinua Achebe; Ngugi wa Thiong'o" value={bookForm.authors} onChange={(e) => setBookForm({ ...bookForm, authors: e.target.value })} />
            </FormField>
          </div>
          <div className="col-6 col-md-4">
            <FormField label="ISBN-13">
              <input className="edu-input" placeholder="978..." value={bookForm.isbn_13} onChange={(e) => setBookForm({ ...bookForm, isbn_13: e.target.value })} />
            </FormField>
          </div>
          <div className="col-6 col-md-4">
            <FormField label="ISBN-10">
              <input className="edu-input" value={bookForm.isbn_10} onChange={(e) => setBookForm({ ...bookForm, isbn_10: e.target.value })} />
            </FormField>
          </div>
          <div className="col-12 col-md-4">
            <FormField label="Classification / Call No">
              <input className="edu-input" placeholder="e.g. 510 MAC" value={bookForm.classification_number} onChange={(e) => setBookForm({ ...bookForm, classification_number: e.target.value })} />
            </FormField>
          </div>
          <div className="col-6 col-md-4">
            <FormField label="Publisher">
              <input className="edu-input" value={bookForm.publisher} onChange={(e) => setBookForm({ ...bookForm, publisher: e.target.value })} />
            </FormField>
          </div>
          <div className="col-6 col-md-4">
            <FormField label="Publication Year">
              <input type="number" className="edu-input" value={bookForm.publication_year} onChange={(e) => setBookForm({ ...bookForm, publication_year: e.target.value })} />
            </FormField>
          </div>
          <div className="col-12 col-md-4">
            <FormField label="Subject">
              <input className="edu-input" value={bookForm.subject_name} onChange={(e) => setBookForm({ ...bookForm, subject_name: e.target.value })} />
            </FormField>
          </div>
          <div className="col-12 d-flex justify-content-end gap-2 mt-2">
            <Button type="button" variant="outline" onClick={() => setBookModalOpen(false)}>Cancel</Button>
            <Button type="submit" variant="primary">{editingBook ? 'Save Changes' : 'Save Catalogue Title'}</Button>
          </div>
        </form>
      </Modal>

      {/* ── BOOK DETAIL & PHYSICAL COPIES MODAL ──────────────────────────── */}
      <Modal
        open={Boolean(selectedBookDetail)}
        title={selectedBookDetail ? `Physical Copies — ${selectedBookDetail.title}` : ''}
        onClose={() => setSelectedBookDetail(null)}
        size="lg"
      >
        {selectedBookDetail && (
          <div className="d-flex flex-column gap-3">
            <form onSubmit={handleRegisterCopies} className="border rounded-3 p-3 bg-light">
              <div className="fw-bold small mb-2">Register New Physical Copy / Batch</div>
              <div className="row g-2">
                <div className="col-4 col-md-2">
                  <label className="small">Qty</label>
                  <input type="number" min={1} max={100} className="edu-input" value={copyForm.quantity} onChange={(e) => setCopyForm({ ...copyForm, quantity: e.target.value })} required />
                </div>
                <div className="col-8 col-md-4">
                  <label className="small">Shelf Location</label>
                  <select className="edu-select" value={copyForm.shelf_id} onChange={(e) => setCopyForm({ ...copyForm, shelf_id: e.target.value })}>
                    <option value="">-- Unassigned --</option>
                    {shelves.map((s) => <option key={s.id} value={s.id}>{s.display_label}</option>)}
                  </select>
                </div>
                <div className="col-6 col-md-3">
                  <label className="small">Acquisition</label>
                  <select className="edu-select" value={copyForm.acquisition_type} onChange={(e) => setCopyForm({ ...copyForm, acquisition_type: e.target.value })}>
                    <option value="purchased">Purchased</option>
                    <option value="donated">Donated</option>
                    <option value="transferred">Transferred</option>
                    <option value="other">Other</option>
                  </select>
                </div>
                <div className="col-6 col-md-3">
                  <label className="small">Condition</label>
                  <select className="edu-select" value={copyForm.condition} onChange={(e) => setCopyForm({ ...copyForm, condition: e.target.value })}>
                    <option value="new">New</option>
                    <option value="good">Good</option>
                    <option value="fair">Fair</option>
                    <option value="poor">Poor</option>
                    <option value="damaged">Damaged</option>
                  </select>
                </div>
                <div className="col-6 col-md-5">
                  <label className="small">Supplier / Donor</label>
                  <input className="edu-input" value={copyForm.supplier_or_donor} onChange={(e) => setCopyForm({ ...copyForm, supplier_or_donor: e.target.value })} />
                </div>
                <div className="col-6 col-md-3">
                  <label className="small">Price (ZMW)</label>
                  <input type="number" step="0.01" min="0" className="edu-input" value={copyForm.purchase_price} onChange={(e) => setCopyForm({ ...copyForm, purchase_price: e.target.value })} />
                </div>
                <div className="col-12 col-md-4 d-flex align-items-end">
                  <Button type="submit" variant="primary" className="w-100" icon="bi-plus-circle">Register Copies</Button>
                </div>
              </div>
            </form>

            <div className="d-flex justify-content-between align-items-center">
              <strong className="small">Registered Copies ({(selectedBookDetail.copies || []).length})</strong>
              {(selectedBookDetail.copies || []).length > 0 && (
                <Button
                  size="sm"
                  variant="outline"
                  icon="bi-printer"
                  onClick={() =>
                    setPrintLabels(
                      selectedBookDetail.copies.map((c: any) => ({
                        id: c.id,
                        accession_number: c.accession_number,
                        barcode: c.barcode,
                        qr_code_id: c.qr_code_id,
                        title: selectedBookDetail.title,
                        shelf_label: c.shelf_label,
                      }))
                    )
                  }
                >
                  Print All Labels
                </Button>
              )}
            </div>

            <div className="d-flex flex-column gap-2" style={{ maxHeight: '300px', overflowY: 'auto' }}>
              {(selectedBookDetail.copies || []).map((c: any) => (
                <div key={c.id} className="border rounded-3 p-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                  <div>
                    <code className="fw-bold">{c.accession_number}</code>{' '}
                    <Badge variant={STATUS_BADGE[c.status] || 'blue'}>{c.status}</Badge>{' '}
                    <span className="small text-muted">({c.condition}) &bull; {c.shelf_label}</span>
                  </div>
                  <div className="d-flex gap-1">
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() =>
                        setPrintLabels([{
                          id: c.id,
                          accession_number: c.accession_number,
                          barcode: c.barcode,
                          qr_code_id: c.qr_code_id,
                          title: selectedBookDetail.title,
                          shelf_label: c.shelf_label,
                        }])
                      }
                    >
                      Barcode
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => setEditingCopy(c)}>Edit</Button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </Modal>

      {/* ── EDIT COPY STATUS / SHELF MODAL ───────────────────────────────── */}
      <Modal
        open={Boolean(editingCopy)}
        title={editingCopy ? `Update Copy ${editingCopy.accession_number}` : ''}
        onClose={() => {
          if (!copySaving) setEditingCopy(null);
        }}
      >
        {editingCopy && (
          <form
            className="d-flex flex-column gap-2"
            onSubmit={async (e) => {
              e.preventDefault();
              if (copySaving) return;
              setCopySaving(true);
              try {
                const payload: Record<string, any> = {
                  condition: editingCopy.condition,
                  shelf_id: editingCopy.shelf_id || '',
                  notes: editingCopy.notes || '',
                };
                if (editingCopy.status !== 'issued') {
                  payload.status = editingCopy.status;
                }
                const r = await apiFetch(`/api/library/copies/${editingCopy.id}`, {
                  method: 'PUT',
                  body: JSON.stringify(payload),
                });
                setMessage(r.message);
                setEditingCopy(null);
                if (selectedBookDetail) await openBookDetail(selectedBookDetail.id);
                await loadDashboard();
              } catch (err) {
                flashError(err);
              } finally {
                setCopySaving(false);
              }
            }}
          >
            <FormField label="Status (Physical Inventory)">
              {editingCopy.status === 'issued' ? (
                <div className="p-2 rounded-3 border bg-light small text-muted">
                  <strong>Issued</strong> — Process the book return in the <em>Issue &amp; Return</em> tab to change availability status.
                </div>
              ) : (
                <select className="edu-select" disabled={copySaving} value={editingCopy.status} onChange={(e) => setEditingCopy({ ...editingCopy, status: e.target.value })}>
                  <option value="available">Available</option>
                  <option value="under_repair">Under Repair</option>
                  <option value="damaged">Damaged</option>
                  <option value="missing">Missing</option>
                  <option value="lost">Lost</option>
                  <option value="withdrawn">Withdrawn</option>
                </select>
              )}
            </FormField>
            <FormField label="Condition">
              <select className="edu-select" disabled={copySaving} value={editingCopy.condition} onChange={(e) => setEditingCopy({ ...editingCopy, condition: e.target.value })}>
                <option value="new">New</option>
                <option value="good">Good</option>
                <option value="fair">Fair</option>
                <option value="poor">Poor</option>
                <option value="damaged">Damaged</option>
                <option value="lost">Lost</option>
              </select>
            </FormField>
            <FormField label="Shelf Location">
              <select className="edu-select" disabled={copySaving} value={editingCopy.shelf_id || ''} onChange={(e) => setEditingCopy({ ...editingCopy, shelf_id: e.target.value })}>
                <option value="">-- Unassigned --</option>
                {shelves.map((s) => <option key={s.id} value={s.id}>{s.display_label}</option>)}
              </select>
            </FormField>
            <div className="d-flex justify-content-end gap-2 mt-2">
              <Button type="button" variant="outline" disabled={copySaving} onClick={() => setEditingCopy(null)}>Cancel</Button>
              <Button type="submit" variant="primary" disabled={copySaving} aria-busy={copySaving}>
                {copySaving ? 'Saving...' : 'Save Copy'}
              </Button>
            </div>
          </form>
        )}
      </Modal>

      {/* ── SCANNED COPY LOOKUP RESULT MODAL ─────────────────────────────── */}
      <Modal open={Boolean(lookupCopy)} title="Scanned Physical Copy Details" onClose={() => setLookupCopy(null)}>
        {lookupCopy && (
          <div className="d-flex flex-column gap-2 text-center">
            <h6 className="fw-bold mb-0">{lookupCopy.book?.title}</h6>
            <div className="small text-muted">{lookupCopy.book?.authors_text}</div>
            <div className="d-flex justify-content-center align-items-center flex-wrap gap-3 my-2">
              <QrCodeSvg value={lookupCopy.qr_code_id || lookupCopy.barcode || lookupCopy.accession_number} size={96} />
              <Code128BarcodeSvg value={lookupCopy.barcode || lookupCopy.accession_number} />
            </div>
            <div className="d-flex justify-content-center gap-2 mt-1">
              <Badge variant={STATUS_BADGE[lookupCopy.status] || 'blue'}>{lookupCopy.status}</Badge>
              <Badge variant="blue">{lookupCopy.condition}</Badge>
            </div>
            <div className="small text-muted">Location: <strong>{lookupCopy.shelf_label}</strong></div>
          </div>
        )}
      </Modal>

      <BarcodeScannerModal open={scannerOpen} onClose={() => setScannerOpen(false)} onDetected={handleScanDetected} />
      <BarcodeLabelPrintModal open={printLabels.length > 0} onClose={() => setPrintLabels([])} schoolName={schoolName} labels={printLabels} />
    </div>
  );
};
