"""Authorize Google Sheets for the designated test account using a desktop client."""

import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from telegram_bot_final import SHEETS_SCOPES

TOKEN_FILE = Path("staging-oauth-token.json")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("client", type=Path, help="Downloaded Desktop OAuth client JSON")
    args = parser.parse_args()
    if TOKEN_FILE.exists():
        raise SystemExit("staging-oauth-token.json already exists. Move it to a secure location before reauthorizing.")
    try:
        flow = InstalledAppFlow.from_client_secrets_file(
            args.client, scopes=SHEETS_SCOPES, autogenerate_code_verifier=True,
        )
        if flow.client_type != "installed":
            raise SystemExit("Select a Desktop app OAuth client in Google Cloud.")
        print("In the browser, authorize with the dedicated Google test account.")
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, timeout_seconds=180,
            authorization_prompt_message=None, prompt="consent",
        )
        if not credentials.refresh_token:
            raise SystemExit("Google did not return a refresh token. Authorize with the test account again.")
        with TOKEN_FILE.open("x", encoding="utf-8") as output:
            output.write(credentials.to_json(strip=["token"]))
    except Exception as error:
        raise SystemExit(f"Google OAuth failed ({type(error).__name__}).") from None
    print("Created staging-oauth-token.json. Keep it private.")


if __name__ == "__main__":
    main()
