import React, { useEffect, useRef, useState } from 'react';
import { Button, Modal } from './ui';
import { buildQrSvgString, generateQrMatrix, QR_QUIET_ZONE_MODULES } from './LibraryQrCode';

/**
 * ISO/IEC 15417 Code 128B bar/space width patterns (codes 0..106).
 * Zero external dependencies — renders crisp vector SVG barcodes & decodes locally on Canvas.
 */
export const CODE128_PATTERNS: string[] = [
  '212222','222122','222221','121223','121322','131222','122213','122312','132212','221213',
  '221312','231212','112232','122132','122231','113222','123122','123221','223211','221132',
  '221231','213212','223112','312131','311222','321122','321221','312212','322112','322211',
  '212123','212321','232121','111323','131123','131321','112313','132113','132311','211313',
  '231113','231311','112133','112331','132131','113123','113321','133121','313121','211331',
  '231131','213113','213311','213131','311123','311321','331121','312113','312311','332111',
  '314111','221411','431111','111224','111422','121124','121421','141122','141221','112214',
  '112412','122114','122411','142112','142211','241211','221114','413111','241112','134111',
  '111242','121142','121241','114212','124112','124211','411212','421112','421211','212141',
  '214121','412121','111143','111341','131141','114113','114311','411113','411311','113141',
  '114131','311141','411131','211412','211214','211232','2331112',
];

const PATTERN_TO_CODE = new Map<string, number>();
CODE128_PATTERNS.forEach((pat, idx) => PATTERN_TO_CODE.set(pat, idx));

export function encodeCode128B(text: string): number[] {
  const safe = (text || 'LIB-000001').replace(/[^\x20-\x7E]/g, '');
  const codes: number[] = [104]; // Start Code B
  let checksum = 104;
  for (let i = 0; i < safe.length; i++) {
    const code = safe.charCodeAt(i) - 32;
    codes.push(code);
    checksum += code * (i + 1);
  }
  codes.push(checksum % 103);
  codes.push(106); // Stop
  const widths: number[] = [];
  for (const c of codes) {
    const pat = CODE128_PATTERNS[c] || CODE128_PATTERNS[0];
    for (let j = 0; j < pat.length; j++) {
      widths.push(parseInt(pat[j], 10));
    }
  }
  return widths;
}

/**
 * Local zero-dependency Code 128B decoder operating on 1D grayscale scanlines from Canvas ImageData.
 * Used as the cross-browser fallback for browsers lacking native `window.BarcodeDetector`
 * (e.g., iPhone/iPad Safari and Firefox). Validates exact ISO/IEC 15417 modulo-103 checksum & Stop pattern.
 */
function decodeCode128Runs(runs: number[]): string | null {
  if (runs.length < 25) return null;
  for (let start = 0; start <= runs.length - 19; start += 2) {
    const slice6 = runs.slice(start, start + 6);
    const sum6 = slice6.reduce((a, b) => a + b, 0);
    if (sum6 <= 0) continue;
    const unit = sum6 / 11;
    if (unit < 0.8) continue;
    const normStart = slice6.map((r) => Math.max(1, Math.min(4, Math.round(r / unit)))).join('');
    if (normStart !== '211214') continue;

    const codes: number[] = [104];
    let pos = start + 6;
    let validStop = false;

    while (pos + 6 <= runs.length) {
      if (pos + 7 <= runs.length) {
        const stopSlice = runs.slice(pos, pos + 7);
        const stopSum = stopSlice.reduce((a, b) => a + b, 0);
        const stopUnit = stopSum / 13;
        const normStop = stopSlice.map((r) => Math.max(1, Math.min(4, Math.round(r / stopUnit)))).join('');
        if (normStop === '2331112') {
          validStop = true;
          break;
        }
      }
      const symSlice = runs.slice(pos, pos + 6);
      const symSum = symSlice.reduce((a, b) => a + b, 0);
      if (symSum <= 0) break;
      const symUnit = symSum / 11;
      const pat = symSlice.map((r) => Math.max(1, Math.min(4, Math.round(r / symUnit)))).join('');
      const code = PATTERN_TO_CODE.get(pat);
      if (code === undefined || code >= 103) break;
      codes.push(code);
      pos += 6;
      if (codes.length > 64) break;
    }

    if (!validStop || codes.length < 3) continue;
    const checkCode = codes[codes.length - 1];
    const dataCodes = codes.slice(1, -1);
    let checksum = 104;
    for (let i = 0; i < dataCodes.length; i++) {
      checksum += dataCodes[i] * (i + 1);
    }
    if (checksum % 103 !== checkCode) continue;
    const decoded = dataCodes.map((c) => String.fromCharCode(c + 32)).join('').trim();
    if (decoded.length >= 3) return decoded;
  }
  return null;
}

