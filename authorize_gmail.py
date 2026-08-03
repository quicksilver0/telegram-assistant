"""One-time Gmail OAuth authorisation, including a headless-server flow."""
import os
from pathlib import Path

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

load_dotenv()
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
token = Path(os.getenv("GOOGLE_TOKEN_FILE", "token.json"))
secret = os.getenv("GOOGLE_CLIENT_SECRET_FILE", "credentials.json")

creds = Credentials.from_authorized_user_file(token, SCOPES) if token.exists() else None
if creds and creds.valid:
    print(f"Token already valid: {token}")
elif creds and creds.expired and creds.refresh_token:
    creds.refresh(Request())
    token.write_text(creds.to_json(), encoding="utf-8")
    print(f"Token refreshed: {token}")
else:
    port = int(os.getenv("GOOGLE_OAUTH_PORT", "8080"))
    flow = InstalledAppFlow.from_client_secrets_file(secret, SCOPES)
    # open_browser=False prints the URL; useful on a server without a GUI.
    creds = flow.run_local_server(host="127.0.0.1", port=port, open_browser=False)
    token.write_text(creds.to_json(), encoding="utf-8")
    print(f"Token created: {token}")
