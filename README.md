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

### Deploy the FastAPI service to Vercel

Import the repository in Vercel. Set **Root Directory** to `server` and **Framework Preset** to **FastAPI**. Vercel installs `server/requirements.txt` and loads the app through `app/server.py`. See [FastAPI on Vercel](https://vercel.com/docs/frameworks/backend/fastapi).

Set these in the Vercel project's **Production Environment Variables** before deploying:

- `DATABASE_URL` is a hosted PostgreSQL connection URL that Vercel can reach. The database role must be able to create the Jarvis tables on first startup and read and write them afterward.
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GMAIL_REFRESH_TOKEN` are the OAuth client ID, client secret, and refresh token from the same Gmail authorization. For credentials obtained with `app.gmail_auth`, the repo-root `token.json` contains the corresponding `client_id`, `client_secret`, and `refresh_token` fields. Enter the values in Vercel's environment settings.
- `GMAIL_PUBSUB_SERVICE_ACCOUNT` is the push subscription's authenticated service account email. `GMAIL_PUBSUB_AUDIENCE` matches the subscription's explicit audience or, when that field is blank, its full HTTPS endpoint URL.
- `GMAIL_SYNC_TOKEN` enables the optional manual sync endpoint.

For Supabase, copy the **Transaction pooler** URI from **Connect**. It uses a `*.pooler.supabase.com` hostname and port `6543`. Use the URL-encoded database password and add `sslmode=require` to the URI. Jarvis limits each function instance to one client connection and disables prepared statements for this endpoint. See [Supabase connection options](https://supabase.com/docs/guides/database/connecting-to-postgres).

After deployment, check `/health`. Point the authenticated Pub/Sub push subscription at `https://YOUR-VERCEL-DOMAIN/integrations/webhook/gmail-events` and use that same URL as the audience if Pub/Sub uses the default. The webhook must be reachable by Google. From your local `server` directory, run `python -m app.gmail_watch` with `DATABASE_URL` set to the same hosted database and `GMAIL_PUBSUB_TOPIC` set to your topic. That command initializes the cloud database checkpoint and registers or renews the Gmail watch.

### Save incoming Gmail messages

Set `DATABASE_URL` in `server/.env`. In the Google Cloud project with Gmail API enabled, download the JSON for a [Desktop app OAuth client](https://developers.google.com/workspace/gmail/api/quickstart/python). From `server`, with the virtual environment activated, connect the Gmail account:

```bash
pip install -r requirements.txt
python -m app.gmail_auth /absolute/path/to/client_secret.json
fastapi dev app/main.py
```

The sign-in command requests read-only access and saves credentials in the repo-root `token.json`. Set `GMAIL_TOKEN_FILE` to an absolute path to use a different token file. Older token files lacking OAuth client fields use `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from the environment.

For automatic saving, configure an authenticated Pub/Sub push subscription targeting your server's publicly reachable HTTPS endpoint at `/integrations/webhook/gmail-events`. Grant `gmail-api-push@system.gserviceaccount.com` publisher access to the topic. Set `GMAIL_PUBSUB_TOPIC` to the topic's full resource name, `GMAIL_PUBSUB_AUDIENCE` to the push token audience, and `GMAIL_PUBSUB_SERVICE_ACCOUNT` to the push service account email in `server/.env`. See [Google's Gmail push guide](https://developers.google.com/workspace/gmail/api/guides/push).

From `server` with the virtual environment activated, run `python -m app.gmail_watch` to initialize the mailbox checkpoint and register the watch. Run the same command daily to renew it. After setup, each authenticated Gmail notification triggers a sync and newly received messages are saved in PostgreSQL's `gmail_messages` table. Each row contains the sender, subject, received time, and the Gmail response containing the message body and attachment references.

For manual catch-up, set `GMAIL_SYNC_TOKEN` to a private random value in `server/.env`, restart FastAPI, and use **Authorize** in the API docs before executing `POST /integrations/gmail/sync`. The response includes the number of new rows in `messages_saved`.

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
- `POST /integrations/webhook/gmail-events` records authenticated Pub/Sub notifications in `gmail_pubsub_events` and syncs new Gmail messages into `gmail_messages`.
- `GET /api/drive/files?search=budget&parent=FOLDER_ID&trash=false&pageToken=...`
- `POST /api/drive/files` with `{ "name": "Projects", "folder": true, "parent": "root" }`, or `{ "name": "file.txt", "content": "BASE64", "mimeType": "text/plain", "parent": "root" }`
- `PATCH /api/drive/files/:id` with `name`, `parent`, or boolean `trashed`.

Run `npm test` for isolated Drive service tests (no live files are changed). API reference: [Google Drive file updates](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/update).