export function decodeCode128FromImageData(imageData: ImageData): string | null {
  const { data, width, height } = imageData;
  const sampleRows = [0.5, 0.42, 0.58, 0.34, 0.66, 0.25, 0.75];

  for (const frac of sampleRows) {
    const y = Math.floor(height * frac);
    if (y < 0 || y >= height) continue;
    const rowLum = new Uint8Array(width);
    let minL = 255;
    let maxL = 0;
    const rowOff = y * width * 4;
    for (let x = 0; x < width; x++) {
      const idx = rowOff + x * 4;
      const lum = (data[idx] * 77 + data[idx + 1] * 150 + data[idx + 2] * 29) >> 8;
      rowLum[x] = lum;
      if (lum < minL) minL = lum;
      if (lum > maxL) maxL = lum;
    }
    if (maxL - minL < 35) continue;
    const thresh = (minL + maxL) >> 1;

    const runs: number[] = [];
    let x = 0;
    while (x < width && rowLum[x] >= thresh) x++;
    let inDark = true;
    let curLen = 0;
    for (; x < width; x++) {
      const isDark = rowLum[x] < thresh;
      if (isDark === inDark) {
        curLen++;
      } else {
        runs.push(curLen);
        inDark = isDark;
        curLen = 1;
      }
    }
    if (curLen > 0) runs.push(curLen);

    const forward = decodeCode128Runs(runs);
    if (forward) return forward;
    const revRuns = [...runs].reverse();
    if (revRuns.length % 2 === 0) revRuns.shift();
    const backward = decodeCode128Runs(revRuns);
    if (backward) return backward;
  }
  return null;
}

export const Code128BarcodeSvg: React.FC<{
  value: string;
  height?: number;
  barWidth?: number;
}> = ({ value, height = 46, barWidth = 1.6 }) => {
  const widths = encodeCode128B(value);
  const quiet = 10;
  let x = quiet;
  const rects: React.ReactElement[] = [];
  widths.forEach((w, idx) => {
    const px = w * barWidth;
    if (idx % 2 === 0) {
      rects.push(<rect key={idx} x={x} y={0} width={px} height={height} fill="#000000" />);
    }
    x += px;
  });
  const totalWidth = x + quiet;

  return (
    <svg
      role="img"
      aria-label={`Code 128B Barcode ${value}`}
      viewBox={`0 0 ${totalWidth} ${height + 16}`}
      style={{ width: '100%', maxWidth: '240px', height: 'auto', display: 'block', margin: '0 auto' }}
    >
      <rect x={0} y={0} width={totalWidth} height={height + 16} fill="#ffffff" />
      {rects}
      <text
        x={totalWidth / 2}
        y={height + 13}
        textAnchor="middle"
        fontSize="11"
        fontFamily="monospace"
        fontWeight="700"
        fill="#000000"
      >
        {value}
      </text>
    </svg>
  );
};

export const QrCodeSvg: React.FC<{
  value: string;
  size?: number;
}> = ({ value, size = 104 }) => {
  let matrix: boolean[][];
  try {
    matrix = generateQrMatrix(value);
  } catch (err: any) {
    return (
      <div className="small text-danger border rounded p-2" style={{ width: size, fontSize: '10px' }}>
        {err?.message || 'Unsupported QR payload'}
      </div>
    );
  }
  const n = matrix.length;
  const quiet = QR_QUIET_ZONE_MODULES;
  const total = n + quiet * 2;
  const cells: React.ReactElement[] = [];
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (matrix[r][c]) {
        cells.push(<rect key={`${r}-${c}`} x={c + quiet} y={r + quiet} width={1} height={1} fill="#000000" />);
      }
    }
  }
  return (
    <svg
      role="img"
      aria-label={`QR Code ${value}`}
      viewBox={`0 0 ${total} ${total}`}
      width={size}
      height={size}
      shapeRendering="crispEdges"
      style={{ display: 'block', margin: '0 auto' }}
    >
      <rect width={total} height={total} fill="#ffffff" />
      {cells}
    </svg>
  );
};

export interface PrintableCopyLabel {
  id: number;
  accession_number: string;
  barcode: string;
  qr_code_id?: string;
  title: string;
  shelf_label?: string;
}

