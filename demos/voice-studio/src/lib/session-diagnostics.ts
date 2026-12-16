/** Capabilities stay in memory and HTTP headers, outside settings and URLs. */
const access = new Map<string, string>();

export function createDiagnosticAccess(sessionId: string) {
  const token = crypto.randomUUID();
  access.set(sessionId, token);
  if (access.size > 100) access.delete(access.keys().next().value!);
  return token;
}

export function diagnosticHeaders(sessionId?: string): Record<string, string> {
  const token = sessionId ? access.get(sessionId) : undefined;
  return token ? { "X-Session-Token": token } : {};
}

/** True only after createDiagnosticAccess() has minted a session token for this sessionId. */
export function hasDiagnosticAccess(sessionId?: string): boolean {
  return Boolean(diagnosticHeaders(sessionId)["X-Session-Token"]);
}
