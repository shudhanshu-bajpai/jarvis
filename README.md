# Jarvis — Gmail and Google Drive

Jarvis reads Gmail (`gmail.readonly`) and manages existing Google Drive files and folders (`drive`) through the official Google APIs.

## 1. Google Cloud setup

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create a project (or pick an existing one).
3. Enable **Gmail API** and **Google Drive API**.
4. Configure the OAuth consent screen (External is fine for your own account).
5. Add yourself as a test user.
6. Create OAuth credentials: **Web application**.
7. Add authorized redirect URI: `http://localhost:3000/auth/google/callback`.
8. Copy the client ID and client secret.

## 2. Run locally

```bash
cd jarvis
cp .env.example .env
```

Fill in `.env`:

```
PORT=3000
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
GOOGLE_REDIRECT_URI=http://localhost:3000/auth/google/callback
GEMINI_API_KEY=...
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE
```

```bash
npm install
npm start
```

## PostgreSQL

`src/db.js` exports `connectDatabase()` to test the configured connection, `query(text, values)` for parameterized queries, and `closeDatabase()` to close the connection pool. The server verifies the database connection before listening and exits with an explicit error if it cannot connect:

```js
import { connectDatabase, query } from "./db.js";

await connectDatabase();
const result = await query("SELECT $1::text AS message", ["Connected"]);
```

Set `DATABASE_URL` in `.env` to your PostgreSQL connection URL. The pool is created on first use, and the server connects automatically during startup.

## FastAPI service

The FastAPI service lives in `server/`. It reads configuration from environment variables, the project-root `.env`, and `server/.env`, in that order of precedence. It connects to PostgreSQL before serving requests, creates the Gmail webhook event table if needed, and closes the pool on shutdown.

```bash
cd server
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
fastapi dev app/main.py
```

Visit http://127.0.0.1:8000/docs for the API docs or http://127.0.0.1:8000/health to check the database connection.

Open http://localhost:3000, click **Connect / reconnect Google**, and approve Gmail read access and Drive access. Existing Gmail users must reconnect once: enabling Drive API does not add permissions to the saved token.

Then ask:

- `read my emails`
- `unread mail`
- `latest email`
- `emails from someone@gmail.com`

## Google Drive

Use the Drive panel to browse My Drive and folders, search file names across Drive, and load additional pages. You can create folders, upload files up to 10 MB, rename files/folders, move them by destination folder ID (`root` means My Drive), move them to trash, and restore them from Trash. **Open in Google** opens the original file for viewing or editing.

Uploads and new folders go into the currently browsed folder; from search or Trash they go into My Drive. File operations follow your Google account permissions. Permanent deletion and sharing management are not exposed.

Commands: `drive files`, `show my drive`, or `search drive budget`. Gmail commands continue to work.

Use the **Chat with Jarvis** panel to have a conversation powered by Gemini. Chat history is kept in the current page and sent to Gemini through the local server; the API key remains in `.env` and is never sent to the browser. The chat is separate from Gmail and Drive commands.

The full `https://www.googleapis.com/auth/drive` scope is required to manage your existing files. Google may require adding this scope to the OAuth consent screen's Data Access configuration. Keep your account listed as a test user while the OAuth app is in testing.

API routes:
- `POST /integrations/webhook/gmail-events` accepts Pub/Sub push notifications and stores each message in PostgreSQL's `gmail_pubsub_events` table. Duplicate Pub/Sub message IDs are acknowledged without creating duplicate rows. Configure the push subscription to send an OIDC token for the expected audience and service account, then set `GMAIL_PUBSUB_AUDIENCE` and `GMAIL_PUBSUB_SERVICE_ACCOUNT` in the project-root `.env`. Gmail must also be configured to publish mailbox changes to the subscription's topic; publishing a test message in Pub/Sub only tests delivery, it does not create a Gmail event.
- Set `GMAIL_PUBSUB_TOPIC` to the full topic name (for example, `projects/PROJECT_ID/topics/TOPIC_ID`) and run `npm run watch:gmail` to enable Gmail mailbox notifications for the connected account and save the history cursor. Run it once after installing this update, then renew the watch regularly; watches expire after at most seven days. Grant Gmail's service agent permission to publish to the topic. The command prints the expiration returned by Gmail.
- `GET /api/drive/files?search=budget&parent=FOLDER_ID&trash=false&pageToken=...`
- `POST /api/drive/files` with `{ "name": "Projects", "folder": true, "parent": "root" }`, or `{ "name": "file.txt", "content": "BASE64", "mimeType": "text/plain", "parent": "root" }`
- `PATCH /api/drive/files/:id` with `name`, `parent`, or boolean `trashed`.

Run `npm test` for isolated Drive service tests (no live files are changed). API reference: [Google Drive file updates](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/update).
