import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from google_auth_oauthlib.flow import InstalledAppFlow

from .gmail_sync import gmail_token_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Connect a Gmail account for read-only sync.")
    parser.add_argument("client_file", type=Path, help="Path to the Google OAuth Desktop app client JSON")
    args = parser.parse_args()

    with args.client_file.open(encoding="utf-8") as client_file:
        client_config = json.load(client_file)
    if "installed" not in client_config:
        parser.error("Download the JSON for a Desktop app OAuth client from Google Cloud.")

    flow = InstalledAppFlow.from_client_config(
        client_config,
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        autogenerate_code_verifier=True,
    )
    credentials = flow.run_local_server(host="127.0.0.1", port=0, prompt="consent")
    if not credentials.refresh_token:
        raise SystemExit("Google did not return a refresh token. Sign in again and grant Gmail access.")

    token_path = gmail_token_path()
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=token_path.parent, delete=False) as token_file:
        temporary_path = token_file.name
        try:
            token_file.write(credentials.to_json())
            token_file.close()
            os.replace(temporary_path, token_path)
        finally:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
    print("Gmail connected. Restart FastAPI to start syncing.")


if __name__ == "__main__":
    main()
