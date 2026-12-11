import React, { useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch } from '../services/api';
import { Button, Modal } from './ui';

export function getInitials(name?: string | null): string {
  const clean = (name || 'User').trim();
  if (!clean) return 'U';
  const parts = clean.split(/\s+/).filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
  }
  return clean.slice(0, 2).toUpperCase();
}

export const UserAvatar: React.FC<{
  src?: string | null;
  name?: string | null;
  size?: number;
  variant?: 'navy' | 'light' | 'ring';
  className?: string;
}> = ({ src, name, size = 36, variant = 'navy', className = '' }) => {
  const [imgError, setImgError] = useState(false);

  useEffect(() => {
    setImgError(false);
  }, [src]);

  const initials = useMemo(() => getInitials(name), [name]);

  const styleByVariant: React.CSSProperties =
    variant === 'light'
      ? {
          background: 'rgba(255, 184, 0, 0.2)',
          color: '#FFB800',
          border: '1.5px solid #FFB800',
        }
      : variant === 'ring'
      ? {
          background: 'var(--color-strong-blue)',
          color: 'var(--color-mustard)',
          border: '2.5px solid var(--color-mustard)',
        }
      : {
          background: 'var(--color-strong-blue)',
          color: 'var(--color-mustard)',
          border: '2px solid rgba(255, 184, 0, 0.55)',
        };

  return (
    <span
      className={`rounded-circle d-inline-flex align-items-center justify-content-center fw-bold flex-shrink-0 overflow-hidden ${className}`}
      style={{
        width: size,
        height: size,
        fontSize: Math.max(11, Math.round(size * 0.36)),
        lineHeight: 1,
        userSelect: 'none',
        ...styleByVariant,
      }}
      title={name || 'Profile'}
    >
      {src && !imgError ? (
        <img
          src={src}
          alt={name ? `${name} profile picture` : 'Profile picture'}
          onError={() => setImgError(true)}
          style={{
            width: '100%',
            height: '100%',
            objectFit: 'cover',
            display: 'block',
          }}
        />
      ) : (
        initials
      )}
    </span>
  );
};

const MAX_AVATAR_BYTES = 2 * 1024 * 1024;
const ALLOWED_MIME_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp']);
const CROP_VIEWPORT_SIZE = 240;
const EXPORT_SIZE = 400;

