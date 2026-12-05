// Client-side recovery routing only. The server independently verifies owner,
// incarnation and stable message at every append; none of this grants authority.
const PREFIX = "hwrag_versioned_turn_v1:";

export interface VersionedChatTurn {
  userId: string;
  assistantId: string;
  state: "preparing" | "active" | "terminal";
  runId?: string;
}
export interface VersionedChatWrite {
  incarnation: string;
  turn?: VersionedChatTurn;
}

const cache = new Map<string, VersionedChatWrite>();
const volatile = new Set<string>();

export function readVersionedChatWrite(sid: string): VersionedChatWrite | undefined {
  if (volatile.has(sid)) return cache.get(sid);
  // A different tab can commit the turn; prefer the shared current fence
  // rather than allowing this tab's stale cache to reconstruct it again.
  try {
    const raw = localStorage.getItem(PREFIX + encodeURIComponent(sid));
    if (!raw) {
      cache.delete(sid);
      return undefined;
    }
    const value: VersionedChatWrite = JSON.parse(raw);
    if (typeof value?.incarnation !== "string" || !/^[0-9a-f]{32}$/.test(value.incarnation)) return undefined;
    if (value.turn && (
      typeof value.turn.userId !== "string" || typeof value.turn.assistantId !== "string"
      || !["preparing", "active", "terminal"].includes(value.turn.state)
      || (value.turn.runId !== undefined && typeof value.turn.runId !== "string")
    )) return undefined;
    cache.set(sid, value);
    return value;
  } catch {
    return cache.get(sid);
  }
}

export function writeVersionedChatWrite(sid: string, value: VersionedChatWrite): boolean {
  // Keep the in-memory routing fence even if browser storage is unavailable.
  cache.set(sid, value);
  try {
    localStorage.setItem(PREFIX + encodeURIComponent(sid), JSON.stringify(value));
    volatile.delete(sid);
    return true;
  } catch {
    volatile.add(sid);
    return false;
  }
}

export function removeVersionedChatWrite(sid: string): void {
  cache.delete(sid);
  volatile.delete(sid);
  try {
    localStorage.removeItem(PREFIX + encodeURIComponent(sid));
  } catch {
    // Deletion of a browser cache cannot affect server ownership.
  }
}
