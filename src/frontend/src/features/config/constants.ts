/**
 * List of portal container ids of the app.
 * Take a look at `_document.tsx`
 */
export enum PORTALS {
    DRAG_PREVIEW = 'portal-drag-preview',
}

// Default page size for the API
export const DEFAULT_PAGE_SIZE = 20;

// Default silent login retry interval in milliseconds
export const SILENT_LOGIN_RETRY_INTERVAL = 30 * 1000; // 30 seconds

// Session storage keys
export const APP_STORAGE_PREFIX = "messages_";
export const SESSION_EXPIRED_KEY = APP_STORAGE_PREFIX + "session_expired";
export const PREFER_SEND_MODE_KEY = APP_STORAGE_PREFIX + "prefer-send-mode";
// Hiding a suggestion asks for a confirmation once a session.
export const HIDE_SUGGESTION_CONFIRMED_KEY = APP_STORAGE_PREFIX + "hide-suggestion-confirmed";
export const THEME_KEY = APP_STORAGE_PREFIX + "theme";
export const MESSAGE_IMPORT_TASK_KEY = APP_STORAGE_PREFIX + "message-import-task";
export const EXTERNAL_IMAGES_CONSENT_KEY = APP_STORAGE_PREFIX + "external-images-consent";
export const THREAD_SELECTED_FILTERS_KEY = APP_STORAGE_PREFIX + "thread-selected-filters";
export const SILENT_LOGIN_RETRY_KEY = APP_STORAGE_PREFIX + "silent-login-retry";
export const OIDC_LOGIN_ATTEMPT_KEY = APP_STORAGE_PREFIX + "oidc-login-attempt";
export const OIDC_LOGIN_FAILED_KEY = APP_STORAGE_PREFIX + "oidc-login-failed";
export const EXPANDED_FOLDERS_KEY = APP_STORAGE_PREFIX + "expanded-folders";
export const COMPOSE_WINDOWS_STORAGE_KEY = APP_STORAGE_PREFIX + "compose-windows";
export const LAST_ACTIVE_MAILBOX_KEY = APP_STORAGE_PREFIX + "last-active-mailbox";
export const SERVICE_MESSAGE_DISMISSED_KEY = APP_STORAGE_PREFIX + "service-message-dismissed";


// Enums
export enum PreferSendMode {
    SEND_AND_ARCHIVE = "send-and-archive",
    SEND = "send",
}
