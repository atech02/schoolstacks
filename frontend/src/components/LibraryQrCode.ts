/**
 * LibraryQrCode.ts — Zero-dependency ISO/IEC 18004 QR Code (Byte mode, ECC Level M, Versions 1–4)
 * encoder producing scannable boolean module matrices & crisp vector SVG markup.
 *
 * Capacity at ECC Level M (up to 64 UTF-8 bytes — comfortably covers all SchoolStacks
 * physical copy identifiers such as `SS-LIB-1-LIB-000001` and custom barcodes).
 */

interface QrVersionSpec {
  version: number;
  size: number;
  totalCodewords: number;
  ecCodewordsPerBlock: number;
  numBlocks: number;
  dataCodewordsPerBlock: number;
  alignmentCenters: number[];
}

// ISO/IEC 18004 Table 9 — ECC Level M, Versions 1–4 (all single-group uniform blocks)
const QR_SPECS_M: QrVersionSpec[] = [
  { version: 1, size: 21, totalCodewords: 26, ecCodewordsPerBlock: 10, numBlocks: 1, dataCodewordsPerBlock: 16, alignmentCenters: [] },
  { version: 2, size: 25, totalCodewords: 44, ecCodewordsPerBlock: 16, numBlocks: 1, dataCodewordsPerBlock: 28, alignmentCenters: [6, 18] },
  { version: 3, size: 29, totalCodewords: 70, ecCodewordsPerBlock: 26, numBlocks: 1, dataCodewordsPerBlock: 44, alignmentCenters: [6, 22] },
  { version: 4, size: 33, totalCodewords: 100, ecCodewordsPerBlock: 18, numBlocks: 2, dataCodewordsPerBlock: 32, alignmentCenters: [6, 26] },
];

