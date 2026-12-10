import { CapacitorCookies } from "@capacitor/core";

import { APP_STORAGE_PREFIX } from "@/features/config/constants";

import { isNativePlatform } from "./platform";

const API_ORIGIN_KEY = `${APP_STORAGE_PREFIX}api-origin`;

const MESSAGES_CONFIG_KEY = "MAX_RECIPIENTS_PER_MESSAGE";

const PROBE_TIMEOUT_MS = 8000;

export const isAskingMailDomain = (): boolean =>
  isNativePlatform() &&
  ["True", "true"].includes(import.meta.env.MOBILE_ASK_MAIL_DOMAIN ?? "");

export const getChosenApiOrigin = (): string | null =>
  isAskingMailDomain() ? localStorage.getItem(API_ORIGIN_KEY) : null;

export const candidateOrigins = (input: string): string[] => {
  const value = input.trim().toLowerCase();
  if (/^https?:\/\//.test(value)) {
    try {
      return [new URL(value).origin];
    } catch {
      return [];
    }
  }
  const domain = value.slice(value.lastIndexOf("@") + 1).split("/")[0];
  if (!domain.includes(".")) {
    return [];
  }
  return domain.startsWith("mail.")
    ? [`https://${domain}`]
    : [`https://mail.${domain}`, `https://${domain}`];
};

const servesMessages = async (origin: string): Promise<boolean> => {
  const timeout = new Promise<never>((_, reject) => {
    setTimeout(() => reject(new Error("Mail domain probe timed out.")), PROBE_TIMEOUT_MS);
  });
  try {
    const response = await Promise.race([fetch(`${origin}/api/v1.0/config/`), timeout]);
    if (!response.ok) {
      return false;
    }
    const config = (await response.json()) as Record<string, unknown>;
    return MESSAGES_CONFIG_KEY in config;
  } catch {
    return false;
  }
};

export const findApiOrigin = async (input: string): Promise<string | null> => {
  for (const origin of candidateOrigins(input)) {
    if (await servesMessages(origin)) {
      return origin;
    }
  }
  return null;
};

export const chooseApiOrigin = (origin: string): void => {
  localStorage.setItem(API_ORIGIN_KEY, origin);
};

const LOGIN_HINT_KEY = `${APP_STORAGE_PREFIX}login-hint`;

export const rememberLoginHint = (input: string): void => {
  const value = input.trim();
  if (value.includes("@")) {
    sessionStorage.setItem(LOGIN_HINT_KEY, value);
  }
};

export const consumeLoginHint = (): string | null => {
  const value = sessionStorage.getItem(LOGIN_HINT_KEY);
  sessionStorage.removeItem(LOGIN_HINT_KEY);
  return value;
};

export const forgetApiOrigin = async (): Promise<void> => {
  Object.keys(localStorage)
    .filter((key) => key.startsWith(APP_STORAGE_PREFIX))
    .forEach((key) => localStorage.removeItem(key));
  await CapacitorCookies.clearAllCookies();
  window.location.reload();
};
