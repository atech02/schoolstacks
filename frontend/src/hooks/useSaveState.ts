import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError } from '../services/api';

export type SaveStatus = 'saved' | 'unsaved' | 'saving' | 'error';

export interface SaveErrorInfo {
  message: string;
  status?: number;
  code?: string;
  isNetworkError?: boolean;
}

export interface SyncFromServerOptions {
  /** Force overwriting even if the user has an unsaved draft or active save. */
  force?: boolean;
}

export interface SaveOptions {
  /** Allow invoking onSave even when the draft has no unsaved edits (e.g. promoting a saved draft). */
  allowClean?: boolean;
}

export interface UseSaveStateOptions<T> {
  initialValue: T;
  onSave: (value: T) => Promise<T | void>;
  enabled?: boolean;
  warnOnUnload?: boolean;
  initialEditing?: boolean;
  /** Automatically exit edit mode when a save succeeds and no newer edits occurred in flight. */
  exitEditOnCleanSave?: boolean;
}

export interface UseSaveStateResult<T> {
  draft: T;
  snapshot: T;
  status: SaveStatus;
  isDirty: boolean;
  isSaving: boolean;
  isEditing: boolean;
  error: string | null;
  errorInfo: SaveErrorInfo | null;
  lastSavedAt: Date | null;
  setDraft: (next: T | ((prev: T) => T)) => void;
  updateField: <K extends keyof T>(key: K, value: T[K]) => void;
  resetToSaved: () => void;
  syncFromServer: (value: T, options?: SyncFromServerOptions) => boolean;
  save: (options?: SaveOptions) => Promise<boolean>;
  enterEditMode: () => void;
  exitEditMode: () => void;
  cancelEdit: () => void;
}

export function stableSerialize(value: unknown, ancestors: Set<object> = new Set()): string {
  if (value === null) return 'null';
  if (value === undefined) return 'undefined';
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? 'Date(Invalid)' : `Date(${value.toISOString()})`;
  }
  if (typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (ancestors.has(value)) {
    throw new TypeError('Circular reference detected while serializing form state.');
  }
  ancestors.add(value);
  try {
    if (Array.isArray(value)) {
      return `[${value.map((item) => stableSerialize(item, ancestors)).join(',')}]`;
    }
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj).sort();
    return `{${keys
      .map((k) => `${JSON.stringify(k)}:${stableSerialize(obj[k], ancestors)}`)
      .join(',')}}`;
  } finally {
    ancestors.delete(value);
  }
}

function cloneValue<T>(value: T, ancestors: Set<object> = new Set()): T {
  if (value === null || value === undefined || typeof value !== 'object') {
    return value;
  }
  if (value instanceof Date) {
    return new Date(value.getTime()) as unknown as T;
  }
  if (ancestors.has(value as object)) {
    throw new TypeError('Circular reference detected while cloning form state.');
  }
  ancestors.add(value as object);
  try {
    if (Array.isArray(value)) {
      return value.map((item) => cloneValue(item, ancestors)) as unknown as T;
    }
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>)) {
      out[key] = cloneValue((value as Record<string, unknown>)[key], ancestors);
    }
    return out as T;
  } finally {
    ancestors.delete(value as object);
  }
}

export function normalizeSaveError(err: unknown): SaveErrorInfo {
  if (err instanceof ApiError) {
    return {
      message: err.message || `Request failed (HTTP ${err.status}). Please try again.`,
      status: err.status,
      code: err.code,
      isNetworkError: false,
    };
  }
  if (err && typeof err === 'object') {
    const maybeErr = err as { name?: string; message?: string; status?: number; code?: string };
    const rawMsg = typeof maybeErr.message === 'string' ? maybeErr.message : '';
    const isNetwork =
      maybeErr.name === 'TypeError' ||
      /failed to fetch|networkerror|network request failed|load failed|err_network/i.test(rawMsg);
    if (isNetwork) {
      return {
        message: 'Unable to reach the server. Please check your internet connection and try again.',
        isNetworkError: true,
      };
    }
    if (rawMsg && !rawMsg.includes('\n    at ')) {
      return {
        message: rawMsg,
        status: maybeErr.status,
        code: maybeErr.code,
        isNetworkError: false,
      };
    }
  }
  return {
    message: 'Unable to save changes right now. Please try again.',
    isNetworkError: false,
  };
}

