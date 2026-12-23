const pad = (value: number): string => String(value).padStart(2, '0');

function formatParts(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function toDate(value: number): Date | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Formats unix seconds (possibly fractional) as local `YYYY-MM-DD HH:mm:ss`. */
export function formatDateTime(seconds: number | null | undefined): string {
  const date = typeof seconds === 'number' ? toDate(seconds * 1000) : null;
  return date ? formatParts(date) : '—';
}

/** Formats unix milliseconds as local `HH:mm:ss`. */
export function formatClock(ms: number): string {
  const date = toDate(ms);
  return date ? `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}` : '—';
}

export function formatDuration(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} s`;
}

const numberFormat = new Intl.NumberFormat('zh-CN');

export function formatNumber(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? numberFormat.format(value) : '—';
}

/** `2026-12-18` → `12-18`; anything else is shown as is. */
export function shortDate(date: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  return match ? `${match[2]}-${match[3]}` : date;
}

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function isScalar(value: unknown): boolean {
  return value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean';
}

/** Long or multi-line strings read better as text blocks than as table cells. */
export function isLongText(value: unknown): value is string {
  return typeof value === 'string' && (value.length > 160 || value.includes('\n'));
}

export function toCount(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : 0;
}

/** Own property of a lookup table only, so a key like `constructor` or `__proto__` cannot fall through to `Object.prototype`. */
export function own<T>(table: Record<string, T>, key: string): T | undefined {
  return Object.hasOwn(table, key) ? table[key] : undefined;
}
