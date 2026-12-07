export type Env = Record<string, string | undefined>;

export const LOOPBACK_HOST = '127.0.0.1';
export const ALL_INTERFACES_HOST = '0.0.0.0';

/** True when running on Railway (Railway injects RAILWAY_ENVIRONMENT_ID into every deployment). */
export function isRailway(env: Env): boolean {
  return Boolean(env.RAILWAY_ENVIRONMENT_ID);
}

/**
 * Host the public Express server binds to.
 * FTREE_WEB_HOST overrides; otherwise 0.0.0.0 on Railway and 127.0.0.1 locally.
 */
export function resolveWebHost(env: Env): string {
  const override = env.FTREE_WEB_HOST?.trim();
  if (override) return override;
  return isRailway(env) ? ALL_INTERFACES_HOST : LOOPBACK_HOST;
}

export function resolveWebPort(env: Env): number {
  return Number(env.PORT || 3000);
}

export function resolvePythonPort(env: Env): number {
  return Number(env.FTREE_PORT || 8001);
}

/** The Python backend is internal only and always stays on loopback. */
export const PYTHON_HOST = LOOPBACK_HOST;
