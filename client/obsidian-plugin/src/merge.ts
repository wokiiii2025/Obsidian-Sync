export interface DiffLine {
  type: "equal" | "add" | "del";
  text: string;
}

export interface Merge3Result {
  ok: boolean;
  merged: string;
  conflictCount: number;
}

interface EditSpan {
  baseStart: number;
  baseEnd: number;
  replacement: string[];
}

const MAX_LCS_CELLS = 4_000_000;

function splitLines(text: string): string[] {
  if (!text) {
    return [];
  }
  return text.replace(/\r\n/g, "\n").split("\n");
}

/**
 * Compute line-level diff using suffix/prefix trimming + DP LCS (falls back safely on huge files).
 */
export function computeLineDiff(leftText: string, rightText: string): DiffLine[] {
  const a = splitLines(leftText);
  const b = splitLines(rightText);

  let prefix = 0;
  while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) {
    prefix += 1;
  }
  let suffix = 0;
  while (
    suffix < a.length - prefix &&
    suffix < b.length - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const midA = a.slice(prefix, a.length - suffix);
  const midB = b.slice(prefix, b.length - suffix);
  const result: DiffLine[] = [];

  for (let i = 0; i < prefix; i += 1) {
    result.push({ type: "equal", text: a[i] });
  }

  if (midA.length === 0) {
    for (const line of midB) {
      result.push({ type: "add", text: line });
    }
  } else if (midB.length === 0) {
    for (const line of midA) {
      result.push({ type: "del", text: line });
    }
  } else if (midA.length * midB.length > MAX_LCS_CELLS) {
    // Guard against O(N*M) memory blowup on enormous files
    for (const line of midA) {
      result.push({ type: "del", text: line });
    }
    for (const line of midB) {
      result.push({ type: "add", text: line });
    }
  } else {
    const m = midA.length;
    const n = midB.length;
    const cols = n + 1;
    const dp = new Uint32Array((m + 1) * cols);

    for (let i = m - 1; i >= 0; i -= 1) {
      const rowOffset = i * cols;
      const nextRowOffset = (i + 1) * cols;
      for (let j = n - 1; j >= 0; j -= 1) {
        if (midA[i] === midB[j]) {
          dp[rowOffset + j] = dp[nextRowOffset + j + 1] + 1;
        } else {
          const down = dp[nextRowOffset + j];
          const right = dp[rowOffset + j + 1];
          dp[rowOffset + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midA[i] === midB[j]) {
        result.push({ type: "equal", text: midA[i] });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * cols + j] >= dp[i * cols + j + 1]) {
        result.push({ type: "del", text: midA[i] });
        i += 1;
      } else {
        result.push({ type: "add", text: midB[j] });
        j += 1;
      }
    }
    while (i < m) {
      result.push({ type: "del", text: midA[i] });
      i += 1;
    }
    while (j < n) {
      result.push({ type: "add", text: midB[j] });
      j += 1;
    }
  }

  for (let i = a.length - suffix; i < a.length; i += 1) {
    result.push({ type: "equal", text: a[i] });
  }
  return result;
}

function diffToSpans(baseText: string, targetText: string): EditSpan[] {
  const diff = computeLineDiff(baseText, targetText);
  const spans: EditSpan[] = [];
  let basePos = 0;
  let idx = 0;

  while (idx < diff.length) {
    if (diff[idx].type === "equal") {
      basePos += 1;
      idx += 1;
      continue;
    }
    const baseStart = basePos;
    const replacement: string[] = [];
    while (idx < diff.length && diff[idx].type !== "equal") {
      if (diff[idx].type === "del") {
        basePos += 1;
      } else {
        replacement.push(diff[idx].text);
      }
      idx += 1;
    }
    spans.push({ baseStart, baseEnd: basePos, replacement });
  }
  return spans;
}

function arraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) {
    return false;
  }
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) {
      return false;
    }
  }
  return true;
}

/**
 * Line-level 3-way merge for Markdown files.
 * Automatically merges non-overlapping edits cleanly; flags true overlapping edits as conflicts.
 */
