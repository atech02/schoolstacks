import React, { useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '../services/api';
import { useSaveState } from '../hooks/useSaveState';
import { SaveStateIndicator } from './ui/SaveStateIndicator';
import {
  AlertBanner,
  Badge,
  Button,
  Card,
  ConfirmDialog,
  FormField,
  LoadingState,
} from './ui';

export type AssetSlot = 'headteacher_signature' | 'school_stamp' | 'class_teacher_signature';
export type SlotBusyAction = 'uploading' | 'deleting';

export interface SlotPayload {
  slot: AssetSlot;
  has_image: boolean;
  mime_type: string | null;
  updated_at: string | null;
  preview_url: string | null;
}

export function mergeSlotAssetUpdate(
  prev: Record<AssetSlot, SlotPayload> | null,
  slot: AssetSlot,
  responseAssets?: Record<AssetSlot, SlotPayload> | null
): Record<AssetSlot, SlotPayload> | null {
  if (!responseAssets || !responseAssets[slot]) {
    return prev;
  }
  if (!prev) {
    return { ...responseAssets };
  }
  return {
    ...prev,
    [slot]: responseAssets[slot],
  };
}

export function isSlotMutationBusy(
  busySlots: Partial<Record<AssetSlot, SlotBusyAction>>,
  slot: AssetSlot
): boolean {
  return Boolean(busySlots[slot]);
}

interface ReportCardAssetsMetadata {
  headteacher_name: string;
  headteacher_title: string;
  class_teacher_name: string;
  class_teacher_title: string;
}

interface ReportCardAssetsResponse {
  school_id: number;
  assets: Record<AssetSlot, SlotPayload>;
  metadata: ReportCardAssetsMetadata;
  updated_at: string | null;
}

const EMPTY_METADATA: ReportCardAssetsMetadata = {
  headteacher_name: '',
  headteacher_title: '',
  class_teacher_name: '',
  class_teacher_title: '',
};

const MAX_BYTES = 2 * 1024 * 1024;
const ACCEPTED_TYPES = ['image/png', 'image/jpeg', 'image/webp'];

const SLOT_CONFIG: Array<{
  slot: AssetSlot;
  title: string;
  subtitle: string;
  badgeLabel: string;
  previewMaxHeight: number;
  previewMaxWidth: number;
}> = [
  {
    slot: 'headteacher_signature',
    title: 'Headteacher / Principal Signature',
    subtitle: 'Displayed above the Headteacher signature line on generated report cards.',
    badgeLabel: 'School-Level',
    previewMaxHeight: 52,
    previewMaxWidth: 180,
  },
  {
    slot: 'school_stamp',
    title: 'Official School Stamp',
    subtitle: 'Displayed in the official stamp column of generated report cards.',
    badgeLabel: 'Official Stamp',
    previewMaxHeight: 72,
    previewMaxWidth: 130,
  },
  {
    slot: 'class_teacher_signature',
    title: 'Default Class-Teacher Signature',
    subtitle: 'Optional school-level default signature for the Class Teacher column.',
    badgeLabel: 'Optional Default',
    previewMaxHeight: 52,
    previewMaxWidth: 180,
  },
];

export const ReportCardAssetsPanel: React.FC = () => {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [assets, setAssets] = useState<Record<AssetSlot, SlotPayload> | null>(null);
  const [busySlots, setBusySlots] = useState<Partial<Record<AssetSlot, SlotBusyAction>>>({});
  const [confirmDeleteSlot, setConfirmDeleteSlot] = useState<AssetSlot | null>(null);
  const [slotErrors, setSlotErrors] = useState<Partial<Record<AssetSlot, string>>>({});
  const [slotSuccess, setSlotSuccess] = useState<Partial<Record<AssetSlot, string>>>({});
  const [slotCacheBust, setSlotCacheBust] = useState<Record<AssetSlot, number>>({
    headteacher_signature: 0,
    school_stamp: 0,
    class_teacher_signature: 0,
  });

  const fileInputRefs = useRef<Record<AssetSlot, HTMLInputElement | null>>({
    headteacher_signature: null,
    school_stamp: null,
    class_teacher_signature: null,
  });

  const metadataSave = useSaveState<ReportCardAssetsMetadata>({
    initialValue: EMPTY_METADATA,
    onSave: async (draft) => {
      const res = await apiFetch<ReportCardAssetsResponse & { message?: string }>(
        '/api/admin/report-card-assets/metadata',
        {
          method: 'PUT',
          body: JSON.stringify({
            headteacher_name: draft.headteacher_name.trim(),
            headteacher_title: draft.headteacher_title.trim(),
            class_teacher_name: draft.class_teacher_name.trim(),
            class_teacher_title: draft.class_teacher_title.trim(),
          }),
        }
      );
      return {
        headteacher_name: res.metadata?.headteacher_name || '',
        headteacher_title: res.metadata?.headteacher_title || '',
        class_teacher_name: res.metadata?.class_teacher_name || '',
        class_teacher_title: res.metadata?.class_teacher_title || '',
      };
    },
  });

  const loadAssets = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const res = await apiFetch<ReportCardAssetsResponse>('/api/admin/report-card-assets');
      setAssets(res.assets);
      metadataSave.syncFromServer(
        {
          headteacher_name: res.metadata?.headteacher_name || '',
          headteacher_title: res.metadata?.headteacher_title || '',
          class_teacher_name: res.metadata?.class_teacher_name || '',
          class_teacher_title: res.metadata?.class_teacher_title || '',
        },
        { force: true }
      );
    } catch (err: any) {
      setLoadError(err?.message || 'Unable to load report-card signature and stamp settings.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadAssets();
  }, [loadAssets]);

  const handleFileChange = async (slot: AssetSlot, file: File | null) => {
    if (isSlotMutationBusy(busySlots, slot)) return;
    setSlotErrors((prev) => ({ ...prev, [slot]: undefined }));
    setSlotSuccess((prev) => ({ ...prev, [slot]: undefined }));

    if (!file) return;

    if (file.size <= 0) {
      setSlotErrors((prev) => ({ ...prev, [slot]: 'Selected image file is empty.' }));
      return;
    }
    if (file.size > MAX_BYTES) {
      setSlotErrors((prev) => ({ ...prev, [slot]: 'Image exceeds the 2 MB maximum size limit.' }));
      return;
    }
    if (file.type && !ACCEPTED_TYPES.includes(file.type.toLowerCase())) {
      setSlotErrors((prev) => ({
        ...prev,
        [slot]: 'Invalid format. Please upload a PNG, JPEG, or WEBP image.',
      }));
      return;
    }

    const formData = new FormData();
    formData.append('file', file);

    setBusySlots((prev) => ({ ...prev, [slot]: 'uploading' }));
    try {
      const res = await apiFetch<ReportCardAssetsResponse & { message?: string }>(
        `/api/admin/report-card-assets/${slot}`,
        {
          method: 'POST',
          body: formData,
        }
      );
      setAssets((prev) => mergeSlotAssetUpdate(prev, slot, res.assets));
      setSlotCacheBust((prev) => ({ ...prev, [slot]: (prev[slot] || 0) + 1 }));
      setSlotSuccess((prev) => ({
        ...prev,
        [slot]: res.message || 'Image saved successfully.',
      }));
    } catch (err: any) {
      setSlotErrors((prev) => ({
        ...prev,
        [slot]: err?.message || 'Failed to upload image.',
      }));
    } finally {
      setBusySlots((prev) => {
        const next = { ...prev };
        delete next[slot];
        return next;
      });
      const inputEl = fileInputRefs.current[slot];
      if (inputEl) inputEl.value = '';
    }
  };

  const handleConfirmDelete = async () => {
    const slot = confirmDeleteSlot;
    if (!slot || isSlotMutationBusy(busySlots, slot)) return;
    setConfirmDeleteSlot(null);
    setBusySlots((prev) => ({ ...prev, [slot]: 'deleting' }));
    setSlotErrors((prev) => ({ ...prev, [slot]: undefined }));
    setSlotSuccess((prev) => ({ ...prev, [slot]: undefined }));
    try {
      const res = await apiFetch<ReportCardAssetsResponse & { message?: string }>(
        `/api/admin/report-card-assets/${slot}`,
        { method: 'DELETE' }
      );
      setAssets((prev) => mergeSlotAssetUpdate(prev, slot, res.assets));
      setSlotCacheBust((prev) => ({ ...prev, [slot]: (prev[slot] || 0) + 1 }));
      setSlotSuccess((prev) => ({
        ...prev,
        [slot]: res.message || 'Image removed.',
      }));
    } catch (err: any) {
      setSlotErrors((prev) => ({
        ...prev,
        [slot]: err?.message || 'Failed to delete image.',
      }));
    } finally {
      setBusySlots((prev) => {
        const next = { ...prev };
        delete next[slot];
        return next;
      });
    }
  };

  const buildPreviewSrc = (slot: AssetSlot, slotData?: SlotPayload | null): string | null => {
    if (!slotData?.has_image || !slotData.preview_url) return null;
    const sep = slotData.preview_url.includes('?') ? '&' : '?';
    return `${slotData.preview_url}${sep}cb=${slotCacheBust[slot] || 0}`;
  };

  const confirmSlotTitle =
    SLOT_CONFIG.find((c) => c.slot === confirmDeleteSlot)?.title || 'this report-card asset';

  return (
    <div className="mt-4">
      <Card
        title="Report Card Signatures & Official School Stamp"
        subtitle="Manage private school-level signature and stamp images embedded into official report-card PDFs and printouts"
        actions={
          <Badge variant="blue">PNG, JPEG, WEBP &bull; Max 2 MB</Badge>
        }
      >
        <div
          className="alert alert-info py-2 px-3 small mb-3 d-flex align-items-start gap-2"
          role="note"
        >
          <i className="bi bi-info-circle-fill mt-1" aria-hidden="true" />
          <div>
            <strong>Clarification:</strong> Class-teacher signature is a school-level default image,
            not an individual teacher&apos;s signature or a cryptographic/electronic signature.
            Transparent PNG images produce the cleanest print appearance.
          </div>
        </div>

        {loadError && (
          <AlertBanner
            variant="danger"
            message={loadError}
            onDismiss={() => setLoadError(null)}
          />
        )}

        {loading ? (
          <LoadingState message="Loading report-card signature and stamp assets..." />
        ) : (
          <>
            <div className="row g-3 mb-4">
              {SLOT_CONFIG.map((cfg) => {
                const slotData = assets?.[cfg.slot];
                const previewSrc = buildPreviewSrc(cfg.slot, slotData);
                const slotAction = busySlots[cfg.slot];
                const isUploading = slotAction === 'uploading';
                const isDeleting = slotAction === 'deleting';
                const busy = isSlotMutationBusy(busySlots, cfg.slot);
                const errMsg = slotErrors[cfg.slot];
                const okMsg = slotSuccess[cfg.slot];

                return (
                  <div className="col-12 col-md-4" key={cfg.slot}>
                    <div className="border rounded-3 p-3 h-100 d-flex flex-column justify-content-between bg-light">
                      <div>
                        <div className="d-flex justify-content-between align-items-start gap-2 mb-1">
                          <h6 className="fw-bold mb-0">{cfg.title}</h6>
                          <Badge variant={slotData?.has_image ? 'success' : 'neutral'}>
                            {slotData?.has_image ? 'Uploaded' : cfg.badgeLabel}
                          </Badge>
                        </div>
                        <p className="text-muted small mb-3">{cfg.subtitle}</p>

                        <div
                          className="border rounded-2 bg-white d-flex align-items-center justify-content-center mb-3 p-2"
                          style={{ minHeight: 96 }}
                        >
                          {previewSrc ? (
                            <img
                              src={previewSrc}
                              alt={`${cfg.title} preview`}
                              style={{
                                maxHeight: cfg.previewMaxHeight,
                                maxWidth: cfg.previewMaxWidth,
                                objectFit: 'contain',
                              }}
                            />
                          ) : (
                            <span className="text-muted small">No image uploaded</span>
                          )}
                        </div>

                        {errMsg && (
                          <div className="alert alert-danger py-1 px-2 small mb-2" role="alert">
                            {errMsg}
                          </div>
                        )}
                        {okMsg && (
                          <div className="alert alert-success py-1 px-2 small mb-2" role="status">
                            {okMsg}
                          </div>
                        )}
                      </div>

                      <div>
                        <input
                          ref={(el) => {
                            fileInputRefs.current[cfg.slot] = el;
                          }}
                          type="file"
                          accept="image/png,image/jpeg,image/webp"
                          className="d-none"
                          aria-label={`Upload ${cfg.title}`}
                          onChange={(e) =>
                            handleFileChange(cfg.slot, e.target.files?.[0] || null)
                          }
                        />
                        <div className="d-flex flex-wrap gap-2">
                          <Button
                            size="sm"
                            variant="primary"
                            icon={slotData?.has_image ? 'bi-arrow-repeat' : 'bi-upload'}
                            disabled={busy}
                            onClick={() => fileInputRefs.current[cfg.slot]?.click()}
                          >
                            {isUploading ? 'Uploading...' : slotData?.has_image ? 'Replace' : 'Upload'}
                          </Button>
                          {slotData?.has_image && (
                            <Button
                              size="sm"
                              variant="outline"
                              icon="bi-trash"
                              disabled={busy}
                              onClick={() => setConfirmDeleteSlot(cfg.slot)}
                            >
                              {isDeleting ? 'Deleting...' : 'Delete'}
                            </Button>
                          )}
                        </div>
                        {slotData?.updated_at && (
                          <div className="text-muted mt-2" style={{ fontSize: '0.75rem' }}>
                            Updated {new Date(slotData.updated_at).toLocaleDateString()}
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>

            <form
              onSubmit={async (e) => {
                e.preventDefault();
                await metadataSave.save();
              }}
              className="border-top pt-3"
            >
              <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
                <div>
                  <h6 className="fw-bold mb-0">Displayed Signatory Names &amp; Titles</h6>
                  <p className="text-muted small mb-0">
                    Optional text shown beneath the signature lines on printed and downloaded report cards.
                  </p>
                </div>
                <SaveStateIndicator
                  status={metadataSave.status}
                  lastSavedAt={metadataSave.lastSavedAt}
                  error={metadataSave.error}
                />
              </div>

              <div className="row g-3">
                <div className="col-12 col-md-6">
                  <FormField label="Headteacher / Principal Name">
                    <input
                      type="text"
                      className="edu-input"
                      maxLength={120}
                      placeholder="e.g. Dr. M. Banda"
                      value={metadataSave.draft.headteacher_name}
                      onChange={(e) => metadataSave.updateField('headteacher_name', e.target.value)}
                    />
                  </FormField>
                </div>
                <div className="col-12 col-md-6">
                  <FormField label="Headteacher / Principal Title">
                    <input
                      type="text"
                      className="edu-input"
                      maxLength={120}
                      placeholder="e.g. Headteacher"
                      value={metadataSave.draft.headteacher_title}
                      onChange={(e) => metadataSave.updateField('headteacher_title', e.target.value)}
                    />
                  </FormField>
                </div>
                <div className="col-12 col-md-6">
                  <FormField label="Default Class-Teacher Name (Optional)">
                    <input
                      type="text"
                      className="edu-input"
                      maxLength={120}
                      placeholder="Optional school-level default name"
                      value={metadataSave.draft.class_teacher_name}
                      onChange={(e) =>
                        metadataSave.updateField('class_teacher_name', e.target.value)
                      }
                    />
                  </FormField>
                </div>
                <div className="col-12 col-md-6">
                  <FormField label="Default Class-Teacher Title (Optional)">
                    <input
                      type="text"
                      className="edu-input"
                      maxLength={120}
                      placeholder="e.g. Class Teacher"
                      value={metadataSave.draft.class_teacher_title}
                      onChange={(e) =>
                        metadataSave.updateField('class_teacher_title', e.target.value)
                      }
                    />
                  </FormField>
                </div>
              </div>

              <div className="d-flex flex-wrap gap-2 mt-3">
                <Button
                  type="submit"
                  variant="primary"
                  icon="bi-check-lg"
                  disabled={!metadataSave.isDirty || metadataSave.isSaving}
                >
                  {metadataSave.isSaving ? 'Saving...' : 'Save Signatory Details'}
                </Button>
                {metadataSave.isDirty && (
                  <Button
                    type="button"
                    variant="outline"
                    disabled={metadataSave.isSaving}
                    onClick={() => metadataSave.resetToSaved()}
                  >
                    Discard Changes
                  </Button>
                )}
              </div>
            </form>
          </>
        )}
      </Card>

      <ConfirmDialog
        open={Boolean(confirmDeleteSlot)}
        title="Delete Report-Card Asset?"
        message={`Are you sure you want to remove ${confirmSlotTitle}? Future report cards will display a blank line until a new image is uploaded.`}
        confirmLabel="Delete Asset"
        confirmVariant="danger"
        onConfirm={handleConfirmDelete}
        onClose={() => setConfirmDeleteSlot(null)}
      />
    </div>
  );
};
