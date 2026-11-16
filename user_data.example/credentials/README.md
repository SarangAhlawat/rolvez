# Google Cloud Credentials (`user_data/credentials/`)

Place your private Google Cloud JSON files inside `user_data/credentials/` (git-ignored):

1. `google_service_account.json` — Created in Google Cloud Console -> IAM & Admin -> Service Accounts -> Keys (used by `GOOGLE_SERVICE_ACCOUNT_FILE` for Google Sheets sync). Share your target Google Sheet as **Editor** with its `client_email`.
2. `gmail_oauth_client.json` — Created in Google Cloud Console -> Google Auth Platform / Credentials -> OAuth 2.0 Client ID (**Desktop app**, used by `GMAIL_OAUTH_CREDENTIALS_FILE`).
3. `gmail_token.json` — Auto-generated inside `user_data/credentials/` when you run `.venv/bin/job-agent auth-gmail`.

See `google_service_account.example.json` and `gmail_oauth_client.example.json` in this directory for expected file shapes.