export function useSaveState<T>({
  initialValue,
  onSave,
  enabled = true,
  warnOnUnload = true,
  initialEditing = true,
  exitEditOnCleanSave = false,
}: UseSaveStateOptions<T>): UseSaveStateResult<T> {
  const [snapshot, setSnapshot] = useState<T>(() => cloneValue(initialValue));
  const [draft, setDraftState] = useState<T>(() => cloneValue(initialValue));
  const [isSaving, setIsSaving] = useState(false);
  const [isEditing, setIsEditing] = useState(initialEditing);
  const [errorInfo, setErrorInfo] = useState<SaveErrorInfo | null>(null);
  const [lastSavedAt, setLastSavedAt] = useState<Date | null>(null);

  const isMountedRef = useRef(true);
  const draftRef = useRef<T>(draft);
  draftRef.current = draft;

  const snapshotRef = useRef<T>(snapshot);
  snapshotRef.current = snapshot;

  const errorInfoRef = useRef<SaveErrorInfo | null>(errorInfo);
  errorInfoRef.current = errorInfo;

  const onSaveRef = useRef(onSave);
  onSaveRef.current = onSave;

  const exitEditOnCleanSaveRef = useRef(exitEditOnCleanSave);
  exitEditOnCleanSaveRef.current = exitEditOnCleanSave;

  const inFlightRef = useRef(false);
  const requestSeqRef = useRef(0);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      requestSeqRef.current += 1;
      inFlightRef.current = false;
    };
  }, []);

  const isDirty = useMemo(
    () => stableSerialize(draft) !== stableSerialize(snapshot),
    [draft, snapshot]
  );

  const isDirtyRef = useRef(isDirty);
  isDirtyRef.current = isDirty;

  const status: SaveStatus = useMemo(() => {
    if (isSaving) return 'saving';
    if (errorInfo) return 'error';
    if (isDirty) return 'unsaved';
    return 'saved';
  }, [isSaving, errorInfo, isDirty]);

  const setDraft = useCallback((next: T | ((prev: T) => T)) => {
    errorInfoRef.current = null;
    setErrorInfo(null);
    setDraftState((prev) => {
      const resolved = typeof next === 'function' ? (next as (p: T) => T)(prev) : next;
      draftRef.current = resolved;
      return resolved;
    });
  }, []);

  const updateField = useCallback(
    <K extends keyof T>(key: K, value: T[K]) => {
      setDraft((prev) => ({
        ...(prev as Record<string, any>),
        [key]: value,
      }) as T);
    },
    [setDraft]
  );

  const resetToSaved = useCallback(() => {
    requestSeqRef.current += 1;
    inFlightRef.current = false;
    const restored = cloneValue(snapshotRef.current);
    draftRef.current = restored;
    errorInfoRef.current = null;
    setIsSaving(false);
    setDraftState(restored);
    setErrorInfo(null);
  }, []);

  const syncFromServer = useCallback((value: T, options?: SyncFromServerOptions): boolean => {
    const force = Boolean(options?.force);
    // Never silently clobber an in-flight save or active unsaved draft unless explicitly forced.
    if (!force && (inFlightRef.current || isDirtyRef.current)) {
      return false;
    }
    requestSeqRef.current += 1;
    inFlightRef.current = false;
    const cloned = cloneValue(value);
    snapshotRef.current = cloned;
    draftRef.current = cloneValue(cloned);
    errorInfoRef.current = null;
    setIsSaving(false);
    setSnapshot(cloned);
    setDraftState(cloneValue(cloned));
    setErrorInfo(null);
    return true;
  }, []);

  const enterEditMode = useCallback(() => {
    if (!enabled) return;
    errorInfoRef.current = null;
    setErrorInfo(null);
    setIsEditing(true);
  }, [enabled]);

  const exitEditMode = useCallback(() => {
    setIsEditing(false);
  }, []);

  const cancelEdit = useCallback(() => {
    resetToSaved();
    setIsEditing(false);
  }, [resetToSaved]);

  const save = useCallback(async (options?: SaveOptions): Promise<boolean> => {
    if (!enabled || inFlightRef.current) {
      return false;
    }
    const allowClean = Boolean(options?.allowClean);
    // Guard against unnecessary clean saves while still allowing retries after an error or explicit clean actions.
    if (!allowClean && !isDirtyRef.current && !errorInfoRef.current) {
      return false;
    }

    const submitted = cloneValue(draftRef.current);
    const submittedSerialized = stableSerialize(submitted);
    const seq = ++requestSeqRef.current;

    inFlightRef.current = true;
    errorInfoRef.current = null;
    setIsSaving(true);
    setErrorInfo(null);

    try {
      const serverResult = await onSaveRef.current(submitted);
      // Ignore stale or post-unmount response.
      if (!isMountedRef.current || seq !== requestSeqRef.current) {
        return false;
      }

      const confirmed: T =
        serverResult !== undefined ? cloneValue(serverResult as T) : cloneValue(submitted);
      snapshotRef.current = confirmed;
      setSnapshot(confirmed);
      setLastSavedAt(new Date());

      // Preserve newer edits made by the user while this request was in flight.
      const currentSerialized = stableSerialize(draftRef.current);
      if (currentSerialized === submittedSerialized) {
        const syncedDraft = cloneValue(confirmed);
        draftRef.current = syncedDraft;
        setDraftState(syncedDraft);
        if (exitEditOnCleanSaveRef.current) {
          setIsEditing(false);
        }
      }

      return true;
    } catch (err: unknown) {
      if (!isMountedRef.current || seq !== requestSeqRef.current) {
        return false;
      }
      const normalized = normalizeSaveError(err);
      errorInfoRef.current = normalized;
      setErrorInfo(normalized);
      // Draft is intentionally preserved so the user can fix or retry.
      return false;
    } finally {
      if (isMountedRef.current && seq === requestSeqRef.current) {
        inFlightRef.current = false;
        setIsSaving(false);
      }
    }
  }, [enabled]);

  useEffect(() => {
    if (!enabled || !warnOnUnload || (!isDirty && !isSaving)) {
      return;
    }
    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
      return;
    }
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => {
      window.removeEventListener('beforeunload', handleBeforeUnload);
    };
  }, [enabled, warnOnUnload, isDirty, isSaving]);

  return {
    draft,
    snapshot,
    status,
    isDirty,
    isSaving,
    isEditing,
    error: errorInfo?.message ?? null,
    errorInfo,
    lastSavedAt,
    setDraft,
    updateField,
    resetToSaved,
    syncFromServer,
    save,
    enterEditMode,
    exitEditMode,
    cancelEdit,
  };
}