export function merge3Way(baseText: string, localText: string, remoteText: string): Merge3Result {
  const normBase = baseText.replace(/\r\n/g, "\n");
  const normLocal = localText.replace(/\r\n/g, "\n");
  const normRemote = remoteText.replace(/\r\n/g, "\n");

  if (normLocal === normRemote) {
    return { ok: true, merged: normLocal, conflictCount: 0 };
  }
  if (normLocal === normBase) {
    return { ok: true, merged: normRemote, conflictCount: 0 };
  }
  if (normRemote === normBase) {
    return { ok: true, merged: normLocal, conflictCount: 0 };
  }

  const baseLines = splitLines(normBase);
  const localSpans = diffToSpans(normBase, normLocal);
  const remoteSpans = diffToSpans(normBase, normRemote);

  const output: string[] = [];
  let baseCursor = 0;
  let li = 0;
  let ri = 0;
  let conflictCount = 0;

  while (li < localSpans.length || ri < remoteSpans.length) {
    const l = localSpans[li];
    const r = remoteSpans[ri];

    if (l && (!r || l.baseEnd < r.baseStart || (l.baseEnd === r.baseStart && l.baseStart < r.baseStart))) {
      for (let k = baseCursor; k < l.baseStart; k += 1) {
        output.push(baseLines[k]);
      }
      output.push(...l.replacement);
      baseCursor = l.baseEnd;
      li += 1;
      continue;
    }

    if (r && (!l || r.baseEnd < l.baseStart || (r.baseEnd === l.baseStart && r.baseStart < l.baseStart))) {
      for (let k = baseCursor; k < r.baseStart; k += 1) {
        output.push(baseLines[k]);
      }
      output.push(...r.replacement);
      baseCursor = r.baseEnd;
      ri += 1;
      continue;
    }

    // Overlapping spans: coalesce all mutually overlapping spans from both sides
    let regionStart = Math.min(l.baseStart, r.baseStart);
    let regionEnd = Math.max(l.baseEnd, r.baseEnd);
    let liEnd = li + 1;
    let riEnd = ri + 1;

    let expanded = true;
    while (expanded) {
      expanded = false;
      while (liEnd < localSpans.length && localSpans[liEnd].baseStart <= regionEnd) {
        regionEnd = Math.max(regionEnd, localSpans[liEnd].baseEnd);
        liEnd += 1;
        expanded = true;
      }
      while (riEnd < remoteSpans.length && remoteSpans[riEnd].baseStart <= regionEnd) {
        regionEnd = Math.max(regionEnd, remoteSpans[riEnd].baseEnd);
        riEnd += 1;
        expanded = true;
      }
    }

    for (let k = baseCursor; k < regionStart; k += 1) {
      output.push(baseLines[k]);
    }

    const localChunk = applySpansToRegion(baseLines, regionStart, regionEnd, localSpans.slice(li, liEnd));
    const remoteChunk = applySpansToRegion(baseLines, regionStart, regionEnd, remoteSpans.slice(ri, riEnd));

    if (arraysEqual(localChunk, remoteChunk)) {
      output.push(...localChunk);
    } else {
      conflictCount += 1;
      output.push("<<<<<<< LOCAL");
      output.push(...localChunk);
      output.push("=======");
      output.push(...remoteChunk);
      output.push(">>>>>>> REMOTE");
    }

    baseCursor = regionEnd;
    li = liEnd;
    ri = riEnd;
  }

  for (let k = baseCursor; k < baseLines.length; k += 1) {
    output.push(baseLines[k]);
  }

  return {
    ok: conflictCount === 0,
    merged: output.join("\n"),
    conflictCount
  };
}

function applySpansToRegion(baseLines: string[], start: number, end: number, spans: EditSpan[]): string[] {
  const out: string[] = [];
  let cursor = start;
  for (const span of spans) {
    for (let k = cursor; k < span.baseStart; k += 1) {
      out.push(baseLines[k]);
    }
    out.push(...span.replacement);
    cursor = span.baseEnd;
  }
  for (let k = cursor; k < end; k += 1) {
    out.push(baseLines[k]);
  }
  return out;
}
