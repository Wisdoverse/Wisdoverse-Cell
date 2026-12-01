export const DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 300;
export const MIN_HEARTBEAT_INTERVAL_SECONDS = 60;

const adapterFields = {
  baseUrl: "base_url",
  path: "path",
  command: "command",
  model: "model",
  cwd: "cwd",
  promptTemplate: "prompt_template",
  maxCostUsd: "max_cost_usd",
} as const;

type TextFields = Record<keyof typeof adapterFields, string>;
type AdapterFields = TextFields & {
  heartbeatEnabled: boolean;
  heartbeatIntervalSeconds: string;
};

function configText(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(String).join(" ");
  return "";
}

export function readAgentAdapterFields(config: Record<string, unknown> = {}): AdapterFields {
  const interval = config.heartbeat_interval_seconds;
  const parsedInterval = typeof interval === "number" ||
    (typeof interval === "string" && /^[+-]?\d+$/.test(interval.trim()))
    ? Math.trunc(Number(interval))
    : DEFAULT_HEARTBEAT_INTERVAL_SECONDS;
  return {
    baseUrl: configText(config.base_url),
    path: configText(config.path),
    command: configText(config.command),
    model: configText(config.model),
    cwd: configText(config.cwd),
    promptTemplate: configText(config.prompt_template),
    maxCostUsd: config.max_cost_usd == null ? "" : String(config.max_cost_usd),
    heartbeatEnabled: config.heartbeat_enabled === true,
    heartbeatIntervalSeconds: String(Number.isSafeInteger(parsedInterval)
      ? Math.max(parsedInterval, MIN_HEARTBEAT_INTERVAL_SECONDS)
      : DEFAULT_HEARTBEAT_INTERVAL_SECONDS),
  };
}

export function isValidHeartbeatInterval(value: string): boolean {
  const seconds = Number(value);
  return Number.isSafeInteger(seconds) && seconds >= MIN_HEARTBEAT_INTERVAL_SECONDS;
}

export function buildAgentAdapterConfig(
  form: AdapterFields,
  original: Record<string, unknown> = {},
): Record<string, unknown> {
  const existing = readAgentAdapterFields(original);
  const config = { ...original };
  // Keep the original value and type unless the operator edited the displayed text.
  for (const field of Object.keys(adapterFields) as (keyof TextFields)[]) {
    if (form[field] === existing[field]) continue;
    const key = adapterFields[field];
    const value = form[field].trim();
    if (value) config[key] = field === "maxCostUsd" ? Number(value) : value;
    else delete config[key];
  }
  if (form.heartbeatEnabled !== existing.heartbeatEnabled) {
    config.heartbeat_enabled = form.heartbeatEnabled;
  }
  if (form.heartbeatEnabled && (
    !existing.heartbeatEnabled || form.heartbeatIntervalSeconds !== existing.heartbeatIntervalSeconds
  )) {
    config.heartbeat_interval_seconds = Number(form.heartbeatIntervalSeconds);
  }
  return config;
}
