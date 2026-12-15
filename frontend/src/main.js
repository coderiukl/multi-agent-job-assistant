import {
  forgetAuthenticatedUser,
  getSessionContext,
  getStoredUserId,
  setAuthenticatedUser,
} from "./core/auth-storage.js";
import { clearConversationCache } from "./core/conversation-cache.js";
import { clearConversationStorage } from "./core/conversation-storage.js";
import { elements } from "./core/elements.js";
import { createAuthController } from "./features/auth/auth-controller.js";
import {
  createChatController,
  forgetAssistantSession,
} from "./features/assistant/chat-controller.js";
import { bindThemeToggle } from "./shared/theme.js";

import "./css/index.css";

const authController = createAuthController({ clearPrivateData });

bootstrapApplication().catch((error) => {
  console.error("Application initialization failed:", error);
});

async function bootstrapApplication() {
  bindThemeToggle(elements.themeToggle);
  authController.bindEvents();

  const user = await authController.restoreSession();
  if (!user) {
    return;
  }

  setAuthenticatedUser(String(user?.user_id ?? user?.userId ?? ""));
  if (!getSessionContext()) {
    return;
  }

  // Drop storage that was not scoped to an account (left by older versions).
  clearConversationStorage(null);
  await clearConversationCache(null);

  authController.showWorkspace(user);

  const controller = createChatController({
    getUserId: getStoredUserId,
  });
  await controller.start();
}

async function clearPrivateData(userId = getStoredUserId()) {
  elements.appShell.hidden = true;

  forgetAssistantSession(userId);
  clearConversationStorage(userId);

  try {
    await clearConversationCache(userId);
  } finally {
    forgetAuthenticatedUser();
  }
}
