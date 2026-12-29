import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../services/api';
import { useSaveState } from '../hooks/useSaveState';
import { AlertBanner, Badge, Button, Card, ConfirmDialog, FormField, LoadingState, Modal, StatCard } from './ui';
import { SaveStateIndicator } from './ui/SaveStateIndicator';

interface BoardingAccommodationPanelProps {
  schoolName: string;
  students: Array<{ id: number; admission_no: string; full_name?: string; first_name?: string; last_name?: string; class_name?: string }>;
  onUnsavedChange?: (dirtyOrSaving: boolean) => void;
}

type BoardingTab = 'overview' | 'houses' | 'rooms_beds' | 'allocations' | 'history' | 'reports';

export interface BoardingHouseDraft {
  id: number | null;
  name: string;
  code: string;
  gender_policy: string;
  warden_name: string;
  description: string;
}

export const EMPTY_BOARDING_HOUSE_DRAFT: BoardingHouseDraft = {
  id: null,
  name: '',
  code: '',
  gender_policy: 'mixed',
  warden_name: '',
  description: '',
};

export const BoardingAccommodationPanel: React.FC<BoardingAccommodationPanelProps> = ({
  schoolName,
  students,
  onUnsavedChange,
}) => {
  const [subTab, setSubTab] = useState<BoardingTab>('overview');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const [dashboard, setDashboard] = useState<any>(null);
  const [houses, setHouses] = useState<any[]>([]);
  const [rooms, setRooms] = useState<any[]>([]);
  const [beds, setBeds] = useState<any[]>([]);
  const [allocations, setAllocations] = useState<any[]>([]);
  const [reportType, setReportType] = useState<string>('occupancy');
  const [reportData, setReportData] = useState<any>(null);

  // In-flight locks for boarding write mutations
  const [roomSaving, setRoomSaving] = useState(false);
  const [bedSaving, setBedSaving] = useState(false);
  const [bedStatusSavingId, setBedStatusSavingId] = useState<number | null>(null);
  const [allocSaving, setAllocSaving] = useState(false);
  const [checkoutSaving, setCheckoutSaving] = useState(false);
  const [transferSaving, setTransferSaving] = useState(false);
  const [archiveSaving, setArchiveSaving] = useState(false);

  // Forms
  const [roomForm, setRoomForm] = useState({
    house_id: '',
    room_number: '',
    floor: '',
    capacity: '4',
    notes: '',
  });
  const [bedForm, setBedForm] = useState({
    room_id: '',
    mode: 'batch' as 'batch' | 'single',
    count: '4',
    prefix: 'B',
    bed_code: '',
  });
  const [allocForm, setAllocForm] = useState({
    student_id: '',
    bed_id: '',
    check_in_date: new Date().toISOString().slice(0, 10),
    notes: '',
  });
  const [transferModal, setTransferModal] = useState<{
    open: boolean;
    allocation: any | null;
    target_bed_id: string;
    transfer_date: string;
    notes: string;
  }>({
    open: false,
    allocation: null,
    target_bed_id: '',
    transfer_date: new Date().toISOString().slice(0, 10),
    notes: '',
  });
  const [checkoutModal, setCheckoutModal] = useState<{
    open: boolean;
    allocation: any | null;
    check_out_date: string;
    notes: string;
  }>({
    open: false,
    allocation: null,
    check_out_date: new Date().toISOString().slice(0, 10),
    notes: '',
  });
  const [archiveConfirm, setArchiveConfirm] = useState<{
    open: boolean;
    kind: 'house' | 'room';
    id: number | null;
    label: string;
  }>({ open: false, kind: 'house', id: null, label: '' });

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [dashRes, hRes, rRes, bRes, aRes] = await Promise.all([
        apiFetch('/api/boarding/dashboard'),
        apiFetch('/api/boarding/houses'),
        apiFetch('/api/boarding/rooms'),
        apiFetch('/api/boarding/beds'),
        apiFetch('/api/boarding/allocations?status=all'),
      ]);
      setDashboard(dashRes);
      setHouses(hRes.houses || []);
      setRooms(rRes.rooms || []);
      setBeds(bRes.beds || []);
      setAllocations(aRes.allocations || []);
    } catch (err: any) {
      setError(err?.message || 'Failed to load boarding accommodation data.');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadReport = useCallback(async (rt: string) => {
    try {
      const res = await apiFetch(`/api/boarding/reports/${rt}`);
      setReportData(res);
    } catch (err: any) {
      setError(err?.message || 'Failed to load boarding report.');
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (subTab === 'reports') {
      loadReport(reportType);
    }
  }, [subTab, reportType, loadReport]);

  const availableBeds = beds.filter((b) => b.status === 'available' && !b.is_occupied);
  const activeAllocations = allocations.filter((a) => a.status === 'active');

  const houseSave = useSaveState<BoardingHouseDraft>({
    initialValue: EMPTY_BOARDING_HOUSE_DRAFT,
    enabled: true,
    warnOnUnload: true,
    onSave: async (submitted) => {
      setError(null);
      setMessage(null);
      if (submitted.id) {
        await apiFetch(`/api/boarding/houses/${submitted.id}`, {
          method: 'PUT',
          body: JSON.stringify(submitted),
        });
        setMessage('Boarding house updated.');
      } else {
        await apiFetch('/api/boarding/houses', {
          method: 'POST',
          body: JSON.stringify(submitted),
        });
        setMessage('Boarding house created.');
      }
      await loadAll();
      return { ...EMPTY_BOARDING_HOUSE_DRAFT };
    },
  });

  const houseForm = houseSave.draft;
  const setHouseForm = houseSave.setDraft;

  const anyBoardingMutationActive =
    houseSave.isSaving ||
    roomSaving ||
    bedSaving ||
    bedStatusSavingId !== null ||
    allocSaving ||
    checkoutSaving ||
    transferSaving ||
    archiveSaving;

  useEffect(() => {
    onUnsavedChange?.(houseSave.isDirty || anyBoardingMutationActive);
  }, [onUnsavedChange, houseSave.isDirty, anyBoardingMutationActive]);

  useEffect(() => {
    return () => {
      onUnsavedChange?.(false);
    };
  }, [onUnsavedChange]);

  const handleSelectSubTab = (nextTab: BoardingTab) => {
    if (nextTab === subTab) return;
    if (subTab === 'houses' && (houseSave.isDirty || houseSave.isSaving)) {
      if (houseSave.isSaving) return;
      const leave = window.confirm(
        'You have unsaved Boarding House changes. Switch tab and discard your unsaved changes?'
      );
      if (!leave) return;
      houseSave.syncFromServer({ ...EMPTY_BOARDING_HOUSE_DRAFT }, { force: true });
    }
    setSubTab(nextTab);
  };

  const handleSaveHouse = async (e: React.FormEvent) => {
    e.preventDefault();
    await houseSave.save();
  };

  const handleConfirmArchive = async () => {
    if (archiveSaving || !archiveConfirm.id) return;
    setArchiveSaving(true);
    setError(null);
    setMessage(null);
    try {
      const endpoint =
        archiveConfirm.kind === 'house'
          ? `/api/boarding/houses/${archiveConfirm.id}`
          : `/api/boarding/rooms/${archiveConfirm.id}`;
      const res = await apiFetch(endpoint, { method: 'DELETE' });
      setMessage(res.message || `${archiveConfirm.kind === 'house' ? 'House' : 'Room'} archived.`);
      setArchiveConfirm({ open: false, kind: 'house', id: null, label: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || `Could not archive ${archiveConfirm.kind}.`);
      setArchiveConfirm({ open: false, kind: 'house', id: null, label: '' });
    } finally {
      setArchiveSaving(false);
    }
  };

  const handleCreateRoom = async (e: React.FormEvent) => {
    e.preventDefault();
    if (roomSaving) return;
    setRoomSaving(true);
    setError(null);
    setMessage(null);
    try {
      await apiFetch('/api/boarding/rooms', {
        method: 'POST',
        body: JSON.stringify({
          house_id: Number(roomForm.house_id),
          room_number: roomForm.room_number,
          floor: roomForm.floor,
          capacity: Number(roomForm.capacity),
          notes: roomForm.notes,
        }),
      });
      setMessage('Dormitory room created.');
      setRoomForm({ house_id: roomForm.house_id, room_number: '', floor: '', capacity: '4', notes: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not create room.');
    } finally {
      setRoomSaving(false);
    }
  };

  const handleCreateBeds = async (e: React.FormEvent) => {
    e.preventDefault();
    if (bedSaving) return;
    setBedSaving(true);
    setError(null);
    setMessage(null);
    try {
      const payload =
        bedForm.mode === 'batch'
          ? { room_id: Number(bedForm.room_id), count: Number(bedForm.count), prefix: bedForm.prefix }
          : { room_id: Number(bedForm.room_id), bed_code: bedForm.bed_code };
      const res = await apiFetch('/api/boarding/beds', { method: 'POST', body: JSON.stringify(payload) });
      setMessage(res.message || 'Beds created.');
      setBedForm({ ...bedForm, bed_code: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not create beds.');
    } finally {
      setBedSaving(false);
    }
  };

  const handleBedStatusChange = async (bedId: number, status: string) => {
    if (bedStatusSavingId !== null) return;
    setBedStatusSavingId(bedId);
    setError(null);
    setMessage(null);
    try {
      await apiFetch(`/api/boarding/beds/${bedId}`, { method: 'PUT', body: JSON.stringify({ status }) });
      setMessage('Bed status updated.');
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not update bed status.');
    } finally {
      setBedStatusSavingId(null);
    }
  };

  const handleAllocate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (allocSaving) return;
    setAllocSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch('/api/boarding/allocations', {
        method: 'POST',
        body: JSON.stringify({
          student_id: Number(allocForm.student_id),
          bed_id: Number(allocForm.bed_id),
          check_in_date: allocForm.check_in_date,
          notes: allocForm.notes,
        }),
      });
      setMessage(res.message || 'Student allocated.');
      setAllocForm({ student_id: '', bed_id: '', check_in_date: new Date().toISOString().slice(0, 10), notes: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not allocate student.');
    } finally {
      setAllocSaving(false);
    }
  };

  const handleCheckout = async (e: React.FormEvent) => {
    e.preventDefault();
    if (checkoutSaving || !checkoutModal.allocation) return;
    setCheckoutSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/boarding/allocations/${checkoutModal.allocation.id}/checkout`, {
        method: 'POST',
        body: JSON.stringify({ check_out_date: checkoutModal.check_out_date, notes: checkoutModal.notes }),
      });
      setMessage(res.message || 'Student checked out.');
      setCheckoutModal({ open: false, allocation: null, check_out_date: new Date().toISOString().slice(0, 10), notes: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not check out student.');
    } finally {
      setCheckoutSaving(false);
    }
  };

  const handleTransfer = async (e: React.FormEvent) => {
    e.preventDefault();
    if (transferSaving || !transferModal.allocation) return;
    setTransferSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch(`/api/boarding/allocations/${transferModal.allocation.id}/transfer`, {
        method: 'POST',
        body: JSON.stringify({
          target_bed_id: Number(transferModal.target_bed_id),
          transfer_date: transferModal.transfer_date,
          notes: transferModal.notes,
        }),
      });
      setMessage(res.message || 'Student transferred.');
      setTransferModal({ open: false, allocation: null, target_bed_id: '', transfer_date: new Date().toISOString().slice(0, 10), notes: '' });
      await loadAll();
    } catch (err: any) {
      setError(err?.message || 'Could not transfer student.');
    } finally {
      setTransferSaving(false);
    }
  };

  const handlePrintReport = () => {
    if (!reportData) return;
    const win = window.open('', '_blank', 'width=960,height=720');
    if (!win) {
      window.print();
      return;
    }
    const esc = (v: any) =>
      String(v ?? '').replace(/[<>&"]/g, (ch) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[ch] || ch));
    const headCols = (reportData.headers || []).map((h: string) => `<th>${esc(h)}</th>`).join('');
    const bodyRows = (reportData.rows || [])
      .map((r: any[]) => `<tr>${r.map((c) => `<td>${esc(c)}</td>`).join('')}</tr>`)
      .join('');
    win.document.write(`<!doctype html><html><head><title>Boarding Report — ${esc(schoolName)}</title><style>
      body{font-family:Inter,sans-serif;padding:20px;color:#0f172a}
      h1{color:#002583;font-size:18px;margin:0 0 4px}
      table{width:100%;border-collapse:collapse;margin-top:14px;font-size:12px}
      th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}
      th{background:#002583;color:#fff}
    </style></head><body>
      <h1>${esc(schoolName)} — Boarding Register (${esc(reportType)})</h1>
      <p style="font-size:12px;color:#475569;margin:0;">Generated: ${esc(reportData.generated_at)}</p>
      <table><thead><tr>${headCols}</tr></thead><tbody>${bodyRows}</tbody></table>
    </body></html>`);
    win.document.close();
    win.print();
  };

  if (loading && !dashboard) return <LoadingState message="Loading Boarding Accommodation..." />;

  const sum = dashboard?.summary || {};
  const navTabs: Array<{ id: BoardingTab; label: string; icon: string }> = [
    { id: 'overview', label: 'Overview', icon: 'bi-speedometer2' },
    { id: 'houses', label: 'Boarding Houses', icon: 'bi-houses-fill' },
    { id: 'rooms_beds', label: 'Rooms & Beds', icon: 'bi-door-open-fill' },
    { id: 'allocations', label: 'Student Allocations', icon: 'bi-person-check-fill' },
    { id: 'history', label: 'Transfers & History', icon: 'bi-clock-history' },
    { id: 'reports', label: 'Reports', icon: 'bi-file-earmark-spreadsheet-fill' },
  ];

  return (
    <div style={{ overflowX: 'hidden' }}>
      <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-3">
        <div>
          <h2 className="h4 fw-bold mb-1" style={{ color: '#002583' }}>
            <i className="bi bi-houses-fill me-2" />
            Boarding Accommodation
          </h2>
          <p className="text-muted small mb-0">
            Manage boarding houses, dormitory rooms, individual beds, student check-ins, transfers, and registers.
          </p>
        </div>
        <Button variant="outline" size="sm" icon="bi-arrow-clockwise" onClick={loadAll}>
          Refresh
        </Button>
      </div>

      {error && <AlertBanner variant="danger" message={error} onDismiss={() => setError(null)} />}
      {message && <AlertBanner variant="success" message={message} onDismiss={() => setMessage(null)} />}

      <div className="d-flex gap-2 mb-4 pb-1" style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
        {navTabs.map((t) => (
          <button
            key={t.id}
            type="button"
            className={`btn btn-sm flex-shrink-0 ${subTab === t.id ? 'btn-primary' : 'btn-outline-secondary'}`}
            style={{
              minHeight: '40px',
              background: subTab === t.id ? '#002583' : undefined,
              borderColor: subTab === t.id ? '#002583' : undefined,
            }}
            onClick={() => handleSelectSubTab(t.id)}
          >
            <i className={`bi ${t.icon} me-1`} />
            {t.label}
          </button>
        ))}
      </div>

      {subTab === 'overview' && (
        <>
          <div className="row g-3 mb-4">
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Houses" value={sum.total_houses ?? 0} icon="bi-houses" /></div>
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Rooms" value={sum.total_rooms ?? 0} icon="bi-door-open" /></div>
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Total Beds" value={sum.total_beds ?? 0} icon="bi-grid-3x3-gap" /></div>
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Occupied" value={sum.occupied_beds ?? 0} icon="bi-person-fill-check" /></div>
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Available" value={sum.available_beds ?? 0} icon="bi-check-circle" /></div>
            <div className="col-6 col-md-4 col-lg-2"><StatCard label="Maintenance" value={sum.maintenance_beds ?? 0} icon="bi-tools" /></div>
          </div>
          <Card title="Recent Accommodation Activity">
            {(dashboard?.recent_allocations || []).length === 0 ? (
              <p className="text-muted small mb-0">No boarding allocations recorded yet.</p>
            ) : (
              <div className="table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr>
                      <th>Student</th>
                      <th>House / Room / Bed</th>
                      <th>Check-In</th>
                      <th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(dashboard?.recent_allocations || []).map((a: any) => (
                      <tr key={a.id}>
                        <td><strong>{a.student_name}</strong> <span className="text-muted small">({a.admission_no})</span></td>
                        <td>{a.house_name} &bull; Rm {a.room_number} &bull; {a.bed_code}</td>
                        <td>{a.check_in_date}</td>
                        <td><Badge variant={a.status === 'active' ? 'success' : 'neutral'}>{a.status}</Badge></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        </>
      )}

      {subTab === 'houses' && (
        <div className="row g-3">
          <div className="col-12 col-lg-4">
            <Card title={houseForm.id ? 'Edit Boarding House' : 'Add Boarding House'}>
              <form onSubmit={handleSaveHouse} className="d-flex flex-column gap-2">
                <SaveStateIndicator
                  status={houseSave.status}
                  error={houseSave.error}
                  lastSavedAt={houseSave.lastSavedAt}
                />
                <FormField label="House / Hostel Name">
                  <input className="edu-input" required disabled={houseSave.isSaving} value={houseForm.name} onChange={(e) => setHouseForm({ ...houseForm, name: e.target.value })} placeholder="e.g. Zambezi Boys Hostel" />
                </FormField>
                <FormField label="House Code">
                  <input className="edu-input" required disabled={houseSave.isSaving} value={houseForm.code} onChange={(e) => setHouseForm({ ...houseForm, code: e.target.value.toUpperCase() })} placeholder="e.g. ZAM-B" />
                </FormField>
                <FormField label="Gender Policy">
                  <select className="edu-select" disabled={houseSave.isSaving} value={houseForm.gender_policy} onChange={(e) => setHouseForm({ ...houseForm, gender_policy: e.target.value })}>
                    <option value="boys">Boys</option>
                    <option value="girls">Girls</option>
                    <option value="mixed">Mixed</option>
                  </select>
                </FormField>
                <FormField label="Warden / Matron Name">
                  <input className="edu-input" disabled={houseSave.isSaving} value={houseForm.warden_name} onChange={(e) => setHouseForm({ ...houseForm, warden_name: e.target.value })} placeholder="Optional" />
                </FormField>
                <FormField label="Description">
                  <textarea className="edu-input" rows={2} disabled={houseSave.isSaving} value={houseForm.description} onChange={(e) => setHouseForm({ ...houseForm, description: e.target.value })} />
                </FormField>
                <div className="d-flex gap-2 mt-1">
                  <Button
                    type="submit"
                    variant="primary"
                    disabled={houseSave.isSaving || !houseSave.isDirty}
                    aria-busy={houseSave.isSaving}
                  >
                    {houseSave.isSaving ? 'Saving...' : houseForm.id ? 'Update House' : 'Create House'}
                  </Button>
                  {(houseForm.id || houseSave.isDirty) && (
                    <Button
                      type="button"
                      variant="outline"
                      disabled={houseSave.isSaving}
                      onClick={() => {
                        if (houseSave.isDirty) {
                          const discard = window.confirm(
                            'Discard your unsaved Boarding House changes?'
                          );
                          if (!discard) return;
                        }
                        houseSave.syncFromServer({ ...EMPTY_BOARDING_HOUSE_DRAFT }, { force: true });
                      }}
                    >
                      Cancel
                    </Button>
                  )}
                </div>
              </form>
            </Card>
          </div>
          <div className="col-12 col-lg-8">
            <Card title={`Boarding Houses (${houses.length})`}>
              <div className="table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr>
                      <th>House</th>
                      <th>Policy</th>
                      <th>Warden</th>
                      <th>Rooms / Beds</th>
                      <th>Occupied</th>
                      <th>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {houses.map((h) => (
                      <tr key={h.id}>
                        <td><strong>{h.name}</strong> <span className="text-muted small">({h.code})</span></td>
                        <td className="text-capitalize">{h.gender_policy}</td>
                        <td>{h.warden_name || '—'}</td>
                        <td>{h.room_count} rm / {h.bed_count} beds</td>
                        <td>{h.occupied_count} / {h.bed_count}</td>
                        <td className="d-flex gap-1">
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={houseSave.isSaving || archiveSaving}
                            onClick={() => {
                              if (houseSave.isDirty) {
                                const discard = window.confirm(
                                  'You have unsaved Boarding House changes. Edit another house and discard your unsaved changes?'
                                );
                                if (!discard) return;
                              }
                              houseSave.syncFromServer(
                                {
                                  id: h.id,
                                  name: h.name,
                                  code: h.code,
                                  gender_policy: h.gender_policy,
                                  warden_name: h.warden_name || '',
                                  description: h.description || '',
                                },
                                { force: true }
                              );
                            }}
                          >
                            Edit
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={archiveSaving}
                            onClick={() =>
                              setArchiveConfirm({
                                open: true,
                                kind: 'house',
                                id: h.id,
                                label: `${h.name} (${h.code})`,
                              })
                            }
                          >
                            Archive
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        </div>
      )}

      {subTab === 'rooms_beds' && (
        <div className="row g-3">
          <div className="col-12 col-lg-5">
            <Card title="Add Dormitory Room" className="mb-3">
              <form onSubmit={handleCreateRoom} className="row g-2">
                <div className="col-12">
                  <FormField label="Boarding House">
                    <select className="edu-select" required value={roomForm.house_id} onChange={(e) => setRoomForm({ ...roomForm, house_id: e.target.value })}>
                      <option value="">Select house...</option>
                      {houses.map((h) => <option key={h.id} value={h.id}>{h.name} ({h.code})</option>)}
                    </select>
                  </FormField>
                </div>
                <div className="col-6">
                  <FormField label="Room Number">
                    <input className="edu-input" required value={roomForm.room_number} onChange={(e) => setRoomForm({ ...roomForm, room_number: e.target.value })} placeholder="e.g. D-101" />
                  </FormField>
                </div>
                <div className="col-6">
                  <FormField label="Capacity (Beds)">
                    <input className="edu-input" type="number" min={1} max={500} required value={roomForm.capacity} onChange={(e) => setRoomForm({ ...roomForm, capacity: e.target.value })} />
                  </FormField>
                </div>
                <div className="col-12">
                  <FormField label="Floor / Wing">
                    <input className="edu-input" value={roomForm.floor} onChange={(e) => setRoomForm({ ...roomForm, floor: e.target.value })} placeholder="e.g. Ground Floor" />
                  </FormField>
                </div>
                <div className="col-12">
                  <Button type="submit" variant="primary" disabled={roomSaving} aria-busy={roomSaving}>
                    {roomSaving ? 'Creating Room...' : 'Create Room'}
                  </Button>
                </div>
              </form>
            </Card>

            <Card title="Generate / Add Individual Beds">
              <form onSubmit={handleCreateBeds} className="row g-2">
                <div className="col-12">
                  <FormField label="Target Room">
                    <select className="edu-select" required value={bedForm.room_id} onChange={(e) => setBedForm({ ...bedForm, room_id: e.target.value })}>
                      <option value="">Select room...</option>
                      {rooms.map((r) => (
                        <option key={r.id} value={r.id}>
                          {r.house_name} &bull; Rm {r.room_number} ({r.bed_count}/{r.capacity} beds)
                        </option>
                      ))}
                    </select>
                  </FormField>
                </div>
                <div className="col-12 d-flex gap-2">
                  <button type="button" className={`btn btn-sm ${bedForm.mode === 'batch' ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setBedForm({ ...bedForm, mode: 'batch' })}>Batch Generate</button>
                  <button type="button" className={`btn btn-sm ${bedForm.mode === 'single' ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setBedForm({ ...bedForm, mode: 'single' })}>Single Bed Code</button>
                </div>
                {bedForm.mode === 'batch' ? (
                  <>
                    <div className="col-6">
                      <FormField label="Prefix"><input className="edu-input" value={bedForm.prefix} onChange={(e) => setBedForm({ ...bedForm, prefix: e.target.value.toUpperCase() })} /></FormField>
                    </div>
                    <div className="col-6">
                      <FormField label="Quantity"><input className="edu-input" type="number" min={1} max={100} value={bedForm.count} onChange={(e) => setBedForm({ ...bedForm, count: e.target.value })} /></FormField>
                    </div>
                  </>
                ) : (
                  <div className="col-12">
                    <FormField label="Bed Code"><input className="edu-input" required value={bedForm.bed_code} onChange={(e) => setBedForm({ ...bedForm, bed_code: e.target.value })} placeholder="e.g. B01" /></FormField>
                  </div>
                )}
                <div className="col-12">
                  <Button type="submit" variant="accent" disabled={bedSaving} aria-busy={bedSaving}>
                    {bedSaving ? 'Adding Beds...' : 'Add Bed(s)'}
                  </Button>
                </div>
              </form>
            </Card>
          </div>

          <div className="col-12 col-lg-7">
            <Card title={`Dormitory Rooms (${rooms.length})`} className="mb-3">
              <div className="table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr>
                      <th>House / Room</th>
                      <th>Capacity</th>
                      <th>Occupancy</th>
                      <th>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rooms.map((r) => (
                      <tr key={r.id}>
                        <td><strong>{r.house_name} &bull; Rm {r.room_number}</strong></td>
                        <td>{r.bed_count}/{r.capacity} beds</td>
                        <td>{r.occupied_count} occupied</td>
                        <td>
                          <Button
                            size="sm"
                            variant="danger"
                            onClick={() =>
                              setArchiveConfirm({
                                open: true,
                                kind: 'room',
                                id: r.id,
                                label: `${r.house_name} — Room ${r.room_number}`,
                              })
                            }
                          >
                            Archive
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
            <Card title={`Beds Inventory (${beds.length})`}>
              <div className="table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr>
                      <th>House / Room</th>
                      <th>Bed</th>
                      <th>State</th>
                      <th>Occupant</th>
                      <th>Maintenance</th>
                    </tr>
                  </thead>
                  <tbody>
                    {beds.map((b) => (
                      <tr key={b.id}>
                        <td>{b.house_name} &bull; Rm {b.room_number}</td>
                        <td><strong>{b.bed_code}</strong></td>
                        <td>
                          <Badge variant={b.is_occupied ? 'blue' : b.status === 'available' ? 'success' : 'mustard'}>
                            {b.effective_status}
                          </Badge>
                        </td>
                        <td>{b.occupant ? `${b.occupant.full_name} (${b.occupant.admission_no})` : 'Vacant'}</td>
                        <td>
                          {!b.is_occupied && (
                            <select
                              className="form-select form-select-sm"
                              disabled={bedStatusSavingId === b.id}
                              value={b.status}
                              onChange={(e) => handleBedStatusChange(b.id, e.target.value)}
                            >
                              <option value="available">Available</option>
                              <option value="maintenance">Maintenance</option>
                              <option value="retired">Retired</option>
                            </select>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        </div>
      )}

      {subTab === 'allocations' && (
        <div className="row g-3">
          <div className="col-12 col-lg-4">
            <Card title="Assign Student to Bed">
              <form onSubmit={handleAllocate} className="d-flex flex-column gap-2">
                <FormField label="Student">
                  <select className="edu-select" required value={allocForm.student_id} onChange={(e) => setAllocForm({ ...allocForm, student_id: e.target.value })}>
                    <option value="">Select student...</option>
                    {students.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.full_name || `${s.first_name || ''} ${s.last_name || ''}`.trim()} ({s.admission_no})
                      </option>
                    ))}
                  </select>
                </FormField>
                <FormField label="Available Bed">
                  <select className="edu-select" required value={allocForm.bed_id} onChange={(e) => setAllocForm({ ...allocForm, bed_id: e.target.value })}>
                    <option value="">Select vacant bed ({availableBeds.length} available)...</option>
                    {availableBeds.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.house_name} &bull; Rm {b.room_number} &bull; Bed {b.bed_code}
                      </option>
                    ))}
                  </select>
                </FormField>
                <FormField label="Check-In Date">
                  <input className="edu-input" type="date" required value={allocForm.check_in_date} onChange={(e) => setAllocForm({ ...allocForm, check_in_date: e.target.value })} />
                </FormField>
                <FormField label="Notes">
                  <input className="edu-input" value={allocForm.notes} onChange={(e) => setAllocForm({ ...allocForm, notes: e.target.value })} placeholder="Optional notes" />
                </FormField>
                <Button type="submit" variant="primary" disabled={allocSaving} aria-busy={allocSaving}>
                  {allocSaving ? 'Allocating...' : 'Allocate Bed'}
                </Button>
              </form>
            </Card>
          </div>
          <div className="col-12 col-lg-8">
            <Card title={`Active Boarding Allocations (${activeAllocations.length})`}>
              {/* Mobile stacked cards (no horizontal scroll on 375px / 390px) */}
              <div className="d-md-none d-flex flex-column gap-2">
                {activeAllocations.length === 0 ? (
                  <p className="text-muted small mb-0">No active boarding allocations.</p>
                ) : (
                  activeAllocations.map((a) => (
                    <div key={a.id} className="border rounded-3 p-3 bg-white">
                      <div className="d-flex justify-content-between align-items-start gap-2 mb-1">
                        <div>
                          <div className="fw-bold">{a.student_name}</div>
                          <div className="small text-muted">{a.admission_no}{a.class_name ? ` • ${a.class_name}` : ''}</div>
                        </div>
                        <Badge variant="success">Active</Badge>
                      </div>
                      <div className="small mb-2">
                        <strong>{a.house_name}</strong> &bull; Rm {a.room_number} &bull; Bed <strong>{a.bed_code}</strong>
                        <div className="text-muted">Check-In: {a.check_in_date}</div>
                      </div>
                      <div className="d-flex gap-2">
                        <Button
                          size="sm"
                          variant="outline"
                          className="flex-grow-1"
                          style={{ minHeight: '40px' }}
                          onClick={() => setTransferModal({ open: true, allocation: a, target_bed_id: '', transfer_date: new Date().toISOString().slice(0, 10), notes: '' })}
                        >
                          Transfer
                        </Button>
                        <Button
                          size="sm"
                          variant="danger"
                          className="flex-grow-1"
                          style={{ minHeight: '40px' }}
                          onClick={() => setCheckoutModal({ open: true, allocation: a, check_out_date: new Date().toISOString().slice(0, 10), notes: '' })}
                        >
                          Check Out
                        </Button>
                      </div>
                    </div>
                  ))
                )}
              </div>

              {/* Tablet / Desktop table */}
              <div className="d-none d-md-block table-responsive">
                <table className="table table-sm align-middle mb-0">
                  <thead>
                    <tr>
                      <th>Student</th>
                      <th>Class</th>
                      <th>Bed Location</th>
                      <th>Check-In</th>
                      <th>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {activeAllocations.map((a) => (
                      <tr key={a.id}>
                        <td><strong>{a.student_name}</strong><div className="small text-muted">{a.admission_no}</div></td>
                        <td>{a.class_name || '—'}</td>
                        <td>{a.house_name} &bull; Rm {a.room_number} &bull; <strong>{a.bed_code}</strong></td>
                        <td>{a.check_in_date}</td>
                        <td className="d-flex gap-1 flex-wrap">
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => setTransferModal({ open: true, allocation: a, target_bed_id: '', transfer_date: new Date().toISOString().slice(0, 10), notes: '' })}
                          >
                            Transfer
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            onClick={() => setCheckoutModal({ open: true, allocation: a, check_out_date: new Date().toISOString().slice(0, 10), notes: '' })}
                          >
                            Check Out
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        </div>
      )}

      {subTab === 'history' && (
        <Card title={`Complete Allocation & Transfer History (${allocations.length})`}>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead>
                <tr>
                  <th>Student</th>
                  <th>House / Room / Bed</th>
                  <th>Check-In</th>
                  <th>Check-Out</th>
                  <th>Status</th>
                  <th>Notes</th>
                </tr>
              </thead>
              <tbody>
                {allocations.map((a) => (
                  <tr key={a.id}>
                    <td><strong>{a.student_name}</strong> ({a.admission_no})</td>
                    <td>{a.house_name} &bull; Rm {a.room_number} &bull; {a.bed_code}</td>
                    <td>{a.check_in_date}</td>
                    <td>{a.check_out_date || '—'}</td>
                    <td><Badge variant={a.status === 'active' ? 'success' : a.status === 'transferred' ? 'blue' : 'neutral'}>{a.status}</Badge></td>
                    <td className="small text-muted">{a.notes || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {subTab === 'reports' && (
        <Card title="Boarding Registers & Reports">
          <div className="d-flex flex-wrap gap-2 align-items-center justify-content-between mb-3">
            <select className="edu-select" style={{ maxWidth: '280px' }} value={reportType} onChange={(e) => setReportType(e.target.value)}>
              <option value="occupancy">Occupancy Register</option>
              <option value="available_beds">Available Beds Report</option>
              <option value="house_room_register">House & Room Register</option>
              <option value="student_history">Student Accommodation History</option>
            </select>
            <div className="d-flex gap-2">
              <a className="btn btn-sm btn-outline-primary" href={`/api/boarding/reports/${reportType}?format=csv`} download>
                <i className="bi bi-download me-1" />Download CSV
              </a>
              <Button size="sm" variant="accent" icon="bi-printer" onClick={handlePrintReport}>Print Register</Button>
            </div>
          </div>
          {reportData && (
            <div className="table-responsive">
              <table className="table table-sm table-bordered mb-0">
                <thead>
                  <tr>{(reportData.headers || []).map((h: string) => <th key={h}>{h}</th>)}</tr>
                </thead>
                <tbody>
                  {(reportData.rows || []).map((row: any[], i: number) => (
                    <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}

      <Modal
        open={checkoutModal.open}
        title="Check Out Student"
        onClose={() => {
          if (!checkoutSaving) setCheckoutModal({ ...checkoutModal, open: false });
        }}
      >
        <form onSubmit={handleCheckout} className="d-flex flex-column gap-2">
          <p className="small text-muted mb-1">
            Checking out <strong>{checkoutModal.allocation?.student_name}</strong> from {checkoutModal.allocation?.house_name} / Rm {checkoutModal.allocation?.room_number} / Bed {checkoutModal.allocation?.bed_code}.
          </p>
          <FormField label="Check-Out Date">
            <input className="edu-input" type="date" required disabled={checkoutSaving} value={checkoutModal.check_out_date} onChange={(e) => setCheckoutModal({ ...checkoutModal, check_out_date: e.target.value })} />
          </FormField>
          <FormField label="Notes">
            <input className="edu-input" disabled={checkoutSaving} value={checkoutModal.notes} onChange={(e) => setCheckoutModal({ ...checkoutModal, notes: e.target.value })} />
          </FormField>
          <Button type="submit" variant="danger" disabled={checkoutSaving} aria-busy={checkoutSaving}>
            {checkoutSaving ? 'Checking Out...' : 'Confirm Check-Out'}
          </Button>
        </form>
      </Modal>

      <Modal
        open={transferModal.open}
        title="Transfer Student to New Bed"
        onClose={() => {
          if (!transferSaving) setTransferModal({ ...transferModal, open: false });
        }}
      >
        <form onSubmit={handleTransfer} className="d-flex flex-column gap-2">
          <p className="small text-muted mb-1">
            Transferring <strong>{transferModal.allocation?.student_name}</strong> from {transferModal.allocation?.house_name} / Rm {transferModal.allocation?.room_number} / Bed {transferModal.allocation?.bed_code}.
          </p>
          <FormField label="Target Available Bed">
            <select className="edu-select" required disabled={transferSaving} value={transferModal.target_bed_id} onChange={(e) => setTransferModal({ ...transferModal, target_bed_id: e.target.value })}>
              <option value="">Select vacant bed...</option>
              {availableBeds.map((b) => (
                <option key={b.id} value={b.id}>{b.house_name} &bull; Rm {b.room_number} &bull; Bed {b.bed_code}</option>
              ))}
            </select>
          </FormField>
          <FormField label="Transfer Date">
            <input className="edu-input" type="date" required disabled={transferSaving} value={transferModal.transfer_date} onChange={(e) => setTransferModal({ ...transferModal, transfer_date: e.target.value })} />
          </FormField>
          <FormField label="Transfer Reason / Notes">
            <input className="edu-input" disabled={transferSaving} value={transferModal.notes} onChange={(e) => setTransferModal({ ...transferModal, notes: e.target.value })} />
          </FormField>
          <Button type="submit" variant="primary" disabled={transferSaving} aria-busy={transferSaving}>
            {transferSaving ? 'Transferring...' : 'Confirm Atomic Transfer'}
          </Button>
        </form>
      </Modal>

      <ConfirmDialog
        open={archiveConfirm.open}
        title={`Archive ${archiveConfirm.kind === 'house' ? 'Boarding House' : 'Dormitory Room'}?`}
        message={`Are you sure you want to archive "${archiveConfirm.label}"? It will no longer be available for new allocations, while all historical boarding records remain preserved. Archiving is blocked if any active student allocations exist.`}
        confirmLabel="Confirm Archive"
        confirmVariant="danger"
        loading={archiveSaving}
        onConfirm={handleConfirmArchive}
        onClose={() => setArchiveConfirm((prev) => (archiveSaving ? prev : { open: false, kind: 'house', id: null, label: '' }))}
      />
    </div>
  );
};
