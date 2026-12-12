/**
 * Pure TypeScript ISO/IEC 18004 QR Code matrix generator (Byte mode, Error Correction Level L,
 * versions 1–12 supporting up to 367 UTF-8 bytes). Zero external dependencies and zero network
 * calls so the Dashboard CSP (`img-src 'self'`) stays strict.
 */

interface VersionSpec {
  version: number;
  size: number;
  totalCodewords: number;
  ecPerBlock: number;
  blocks: [count: number, dataCodewords: number][];
  alignments: number[];
}

// Level-L capacity table for QR versions 1 through 12 (ISO/IEC 18004 Table 9).
const VERSIONS: readonly VersionSpec[] = [
  { version: 1, size: 21, totalCodewords: 26, ecPerBlock: 7, blocks: [[1, 19]], alignments: [] },
  { version: 2, size: 25, totalCodewords: 44, ecPerBlock: 10, blocks: [[1, 34]], alignments: [6, 18] },
  { version: 3, size: 29, totalCodewords: 70, ecPerBlock: 15, blocks: [[1, 55]], alignments: [6, 22] },
  { version: 4, size: 33, totalCodewords: 100, ecPerBlock: 20, blocks: [[1, 80]], alignments: [6, 26] },
  { version: 5, size: 37, totalCodewords: 134, ecPerBlock: 26, blocks: [[1, 108]], alignments: [6, 30] },
  { version: 6, size: 41, totalCodewords: 172, ecPerBlock: 18, blocks: [[2, 68]], alignments: [6, 34] },
  { version: 7, size: 45, totalCodewords: 196, ecPerBlock: 20, blocks: [[2, 78]], alignments: [6, 22, 38] },
  { version: 8, size: 49, totalCodewords: 242, ecPerBlock: 24, blocks: [[2, 97]], alignments: [6, 24, 42] },
  { version: 9, size: 53, totalCodewords: 292, ecPerBlock: 30, blocks: [[2, 116]], alignments: [6, 26, 46] },
  { version: 10, size: 57, totalCodewords: 346, ecPerBlock: 18, blocks: [[2, 68], [2, 69]], alignments: [6, 28, 50] },
  { version: 11, size: 61, totalCodewords: 404, ecPerBlock: 20, blocks: [[4, 81]], alignments: [6, 30, 54] },
  { version: 12, size: 65, totalCodewords: 466, ecPerBlock: 24, blocks: [[2, 92], [2, 93]], alignments: [6, 32, 58] },
];

// GF(256) tables with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D).
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
{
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
}

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(degree: number): Uint8Array {
  let poly = new Uint8Array([1]);
  for (let i = 0; i < degree; i++) {
    const next = new Uint8Array(poly.length + 1);
    const root = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], root);
    }
    poly = next;
  }
  return poly;
}

