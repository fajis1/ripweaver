export const WHATS_NEW_STORAGE_KEY = 'ripweaver.whatsNewSeenId';
export const WHATS_NEW_RELEASE_ID = '2026-12-guided-vision-scout-v1';

export function shouldShowWhatsNew(): boolean {
  try {
    return window.localStorage.getItem(WHATS_NEW_STORAGE_KEY) !== WHATS_NEW_RELEASE_ID;
  } catch {
    return false;
  }
}

export function markWhatsNewSeen(): void {
  try {
    window.localStorage.setItem(WHATS_NEW_STORAGE_KEY, WHATS_NEW_RELEASE_ID);
  } catch {
    // Ignore storage errors (private mode / quota).
  }
}