export const BarcodeLabelPrintModal: React.FC<{
  open: boolean;
  onClose: () => void;
  schoolName: string;
  labels: PrintableCopyLabel[];
}> = ({ open, onClose, schoolName, labels }) => {
  const [labelMode, setLabelMode] = useState<'combined' | 'barcode' | 'qr'>('combined');

  const handlePrint = () => {
    const win = window.open('', '_blank', 'width=920,height=740');
    if (!win) {
      window.print();
      return;
    }
    const esc = (s: string) =>
      (s || '').replace(/[<>&"]/g, (ch) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[ch] || ch));

    const cardsHtml = labels
      .map((lbl) => {
        const bcVal = lbl.barcode || lbl.accession_number;
        const qrVal = lbl.qr_code_id || bcVal;
        const widths = encodeCode128B(bcVal);
        const bw = 1.45;
        let x = 8;
        let rects = '';
        widths.forEach((w, idx) => {
          const px = w * bw;
          if (idx % 2 === 0) {
            rects += `<rect x="${x.toFixed(1)}" y="0" width="${px.toFixed(1)}" height="38" fill="#000"/>`;
          }
          x += px;
        });
        const tw = (x + 8).toFixed(1);
        const barcodeSvg = `<svg viewBox="0 0 ${tw} 52" width="100%" height="48" xmlns="http://www.w3.org/2000/svg"><rect x="0" y="0" width="${tw}" height="52" fill="#fff"/>${rects}<text x="${(Number(tw) / 2).toFixed(1)}" y="49" text-anchor="middle" font-size="9.5" font-family="monospace" font-weight="700" fill="#000">${esc(bcVal)}</text></svg>`;
        const qrSvg = buildQrSvgString(qrVal, labelMode === 'qr' ? 96 : 64);

        const bodyHtml =
          labelMode === 'barcode'
            ? barcodeSvg
            : labelMode === 'qr'
            ? `<div style="margin:4px 0;">${qrSvg}</div><div style="font-family:monospace;font-size:9.5px;font-weight:700;">${esc(qrVal)}</div>`
            : `<div style="display:flex;align-items:center;gap:6px;justify-content:center;"><div>${qrSvg}</div><div style="flex:1;min-width:0;">${barcodeSvg}</div></div>`;

        return `
          <div class="lbl-card">
            <div class="lbl-school">${esc(schoolName || 'SchoolStacks Library')}</div>
            <div class="lbl-title">${esc(lbl.title).slice(0, 48)}</div>
            ${bodyHtml}
            <div class="lbl-meta">Acc: ${esc(lbl.accession_number)}${lbl.shelf_label ? ' &bull; ' + esc(lbl.shelf_label).slice(0, 30) : ''}</div>
          </div>`;
      })
      .join('');

    win.document.write(`<!doctype html><html><head><title>Library Barcode &amp; QR Labels</title><style>
      @page { size: A4; margin: 10mm; }
      body { font-family: Inter, -apple-system, sans-serif; margin: 0; padding: 12px; background: #fff; color: #000; }
      .grid { display: grid; grid-template-columns: repeat(${labelMode === 'combined' ? 2 : 3}, 1fr); gap: 8px; }
      .lbl-card { border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px; text-align: center; page-break-inside: avoid; }
      .lbl-school { font-size: 8.5px; font-weight: 700; color: #002583; text-transform: uppercase; letter-spacing: 0.4px; }
      .lbl-title { font-size: 10px; font-weight: 700; margin: 3px 0 5px 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .lbl-meta { font-size: 8.5px; color: #334155; margin-top: 3px; }
      @media print { .no-print { display: none; } body { padding: 0; } }
    </style></head><body>
      <div class="no-print" style="margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;">
        <strong>${labels.length} Printable Library Label(s) (${labelMode.toUpperCase()})</strong>
        <button onclick="window.print()" style="background:#002583;color:#fff;border:none;border-radius:6px;padding:8px 16px;font-weight:700;cursor:pointer;">Print A4 Sheet</button>
      </div>
      <div class="grid">${cardsHtml}</div>
    </body></html>`);
    win.document.close();
  };

  return (
    <Modal open={open} title={`Printable Barcode & QR Labels (${labels.length})`} onClose={onClose} size="lg">
      <div className="d-flex justify-content-between align-items-center mb-3 flex-wrap gap-2">
        <div className="btn-group btn-group-sm" role="group" aria-label="Label format">
          <button type="button" className={`btn ${labelMode === 'combined' ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setLabelMode('combined')}>
            Barcode + QR
          </button>
          <button type="button" className={`btn ${labelMode === 'barcode' ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setLabelMode('barcode')}>
            Code 128B Only
          </button>
          <button type="button" className={`btn ${labelMode === 'qr' ? 'btn-primary' : 'btn-outline-secondary'}`} onClick={() => setLabelMode('qr')}>
            QR Code Only
          </button>
        </div>
        <Button variant="primary" icon="bi-printer" onClick={handlePrint}>
          Print {labels.length} Label{labels.length === 1 ? '' : 's'}
        </Button>
      </div>
      <div className="row g-2" style={{ maxHeight: '60vh', overflowY: 'auto' }}>
        {labels.map((lbl) => {
          const qrVal = lbl.qr_code_id || lbl.barcode || lbl.accession_number;
          return (
            <div key={lbl.id} className={labelMode === 'combined' ? 'col-12 col-md-6' : 'col-12 col-sm-6 col-md-4'}>
              <div className="border rounded-3 p-2 text-center bg-white h-100">
                <div className="small fw-bold text-uppercase" style={{ color: '#002583', fontSize: '10px' }}>
                  {schoolName}
                </div>
                <div className="fw-semibold text-truncate mb-1" style={{ fontSize: '12px' }} title={lbl.title}>
                  {lbl.title}
                </div>
                {labelMode === 'combined' && (
                  <div className="d-flex align-items-center justify-content-center gap-2">
                    <QrCodeSvg value={qrVal} size={68} />
                    <div className="flex-grow-1" style={{ minWidth: 0 }}>
                      <Code128BarcodeSvg value={lbl.barcode || lbl.accession_number} height={40} barWidth={1.35} />
                    </div>
                  </div>
                )}
                {labelMode === 'barcode' && (
                  <Code128BarcodeSvg value={lbl.barcode || lbl.accession_number} height={44} barWidth={1.5} />
                )}
                {labelMode === 'qr' && (
                  <div>
                    <QrCodeSvg value={qrVal} size={96} />
                    <div className="font-monospace fw-bold mt-1" style={{ fontSize: '10px' }}>{qrVal}</div>
                  </div>
                )}
                <div className="text-muted text-truncate mt-1" style={{ fontSize: '10px' }}>
                  {lbl.accession_number} {lbl.shelf_label ? `• ${lbl.shelf_label}` : ''}
                </div>
              </div>
            </div>
          );
        })}
      </div>
    </Modal>
  );
};

export const BarcodeScannerModal: React.FC<{
  open: boolean;
  onClose: () => void;
  onDetected: (code: string) => void;
  title?: string;
}> = ({ open, onClose, onDetected, title = 'Scan Book Barcode / QR / Accession Number' }) => {
  const [manualCode, setManualCode] = useState('');
  const [cameraActive, setCameraActive] = useState(false);
  const [decoderMode, setDecoderMode] = useState<'native' | 'local_canvas' | null>(null);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const rafRef = useRef<number | null>(null);
  const lastDecodeAtRef = useRef<number>(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const stopCamera = () => {
    if (rafRef.current !== null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    setCameraActive(false);
    setDecoderMode(null);
  };

  useEffect(() => {
    if (open) {
      setManualCode('');
      setCameraError(null);
      setTimeout(() => inputRef.current?.focus(), 100);
    } else {
      stopCamera();
    }
    return () => stopCamera();
  }, [open]);

  const startCamera = async () => {
    setCameraError(null);
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setCameraError('Camera access is not available in this browser context. Use a USB/Bluetooth scanner or enter the accession code below.');
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } },
      });
      streamRef.current = stream;
      setCameraActive(true);
      if (videoRef.current) {
        videoRef.current.srcObject = stream;
        await videoRef.current.play();
      }

      const AnyWindow = window as any;
      if (typeof AnyWindow.BarcodeDetector !== 'undefined') {
        setDecoderMode('native');
        const detector = new AnyWindow.BarcodeDetector({
          formats: ['code_128', 'code_39', 'ean_13', 'ean_8', 'qr_code'],
        });
        const tickNative = async () => {
          if (!videoRef.current || !streamRef.current) return;
          try {
            const found = await detector.detect(videoRef.current);
            if (found && found.length > 0 && found[0].rawValue) {
              const val = String(found[0].rawValue).trim();
              stopCamera();
              onDetected(val);
              onClose();
              return;
            }
          } catch {
            // ignore transient frame error
          }
          rafRef.current = requestAnimationFrame(tickNative);
        };
        rafRef.current = requestAnimationFrame(tickNative);
      } else {
        setDecoderMode('local_canvas');
        lastDecodeAtRef.current = 0;
        const DECODE_INTERVAL_MS = 150;
        const tickCanvas = (now: number) => {
          const video = videoRef.current;
          const canvas = canvasRef.current;
          if (!video || !canvas || !streamRef.current) return;
          if (
            now - lastDecodeAtRef.current >= DECODE_INTERVAL_MS &&
            video.readyState >= 2 &&
            video.videoWidth > 0 &&
            video.videoHeight > 0
          ) {
            lastDecodeAtRef.current = now;
            // Process only the central horizontal scan band at a bounded width to reduce CPU/memory overhead
            const cropH = Math.max(80, Math.round(video.videoHeight * 0.4));
            const cropY = Math.round((video.videoHeight - cropH) / 2);
            const targetW = Math.min(640, video.videoWidth);
            const targetH = Math.max(48, Math.round((cropH / video.videoWidth) * targetW));
            if (canvas.width !== targetW || canvas.height !== targetH) {
              canvas.width = targetW;
              canvas.height = targetH;
            }
            const ctx = canvas.getContext('2d', { willReadFrequently: true });
            if (ctx) {
              ctx.drawImage(video, 0, cropY, video.videoWidth, cropH, 0, 0, targetW, targetH);
              const imgData = ctx.getImageData(0, 0, targetW, targetH);
              const decoded = decodeCode128FromImageData(imgData);
              if (decoded) {
                stopCamera();
                onDetected(decoded);
                onClose();
                return;
              }
            }
          }
          rafRef.current = requestAnimationFrame(tickCanvas);
        };
        rafRef.current = requestAnimationFrame(tickCanvas);
      }
    } catch (err: any) {
      setCameraError(
        err?.name === 'NotAllowedError'
          ? 'Camera permission was denied. You can still scan with a USB/Bluetooth keyboard scanner or enter the code manually below.'
          : 'Unable to start camera scanner. Use a USB/Bluetooth scanner or manual entry below.'
      );
      stopCamera();
    }
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = manualCode.trim();
    if (!trimmed) return;
    stopCamera();
    onDetected(trimmed);
    onClose();
  };

  return (
    <Modal open={open} title={title} onClose={onClose}>
      <div className="d-flex flex-column gap-3">
        <form onSubmit={handleSubmit}>
          <label className="form-label fw-semibold small">
            USB / Bluetooth Barcode Scanner or Manual Accession / QR Entry
          </label>
          <div className="d-flex gap-2">
            <input
              ref={inputRef}
              className="edu-input"
              placeholder="Focus here and scan (e.g. LIB-000001)"
              value={manualCode}
              onChange={(e) => setManualCode(e.target.value)}
              style={{ minHeight: '44px' }}
              autoFocus
            />
            <Button type="submit" variant="primary" style={{ minHeight: '44px' }}>
              Lookup
            </Button>
          </div>
          <div className="form-text small text-muted">
            USB and Bluetooth keyboard-wedge scanners automatically press Enter after reading a barcode or QR label.
          </div>
        </form>

        <div className="border-top pt-3">
          <div className="d-flex justify-content-between align-items-center mb-2 flex-wrap gap-2">
            <span className="small fw-semibold">Phone / Tablet Camera Scanner</span>
            {cameraActive ? (
              <Button size="sm" variant="outline" icon="bi-camera-video-off" onClick={stopCamera}>
                Stop Camera
              </Button>
            ) : (
              <Button size="sm" variant="accent" icon="bi-camera-fill" onClick={startCamera}>
                Start Camera Scan
              </Button>
            )}
          </div>
          {decoderMode && (
            <div className="small text-muted mb-2">
              {decoderMode === 'native'
                ? 'Active decoder: Native browser BarcodeDetector (Code 128B & QR).'
                : 'Active decoder: Local on-device Canvas Code 128B scanner (no external API). Hold Code 128B label horizontally in center.'}
            </div>
          )}
          {cameraError && (
            <div className="alert alert-warning py-2 px-3 small mb-2">{cameraError}</div>
          )}
          {cameraActive && (
            <div className="rounded-3 overflow-hidden border bg-dark text-center position-relative">
              <video
                ref={videoRef}
                playsInline
                muted
                style={{ width: '100%', maxHeight: '260px', objectFit: 'cover' }}
              />
              <div
                aria-hidden="true"
                style={{
                  position: 'absolute',
                  left: '10%',
                  right: '10%',
                  top: '50%',
                  height: '2px',
                  background: '#FFB800',
                  boxShadow: '0 0 6px #FFB800',
                }}
              />
              <canvas ref={canvasRef} style={{ display: 'none' }} />
            </div>
          )}
        </div>
      </div>
    </Modal>
  );
};