function rsRemainder(data: Uint8Array, ecCount: number): Uint8Array {
  const gen = rsGeneratorPoly(ecCount);
  const rem = new Uint8Array(ecCount);
  for (let i = 0; i < data.length; i++) {
    const factor = data[i] ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

function totalDataCapacity(spec: VersionSpec): number {
  return spec.blocks.reduce((sum, [count, cw]) => sum + count * cw, 0);
}

function chooseVersion(byteLen: number): VersionSpec {
  for (const spec of VERSIONS) {
    const countBits = spec.version <= 9 ? 8 : 16;
    const capBits = totalDataCapacity(spec) * 8;
    const neededBits = 4 + countBits + byteLen * 8;
    if (neededBits <= capBits) return spec;
  }
  throw new Error("QR payload exceeds maximum supported length");
}

function encodeCodewords(bytes: Uint8Array, spec: VersionSpec): Uint8Array {
  const dataCap = totalDataCapacity(spec);
  const bits: number[] = [];
  const pushBits = (val: number, len: number) => {
    for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
  };

  // Byte mode indicator (0100) + character count + payload bytes.
  pushBits(0b0100, 4);
  pushBits(bytes.length, spec.version <= 9 ? 8 : 16);
  for (const b of bytes) pushBits(b, 8);

  // Terminator (up to 4 zero bits) and byte alignment.
  const capBits = dataCap * 8;
  const term = Math.min(4, capBits - bits.length);
  for (let i = 0; i < term; i++) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);

  const data = new Uint8Array(dataCap);
  let idx = 0;
  for (let i = 0; i < bits.length; i += 8) {
    let byte = 0;
    for (let j = 0; j < 8; j++) byte = (byte << 1) | bits[i + j];
    data[idx++] = byte;
  }
  // Pad bytes alternating 0xEC, 0x11.
  let padToggle = 0;
  while (idx < dataCap) {
    data[idx++] = padToggle === 0 ? 0xec : 0x11;
    padToggle ^= 1;
  }

  // Split into RS blocks and interleave data + error correction codewords.
  const dataBlocks: Uint8Array[] = [];
  const ecBlocks: Uint8Array[] = [];
  let offset = 0;
  for (const [count, cw] of spec.blocks) {
    for (let b = 0; b < count; b++) {
      const slice = data.subarray(offset, offset + cw);
      offset += cw;
      dataBlocks.push(slice);
      ecBlocks.push(rsRemainder(slice, spec.ecPerBlock));
    }
  }

  const result = new Uint8Array(spec.totalCodewords);
  let out = 0;
  const maxDataLen = Math.max(...dataBlocks.map((b) => b.length));
  for (let i = 0; i < maxDataLen; i++) {
    for (const block of dataBlocks) {
      if (i < block.length) result[out++] = block[i];
    }
  }
  for (let i = 0; i < spec.ecPerBlock; i++) {
    for (const block of ecBlocks) {
      result[out++] = block[i];
    }
  }
  return result;
}

function formatBits(mask: number): number {
  // Error correction level L = 01 (2 bits), followed by 3-bit mask.
  const data = (0b01 << 3) | (mask & 0b111);
  let rem = data << 10;
  const poly = 0b10100110111;
  for (let i = 14; i >= 10; i--) {
    if ((rem >>> i) & 1) rem ^= poly << (i - 10);
  }
  return ((data << 10) | rem) ^ 0b101010000010010;
}

function versionBits(version: number): number {
  let rem = version << 12;
  const poly = 0b1111100100101;
  for (let i = 17; i >= 12; i--) {
    if ((rem >>> i) & 1) rem ^= poly << (i - 12);
  }
  return (version << 12) | rem;
}

function maskBit(mask: number, r: number, c: number): boolean {
  switch (mask) {
    case 0: return (r + c) % 2 === 0;
    case 1: return r % 2 === 0;
    case 2: return c % 3 === 0;
    case 3: return (r + c) % 3 === 0;
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
    default: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
  }
}

function buildMatrix(spec: VersionSpec, codewords: Uint8Array, mask: number): boolean[][] {
  const n = spec.size;
  const modules: boolean[][] = Array.from({ length: n }, () => Array<boolean>(n).fill(false));
  const isFunction: boolean[][] = Array.from({ length: n }, () => Array<boolean>(n).fill(false));

  const setFn = (r: number, c: number, dark: boolean) => {
    if (r >= 0 && r < n && c >= 0 && c < n) {
      modules[r][c] = dark;
      isFunction[r][c] = true;
    }
  };

  // Finder patterns + separators.
  const placeFinder = (top: number, left: number) => {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = top + dr;
        const c = left + dc;
        if (r < 0 || r >= n || c < 0 || c >= n) continue;
        const dist = Math.max(Math.abs(dr - 3), Math.abs(dc - 3));
        setFn(r, c, dist !== 2 && dist !== 4);
      }
    }
  };
  placeFinder(0, 0);
  placeFinder(0, n - 7);
  placeFinder(n - 7, 0);

  // Timing patterns.
  for (let i = 8; i < n - 8; i++) {
    setFn(6, i, i % 2 === 0);
    setFn(i, 6, i % 2 === 0);
  }

  // Alignment patterns.
  for (const r of spec.alignments) {
    for (const c of spec.alignments) {
      if ((r === 6 && c === 6) || (r === 6 && c === n - 7) || (r === n - 7 && c === 6)) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          setFn(r + dr, c + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
        }
      }
    }
  }

  // Reserve format info & dark module.
  for (let i = 0; i <= 8; i++) {
    if (i !== 6) {
      setFn(8, i, false);
      setFn(i, 8, false);
    }
  }
  for (let i = 0; i < 8; i++) {
    setFn(8, n - 1 - i, false);
    setFn(n - 1 - i, 8, false);
  }
  setFn(n - 8, 8, true);

  // Version info for version >= 7.
  if (spec.version >= 7) {
    const vBits = versionBits(spec.version);
    for (let i = 0; i < 18; i++) {
      const dark = Boolean((vBits >>> i) & 1);
      const a = Math.floor(i / 3);
      const b = n - 11 + (i % 3);
      setFn(a, b, dark);
      setFn(b, a, dark);
    }
  }

  // Place data bits in upward/downward 2-column zig-zag.
  let bitIdx = 0;
  const totalBits = codewords.length * 8;
  for (let right = n - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    const upward = ((right + 1) & 2) === 0;
    for (let vert = 0; vert < n; vert++) {
      const r = upward ? n - 1 - vert : vert;
      for (let j = 0; j < 2; j++) {
        const c = right - j;
        if (isFunction[r][c]) continue;
        let dark = false;
        if (bitIdx < totalBits) {
          dark = Boolean((codewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1);
          bitIdx++;
        }
        modules[r][c] = dark !== maskBit(mask, r, c);
      }
    }
  }

  // Write format info bits.
  const fBits = formatBits(mask);
  for (let i = 0; i <= 5; i++) modules[8][i] = Boolean((fBits >>> (14 - i)) & 1);
  modules[8][7] = Boolean((fBits >>> 8) & 1);
  modules[8][8] = Boolean((fBits >>> 7) & 1);
  modules[7][8] = Boolean((fBits >>> 6) & 1);
  for (let i = 9; i < 15; i++) modules[14 - i][8] = Boolean((fBits >>> (14 - i)) & 1);
  for (let i = 0; i < 8; i++) modules[8][n - 1 - i] = Boolean((fBits >>> i) & 1);
  for (let i = 0; i < 7; i++) modules[n - 7 + i][8] = Boolean((fBits >>> (14 - i)) & 1);

  return modules;
}

