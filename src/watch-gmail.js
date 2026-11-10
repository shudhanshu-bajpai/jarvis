import "dotenv/config";
import { google } from "googleapis";
import { pathToFileURL } from "node:url";
import { loadSavedClient } from "./gmail.js";
import { saveGmailHistoryCursor } from "./gmail-events.js";

export async function startGmailWatch(topicName = process.env.GMAIL_PUBSUB_TOPIC) {
  if (!topicName) {
    throw new Error(
      "Missing GMAIL_PUBSUB_TOPIC. Set it to the full Pub/Sub topic name, for example projects/PROJECT_ID/topics/TOPIC_ID."
    );
  }

  const auth = await loadSavedClient();
  if (!auth) {
    throw new Error("Gmail is not connected. Start the app and connect your Google account first.");
  }

  const gmail = google.gmail({ version: "v1", auth });
  const response = await gmail.users.watch({
    userId: "me",
    requestBody: { topicName },
  });

  await saveGmailHistoryCursor(response.data.historyId);
  return response.data;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const watch = await startGmailWatch();
    console.log("Gmail watch enabled.", {
      historyId: watch.historyId,
      expiration: watch.expiration ? new Date(Number(watch.expiration)).toISOString() : undefined,
    });
  } catch (error) {
    console.error("Could not enable Gmail watch:", error.message);
    process.exitCode = 1;
  }
}
