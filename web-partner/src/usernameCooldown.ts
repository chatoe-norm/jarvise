export type CooldownCard = {
  can_set: boolean;
  remaining: number;
  cooldown_until_ms: number | null;
};

/** Delay until one `/me` refresh, or null when the server already allows a set.

`0` means the countdown has reached zero and the card should be fetched now.
*/
export function cooldownRefreshDelay(status: CooldownCard | undefined, nowMs: number): number | null {
  if (!status || status.can_set || status.remaining <= 0 || status.cooldown_until_ms == null) return null;
  return Math.max(0, status.cooldown_until_ms - nowMs);
}