function penaltyScore(modules: boolean[][]): number {
  const n = modules.length;
  let score = 0;
  // Rule 1: runs of >= 5 same-color modules in rows/columns.
  for (let r = 0; r < n; r++) {
    let run = 1;
    for (let c = 1; c < n; c++) {
      if (modules[r][c] === modules[r][c - 1]) {
        run++;
        if (run === 5) score += 3;
        else if (run > 5) score += 1;
      } else {
        run = 1;
      }
    }
  }
  for (let c = 0; c < n; c++) {
    let run = 1;
    for (let r = 1; r < n; r++) {
      if (modules[r][c] === modules[r - 1][c]) {
        run++;
        if (run === 5) score += 3;
        else if (run > 5) score += 1;
      } else {
        run = 1;
      }
    }
  }
  // Rule 2: 2x2 same-color blocks.
  for (let r = 0; r < n - 1; r++) {
    for (let c = 0; c < n - 1; c++) {
      const color = modules[r][c];
      if (color === modules[r][c + 1] && color === modules[r + 1][c] && color === modules[r + 1][c + 1]) {
        score += 3;
      }
    }
  }
  // Rule 4: dark/light balance.
  let darkCount = 0;
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (modules[r][c]) darkCount++;
    }
  }
  const pct = (darkCount * 100) / (n * n);
  score += Math.floor(Math.abs(pct - 50) / 5) * 10;
  return score;
}

export interface QrMatrix {
  size: number;
  version: number;
  modules: boolean[][];
  svgPath: string;
}

/** Encode ``text`` as an ISO/IEC 18004 QR matrix plus a single compact SVG path (with 4-module quiet zone). */
export function encodeQrMatrix(text: string): QrMatrix {
  const bytes = new TextEncoder().encode(text);
  const spec = chooseVersion(bytes.length);
  const codewords = encodeCodewords(bytes, spec);

  let bestMatrix: boolean[][] | null = null;
  let bestScore = Infinity;
  for (let mask = 0; mask < 8; mask++) {
    const candidate = buildMatrix(spec, codewords, mask);
    const score = penaltyScore(candidate);
    if (score < bestScore) {
      bestScore = score;
      bestMatrix = candidate;
    }
  }
  const modules = bestMatrix!;
  const quiet = 4;
  const parts: string[] = [];
  for (let r = 0; r < spec.size; r++) {
    for (let c = 0; c < spec.size; c++) {
      if (modules[r][c]) {
        parts.push(`M${c + quiet},${r + quiet}h1v1h-1z`);
      }
    }
  }
  return {
    size: spec.size + quiet * 2,
    version: spec.version,
    modules,
    svgPath: parts.join(""),
  };
}
