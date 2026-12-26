const utcTimestamp = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(Z|\+00:00)?$/;

export function readUtcTimestamp(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const match = utcTimestamp.exec(value);
  if (!match) return null;

  // SQLite can return the UTC expiry without an offset.
  const timestamp = match[1] ? value : `${value}Z`;
  const date = new Date(timestamp);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== value.slice(0, 19)) {
    return null;
  }
  return timestamp;
}
