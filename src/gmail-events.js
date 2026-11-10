import { google } from "googleapis";
import fs from "node:fs/promises";
import path from "node:path";
import { getEmail, loadSavedClient, listEmails } from "./gmail.js";

const STATE_PATH = path.resolve("gmail-watch-state.json");

export async function saveGmailHistoryCursor(historyId) {
  if (!historyId) throw new Error("Gmail did not return a history ID for the watch.");
  await fs.writeFile(STATE_PATH, JSON.stringify({ historyId }), "utf8");
}

async function loadGmailHistoryCursor() {
  try {
    const raw = await fs.readFile(STATE_PATH, "utf8");
    const state = JSON.parse(raw);
    return typeof state.historyId === "string" ? state.historyId : null;
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  }
}

async function getRecentInboxEmails() {
  const summaries = await listEmails({ maxResults: 10, query: "in:inbox" });
  return Promise.all(summaries.map((email) => getEmail(email.id)));
}

export async function fetchGmailNotificationEmails(historyId) {
  if (!historyId) throw new Error("Gmail notification did not include a history ID.");

  const auth = await loadSavedClient();
  if (!auth) throw new Error("Gmail is not connected. Reconnect Google and enable the Gmail watch.");

  const gmail = google.gmail({ version: "v1", auth });
  const startHistoryId = await loadGmailHistoryCursor();

  if (!startHistoryId) {
    const emails = await getRecentInboxEmails();
    await saveGmailHistoryCursor(historyId);
    return emails;
  }

  let pageToken;
  let latestHistoryId = historyId;
  const messageIds = new Set();
  try {
    do {
      const { data } = await gmail.users.history.list({
        userId: "me",
        startHistoryId,
        historyTypes: ["messageAdded"],
        pageToken,
      });
      latestHistoryId = data.historyId || latestHistoryId;
      for (const history of data.history || []) {
        for (const added of history.messagesAdded || []) {
          if (added.message?.id) messageIds.add(added.message.id);
        }
      }
      pageToken = data.nextPageToken;
    } while (pageToken);
  } catch (error) {
    if (error.code !== 404 && error.response?.status !== 404) throw error;
    const emails = await getRecentInboxEmails();
    await saveGmailHistoryCursor(historyId);
    return emails;
  }

  const emails = await Promise.all([...messageIds].map((id) => getEmail(id)));
  await saveGmailHistoryCursor(latestHistoryId);
  return emails;
}
