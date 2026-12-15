export const LOADING_STATUS_MS = 800;

export function scheduleLoadingStatus(show: () => void) {
  const timer = setTimeout(show, LOADING_STATUS_MS);
  return () => clearTimeout(timer);
}

export function previousForIdentity<T>(previous: T, previousIdentity: unknown, identity: unknown): T | undefined {
  return previousIdentity === identity ? previous : undefined;
}
