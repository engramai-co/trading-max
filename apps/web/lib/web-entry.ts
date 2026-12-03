import {
  evaluateHostRequest,
  resolveHostPolicy,
  type HostPolicyDecision,
} from "./web-entry-policy.mjs";

export { type HostPolicyDecision };

const REJECTED_HEADERS = {
  "Cache-Control": "private, no-store",
  "Content-Type": "application/json",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
} as const;

const loggedWarnings = new Set<string>();

function warnOnce(message: string) {
  if (loggedWarnings.has(message)) return;
  loggedWarnings.add(message);
  console.warn(message);
}

export function webEntryRejectionResponse(
  decision: Extract<HostPolicyDecision, { allowed: false }>,
  method: string,
): Response {
  if (method.toUpperCase() === "HEAD") {
    return new Response(null, { status: decision.status, headers: REJECTED_HEADERS });
  }
  return Response.json(
    {
      detail: {
        code: decision.code,
        message: decision.message,
      },
    },
    { status: decision.status, headers: REJECTED_HEADERS },
  );
}

export function evaluateWebRequest(
  request: Request,
  options?: {
    env?: Record<string, string | undefined>;
    onWarning?: (message: string) => void;
  },
): HostPolicyDecision {
  const env = options?.env ?? process.env;
  const policy = resolveHostPolicy(env);
  if (policy.warning) {
    (options?.onWarning ?? warnOnce)(policy.warning);
  }
  return evaluateHostRequest({
    method: request.method,
    hostHeader: request.headers.get("host"),
    policy,
  });
}