export const ProfilePictureUploader: React.FC<{
  avatarUrl?: string | null;
  name?: string | null;
  uploadEndpoint: string;
  deleteEndpoint?: string;
  onUpdated?: (newAvatarUrl: string | null) => void;
  compact?: boolean;
  disabled?: boolean;
}> = ({
  avatarUrl,
  name,
  uploadEndpoint,
  deleteEndpoint,
  onUpdated,
  compact = false,
  disabled = false,
}) => {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [localUrl, setLocalUrl] = useState<string | null>(avatarUrl || null);
  const [error, setError] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Cropper modal state
  const [cropOpen, setCropOpen] = useState(false);
  const [rawObjectUrl, setRawObjectUrl] = useState<string | null>(null);
  const [imgDims, setImgDims] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [zoom, setZoom] = useState<number>(1);
  const [offset, setOffset] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const dragRef = useRef<{ active: boolean; startX: number; startY: number; origX: number; origY: number }>({
    active: false,
    startX: 0,
    startY: 0,
    origX: 0,
    origY: 0,
  });
  const loadedImgRef = useRef<HTMLImageElement | null>(null);

  useEffect(() => {
    setLocalUrl(avatarUrl || null);
  }, [avatarUrl]);

  useEffect(() => {
    return () => {
      if (rawObjectUrl) URL.revokeObjectURL(rawObjectUrl);
    };
  }, [rawObjectUrl]);

  const baseScale = useMemo(() => {
    if (!imgDims.w || !imgDims.h) return 1;
    // Scale so the shortest side fills the square crop viewport
    return Math.max(CROP_VIEWPORT_SIZE / imgDims.w, CROP_VIEWPORT_SIZE / imgDims.h);
  }, [imgDims]);

  const clampOffset = (nx: number, ny: number, z: number) => {
    if (!imgDims.w || !imgDims.h) return { x: 0, y: 0 };
    const dispW = imgDims.w * baseScale * z;
    const dispH = imgDims.h * baseScale * z;
    const maxX = Math.max(0, (dispW - CROP_VIEWPORT_SIZE) / 2);
    const maxY = Math.max(0, (dispH - CROP_VIEWPORT_SIZE) / 2);
    return {
      x: Math.min(maxX, Math.max(-maxX, nx)),
      y: Math.min(maxY, Math.max(-maxY, ny)),
    };
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setError(null);
    setStatusMsg(null);
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    if (!ALLOWED_MIME_TYPES.has(file.type)) {
      setError('Unsupported image format. Please choose a PNG, JPG, or WEBP image.');
      return;
    }
    if (file.size > MAX_AVATAR_BYTES) {
      setError('Image is larger than 2 MB. Please choose a smaller photo.');
      return;
    }

    if (rawObjectUrl) URL.revokeObjectURL(rawObjectUrl);
    const objUrl = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      loadedImgRef.current = img;
      setImgDims({ w: img.naturalWidth, h: img.naturalHeight });
      setZoom(1);
      setOffset({ x: 0, y: 0 });
      setRawObjectUrl(objUrl);
      setCropOpen(true);
    };
    img.onerror = () => {
      URL.revokeObjectURL(objUrl);
      setError('Could not read the selected image file.');
    };
    img.src = objUrl;
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = {
      active: true,
      startX: e.clientX,
      startY: e.clientY,
      origX: offset.x,
      origY: offset.y,
    };
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragRef.current.active) return;
    const dx = e.clientX - dragRef.current.startX;
    const dy = e.clientY - dragRef.current.startY;
    setOffset(clampOffset(dragRef.current.origX + dx, dragRef.current.origY + dy, zoom));
  };

  const handlePointerUp = () => {
    dragRef.current.active = false;
  };

  const handleZoomChange = (nextZoom: number) => {
    setZoom(nextZoom);
    setOffset((prev) => clampOffset(prev.x, prev.y, nextZoom));
  };

  const closeCropper = () => {
    setCropOpen(false);
    if (rawObjectUrl) {
      URL.revokeObjectURL(rawObjectUrl);
      setRawObjectUrl(null);
    }
  };

  const handleSaveCropped = async () => {
    const img = loadedImgRef.current;
    if (!img || !imgDims.w || !imgDims.h) return;

    setBusy(true);
    setError(null);
    try {
      const canvas = document.createElement('canvas');
      canvas.width = EXPORT_SIZE;
      canvas.height = EXPORT_SIZE;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('Image cropping is not supported in this browser.');

      const scaleFactor = EXPORT_SIZE / CROP_VIEWPORT_SIZE;
      const dispW = imgDims.w * baseScale * zoom;
      const dispH = imgDims.h * baseScale * zoom;
      const drawW = dispW * scaleFactor;
      const drawH = dispH * scaleFactor;
      const drawX = (EXPORT_SIZE - drawW) / 2 + offset.x * scaleFactor;
      const drawY = (EXPORT_SIZE - drawH) / 2 + offset.y * scaleFactor;

      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(0, 0, EXPORT_SIZE, EXPORT_SIZE);
      ctx.drawImage(img, drawX, drawY, drawW, drawH);

      const blob: Blob = await new Promise((resolve, reject) => {
        canvas.toBlob(
          (b) => (b ? resolve(b) : reject(new Error('Failed to encode cropped profile image.'))),
          'image/png',
          0.92
        );
      });

      const fd = new FormData();
      fd.append('file', blob, 'profile-avatar.png');

      const res = await apiFetch<{ avatar_url: string | null; message?: string }>(uploadEndpoint, {
        method: 'POST',
        body: fd,
      });

      setLocalUrl(res.avatar_url || null);
      setStatusMsg(res.message || 'Profile picture updated.');
      closeCropper();
      onUpdated?.(res.avatar_url || null);
    } catch (err: any) {
      setError(err?.message || 'Failed to upload profile picture.');
    } finally {
      setBusy(false);
    }
  };

  const handleRemove = async () => {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      await apiFetch(deleteEndpoint || uploadEndpoint, { method: 'DELETE' });
      setLocalUrl(null);
      setStatusMsg('Profile picture removed.');
      onUpdated?.(null);
    } catch (err: any) {
      setError(err?.message || 'Failed to remove profile picture.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <div className="d-flex align-items-center gap-3 flex-wrap">
        <UserAvatar src={localUrl} name={name} size={compact ? 60 : 80} variant="ring" />
        <div className="d-flex flex-column gap-1">
          <div className="d-flex align-items-center gap-2 flex-wrap">
            <input
              ref={fileInputRef}
              type="file"
              accept="image/png,image/jpeg,image/webp"
              className="d-none"
              onChange={handleFileChange}
              disabled={disabled || busy}
            />
            <Button
              type="button"
              size="sm"
              variant="primary"
              icon={localUrl ? 'bi-arrow-repeat' : 'bi-camera-fill'}
              disabled={disabled || busy}
              onClick={() => fileInputRef.current?.click()}
            >
              {localUrl ? 'Replace Photo' : 'Upload Photo'}
            </Button>
            {localUrl && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                icon="bi-trash"
                disabled={disabled || busy}
                onClick={handleRemove}
              >
                Remove
              </Button>
            )}
          </div>
          <div className="text-muted" style={{ fontSize: '0.76rem' }}>
            PNG, JPG, or WEBP up to 2 MB. Crop &amp; reposition before saving.
          </div>
        </div>
      </div>

      {error && (
        <div className="alert alert-danger py-2 px-3 small mt-2 mb-0" role="alert">
          <i className="bi bi-exclamation-triangle-fill me-1" />
          {error}
        </div>
      )}
      {statusMsg && !error && (
        <div className="text-success small mt-2">
          <i className="bi bi-check-circle-fill me-1" />
          {statusMsg}
        </div>
      )}

      <Modal
        open={cropOpen}
        title="Crop & Reposition Profile Picture"
        onClose={() => !busy && closeCropper()}
      >
        <div className="d-flex flex-column align-items-center gap-3">
          <div
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerUp}
            style={{
              width: CROP_VIEWPORT_SIZE,
              height: CROP_VIEWPORT_SIZE,
              position: 'relative',
              overflow: 'hidden',
              borderRadius: '50%',
              border: '3px solid var(--color-strong-blue)',
              boxShadow: '0 8px 24px rgba(0, 37, 131, 0.18)',
              background: '#0F172A',
              cursor: 'grab',
              touchAction: 'none',
              userSelect: 'none',
            }}
          >
            {rawObjectUrl && imgDims.w > 0 && (
              <img
                src={rawObjectUrl}
                alt="Crop preview"
                draggable={false}
                style={{
                  position: 'absolute',
                  left: '50%',
                  top: '50%',
                  width: imgDims.w * baseScale * zoom,
                  height: imgDims.h * baseScale * zoom,
                  transform: `translate(calc(-50% + ${offset.x}px), calc(-50% + ${offset.y}px))`,
                  pointerEvents: 'none',
                  maxWidth: 'none',
                }}
              />
            )}
          </div>

          <div className="w-100 px-2" style={{ maxWidth: 320 }}>
            <div className="d-flex justify-content-between align-items-center small text-muted mb-1">
              <span>
                <i className="bi bi-zoom-in me-1" />
                Zoom
              </span>
              <span className="fw-semibold">{zoom.toFixed(2)}x</span>
            </div>
            <input
              type="range"
              className="form-range"
              min={1}
              max={3}
              step={0.05}
              value={zoom}
              onChange={(e) => handleZoomChange(parseFloat(e.target.value))}
            />
            <div className="d-flex justify-content-between align-items-center mt-1">
              <span className="text-muted" style={{ fontSize: '0.76rem' }}>
                Drag photo to reposition
              </span>
              <button
                type="button"
                className="btn btn-link btn-sm p-0 text-decoration-none"
                onClick={() => {
                  setZoom(1);
                  setOffset({ x: 0, y: 0 });
                }}
              >
                Reset
              </button>
            </div>
          </div>

          <div className="d-flex justify-content-end gap-2 w-100 pt-2 border-top">
            <Button type="button" variant="outline" disabled={busy} onClick={closeCropper}>
              Cancel
            </Button>
            <Button type="button" variant="primary" icon="bi-check-lg" disabled={busy} onClick={handleSaveCropped}>
              {busy ? 'Uploading...' : 'Save Profile Picture'}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
};