// GF(256) with primitive polynomial 0x11D
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) {
    GF_EXP[i] = GF_EXP[i - 255];
  }
})();

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(degree: number): number[] {
  let poly = [1];
  for (let i = 0; i < degree; i++) {
    const next = new Array(poly.length + 1).fill(0);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function rsRemainder(data: number[], ecLen: number): number[] {
  const gen = rsGeneratorPoly(ecLen);
  const rem = new Array(ecLen).fill(0);
  for (const byte of data) {
    const factor = byte ^ rem.shift()!;
    rem.push(0);
    if (factor !== 0) {
      for (let i = 0; i < ecLen; i++) {
        rem[i] ^= gfMul(gen[i + 1], factor);
      }
    }
  }
  return rem;
}

// Format info (ECC Level M = 00 -> 2-bit indicator 00, mask 0..7) with BCH(15,5) + mask 0x5412
function computeFormatBits(mask: number): number {
  const data = (0b00 << 3) | (mask & 7); // ECC M = 00
  let rem = data << 10;
  for (let i = 14; i >= 10; i--) {
    if ((rem >> i) & 1) rem ^= 0x537 << (i - 10);
  }
  return ((data << 10) | rem) ^ 0x5412;
}

function maskCondition(mask: number, r: number, c: number): boolean {
  switch (mask) {
    case 0: return (r + c) % 2 === 0;
    case 1: return r % 2 === 0;
    case 2: return c % 3 === 0;
    case 3: return (r + c) % 3 === 0;
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
    case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
    default: return false;
  }
}

export const QR_QUIET_ZONE_MODULES = 4;
export const QR_MAX_UTF8_BYTES = 62;

function evaluateMaskPenalty(candidate: boolean[][]): number {
  const size = candidate.length;
  let penalty = 0;
  let darkCount = 0;

  // Rule 1: Adjacent modules in row/column with same color (5+ in a row: 3 + (len - 5))
  for (let r = 0; r < size; r++) {
    let rowRun = 1;
    let colRun = 1;
    for (let c = 0; c < size; c++) {
      if (candidate[r][c]) darkCount++;
      if (c > 0) {
        if (candidate[r][c] === candidate[r][c - 1]) {
          rowRun++;
          if (rowRun === 5) penalty += 3;
          else if (rowRun > 5) penalty += 1;
        } else {
          rowRun = 1;
        }
        if (candidate[c][r] === candidate[c - 1][r]) {
          colRun++;
          if (colRun === 5) penalty += 3;
          else if (colRun > 5) penalty += 1;
        } else {
          colRun = 1;
        }
      }
    }
  }

  // Rule 2: 2x2 blocks of modules in same color (+3 each)
  for (let r = 0; r < size - 1; r++) {
    for (let c = 0; c < size - 1; c++) {
      const v = candidate[r][c];
      if (v === candidate[r][c + 1] && v === candidate[r + 1][c] && v === candidate[r + 1][c + 1]) {
        penalty += 3;
      }
    }
  }

  // Rule 3: Finder-like 1:1:3:1:1 patterns with 4-module light quiet side (+40 each)
  const patA = [true, false, true, true, true, false, true, false, false, false, false];
  const patB = [false, false, false, false, true, false, true, true, true, false, true];
  for (let r = 0; r < size; r++) {
    for (let c = 0; c <= size - 11; c++) {
      let rowMatchA = true;
      let rowMatchB = true;
      let colMatchA = true;
      let colMatchB = true;
      for (let k = 0; k < 11; k++) {
        const rv = candidate[r][c + k];
        const cv = candidate[c + k][r];
        if (rv !== patA[k]) rowMatchA = false;
        if (rv !== patB[k]) rowMatchB = false;
        if (cv !== patA[k]) colMatchA = false;
        if (cv !== patB[k]) colMatchB = false;
      }
      if (rowMatchA || rowMatchB) penalty += 40;
      if (colMatchA || colMatchB) penalty += 40;
    }
  }

  // Rule 4: Proportion of dark modules deviation from 50%
  const pct = (darkCount * 100) / (size * size);
  penalty += Math.floor(Math.abs(pct - 50) / 5) * 10;
  return penalty;
}

export function generateQrMatrix(text: string): boolean[][] {
  if (typeof text !== 'string' || text.length === 0) {
    throw new RangeError('QR payload must be a non-empty string.');
  }
  const utf8 = new TextEncoder().encode(text);
  if (utf8.length === 0 || utf8.length > QR_MAX_UTF8_BYTES) {
    throw new RangeError(
      `QR payload exceeds maximum supported length of ${QR_MAX_UTF8_BYTES} UTF-8 bytes (received ${utf8.length} bytes).`
    );
  }
  const totalBitsNeeded = 4 + 8 + utf8.length * 8;
  const spec = QR_SPECS_M.find((s) => s.dataCodewordsPerBlock * s.numBlocks * 8 >= totalBitsNeeded);
  if (!spec) {
    throw new RangeError(
      `QR payload of ${utf8.length} UTF-8 bytes cannot fit in supported Versions 1-4 (ECC Level M).`
    );
  }

  const totalDataCw = spec.dataCodewordsPerBlock * spec.numBlocks;
  const bits: number[] = [];
  const pushBits = (val: number, len: number) => {
    for (let i = len - 1; i >= 0; i--) bits.push((val >> i) & 1);
  };

  // Byte mode (0100) + 8-bit char count + payload bytes
  pushBits(0b0100, 4);
  pushBits(utf8.length, 8);
  for (const b of utf8) pushBits(b, 8);

  // Terminator (up to 4 zeros) + byte alignment
  const maxBits = totalDataCw * 8;
  for (let i = 0; i < 4 && bits.length < maxBits; i++) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);

  const dataCw: number[] = [];
  for (let i = 0; i < bits.length; i += 8) {
    let byte = 0;
    for (let j = 0; j < 8; j++) byte = (byte << 1) | bits[i + j];
    dataCw.push(byte);
  }
  const padBytes = [0xec, 0x11];
  let padIdx = 0;
  while (dataCw.length < totalDataCw) {
    dataCw.push(padBytes[padIdx % 2]);
    padIdx++;
  }

  // Split into blocks & compute Reed-Solomon EC codewords
  const dataBlocks: number[][] = [];
  const ecBlocks: number[][] = [];
  for (let b = 0; b < spec.numBlocks; b++) {
    const start = b * spec.dataCodewordsPerBlock;
    const block = dataCw.slice(start, start + spec.dataCodewordsPerBlock);
    dataBlocks.push(block);
    ecBlocks.push(rsRemainder(block, spec.ecCodewordsPerBlock));
  }

  // Interleave data and EC codewords
  const finalCw: number[] = [];
  for (let i = 0; i < spec.dataCodewordsPerBlock; i++) {
    for (let b = 0; b < spec.numBlocks; b++) finalCw.push(dataBlocks[b][i]);
  }
  for (let i = 0; i < spec.ecCodewordsPerBlock; i++) {
    for (let b = 0; b < spec.numBlocks; b++) finalCw.push(ecBlocks[b][i]);
  }

  const size = spec.size;
  const grid: boolean[][] = Array.from({ length: size }, () => Array(size).fill(false));
  const reserved: boolean[][] = Array.from({ length: size }, () => Array(size).fill(false));

  const setModule = (r: number, c: number, dark: boolean) => {
    if (r >= 0 && r < size && c >= 0 && c < size) {
      grid[r][c] = dark;
      reserved[r][c] = true;
    }
  };

  // Finder patterns + separators
  const placeFinder = (top: number, left: number) => {
    for (let r = -1; r <= 7; r++) {
      for (let c = -1; c <= 7; c++) {
        const rr = top + r;
        const cc = left + c;
        if (rr < 0 || rr >= size || cc < 0 || cc >= size) continue;
        const inOuter = r >= 0 && r <= 6 && c >= 0 && c <= 6;
        const isBorder = r === 0 || r === 6 || c === 0 || c === 6;
        const isCenter = r >= 2 && r <= 4 && c >= 2 && c <= 4;
        setModule(rr, cc, inOuter && (isBorder || isCenter));
      }
    }
  };
  placeFinder(0, 0);
  placeFinder(0, size - 7);
  placeFinder(size - 7, 0);

  // Timing patterns
  for (let i = 8; i < size - 8; i++) {
    setModule(6, i, i % 2 === 0);
    setModule(i, 6, i % 2 === 0);
  }

  // Alignment patterns (Versions 2–4)
  for (const rCenter of spec.alignmentCenters) {
    for (const cCenter of spec.alignmentCenters) {
      if (reserved[rCenter][cCenter]) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc));
          setModule(rCenter + dr, cCenter + dc, dist !== 1);
        }
      }
    }
  }

  // Reserve format info strips + dark module
  for (let i = 0; i <= 8; i++) {
    reserved[8][i] = true;
    reserved[i][8] = true;
  }
  for (let i = size - 8; i < size; i++) {
    reserved[8][i] = true;
    reserved[i][8] = true;
  }
  setModule(size - 8, 8, true);

  // Place data bits in zigzag column pairs
  const allBits: number[] = [];
  for (const cw of finalCw) {
    for (let i = 7; i >= 0; i--) allBits.push((cw >> i) & 1);
  }
  let bitIdx = 0;
  let upward = true;
  for (let col = size - 1; col >= 1; col -= 2) {
    if (col === 6) col--;
    for (let step = 0; step < size; step++) {
      const r = upward ? size - 1 - step : step;
      for (const c of [col, col - 1]) {
        if (!reserved[r][c]) {
          grid[r][c] = bitIdx < allBits.length ? allBits[bitIdx] === 1 : false;
          bitIdx++;
        }
      }
    }
    upward = !upward;
  }

  // Evaluate masks 0..7 and select lowest penalty (simplified balance + runs penalty)
  let bestMask = 0;
  let bestPenalty = Infinity;
  let bestGrid = grid;

  for (let m = 0; m < 8; m++) {
    const candidate = grid.map((row, r) =>
      row.map((val, c) => (reserved[r][c] ? val : maskCondition(m, r, c) ? !val : val))
    );
    const fmt = computeFormatBits(m);
    const fmtBit = (i: number) => Boolean((fmt >> i) & 1);
    for (let i = 0; i <= 5; i++) candidate[8][i] = fmtBit(14 - i);
    candidate[8][7] = fmtBit(8);
    candidate[8][8] = fmtBit(7);
    candidate[7][8] = fmtBit(6);
    for (let i = 0; i <= 5; i++) candidate[5 - i][8] = fmtBit(5 - i);
    // Format Copy 2 (ISO/IEC 18004 Figure 25):
    // Top-right: bit 7 at (8, size-8) .. bit 0 at (8, size-1)
    for (let i = 0; i <= 7; i++) candidate[8][size - 1 - i] = fmtBit(i);
    // Bottom-left: bit 14 (MSB) at (size-1, 8) UP TO bit 8 at (size-7, 8)
    for (let i = 0; i <= 6; i++) candidate[size - 1 - i][8] = fmtBit(14 - i);

    const penalty = evaluateMaskPenalty(candidate);
    if (penalty < bestPenalty) {
      bestPenalty = penalty;
      bestMask = m;
      bestGrid = candidate;
    }
  }
  void bestMask;
  return bestGrid;
}

export function buildQrSvgString(text: string, pixelSize = 110, quietZone = QR_QUIET_ZONE_MODULES): string {
  const matrix = generateQrMatrix(text);
  const n = matrix.length;
  const quiet = Math.max(QR_QUIET_ZONE_MODULES, Math.floor(quietZone));
  const total = n + quiet * 2;
  let rects = '';
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (matrix[r][c]) {
        rects += `<rect x="${c + quiet}" y="${r + quiet}" width="1" height="1" fill="#000"/>`;
      }
    }
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" width="${pixelSize}" height="${pixelSize}" shape-rendering="crispEdges"><rect width="${total}" height="${total}" fill="#fff"/>${rects}</svg>`;
}
