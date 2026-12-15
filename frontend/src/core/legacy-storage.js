/**
 * Removes what the previous chat (the old /conversation feature) left in the
 * browser: thread ids and conversation lists in localStorage, conversation
 * snapshots in IndexedDB. The assistant keeps none of this on the device;
 * its conversations live on the server.
 */
const LEGACY_NAME = "multi-agent-job-assistant";
const LEGACY_KEYS = [
  `${LEGACY_NAME}-thread-id`,
  `${LEGACY_NAME}-conversation-threads`,
  `${LEGACY_NAME}-conversation-owner`,
];

export function clearLegacyConversationData(userId = null) {
  try {
    for (const key of LEGACY_KEYS) {
      localStorage.removeItem(key);
      if (userId) {
        localStorage.removeItem(`${key}:${userId}`);
      }
    }
  } catch {
    // Storage disabled: nothing was kept either.
  }

  if (!globalThis.indexedDB) {
    return;
  }
  const databases = userId ? [LEGACY_NAME, `${LEGACY_NAME}:${userId}`] : [LEGACY_NAME];
  for (const name of databases) {
    try {
      indexedDB.deleteDatabase(name);
    } catch {
      // Best effort: a blocked deletion completes when the old tab closes.
    }
  }
}
