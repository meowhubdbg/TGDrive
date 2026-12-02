# Google Drive

TGDrive can browse a Google Drive account live and import selected files or
folders into TGDrive. The connection is optional and generic: every installer
uses their own Google Cloud project and OAuth client. TGDrive does not ship a
shared Google client secret.

Access is read-only. TGDrive requests only this scope:

```text
https://www.googleapis.com/auth/drive.readonly
```

TGDrive never creates, edits, moves or deletes anything in Google Drive.
Browsing does not copy files. **Import to TGDrive** copies the selected file,
or a folder and its contents recursively, into the Telegram-backed TGDrive
folder shown on the Google Drive page. Follow the background job in
**Transfers**.

## Before you start

- TGDrive must be reachable at a public HTTPS address for Google sign-in.
  `http://localhost` and `http://127.0.0.1` also work for local testing.
- If TGDrive is behind a proxy or its public address differs from the address
  it sees, set `PUBLIC_URL` to the public origin, for example
  `https://drive.example.com`. The redirect URI shown in TGDrive is the exact
  value Google must contain.
- The Google account you connect does not have to be the account that owns the
  Google Cloud project, but an unverified/testing OAuth app can restrict who
  may connect. See [Unverified apps and test users](#unverified-apps-and-test-users).

## Create your Google OAuth client

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create
   or select a project.
2. Open **APIs & Services → Library**, find **Google Drive API**, and enable it
   for that project.
3. Open **APIs & Services → OAuth consent screen** and configure the app.
   Use an app name and support email you control. If Google asks for scopes,
   add only the read-only Drive scope shown above.
4. Open **APIs & Services → Credentials → Create credentials → OAuth client
   ID**.
5. Choose application type **Web application**.
6. In TGDrive, open **Management → Connections → Google Drive** and copy the
   **Authorized redirect URI** shown there. It has this form:

   ```text
   https://drive.example.com/api/v1/google-drive/callback
   ```

7. Add that exact value under **Authorized redirect URIs** in Google Cloud.
   The scheme, host, port and path must match exactly; a trailing slash or a
   different domain will fail.
8. Create the client and copy its client ID and client secret.

## Connect TGDrive

1. In TGDrive, open **Management → Connections → Google Drive**.
2. Paste your client ID and client secret, then choose **Save Changes**.
   The secret is stored only on the server in TGDrive's private MongoDB
   settings. It is not returned by the API or shown again. Leave the secret
   blank on later saves to keep the saved secret for the same client ID.
3. Choose **Connect Google Drive** and complete Google sign-in and consent.
4. Google returns to TGDrive. The Connections page shows the connected
   account name or email, and the **Google Drive** page in the main navigation
   lists the account's folders and files.

Changing the client ID or secret disconnects the previous account and makes a
best-effort attempt to revoke its token. **Disconnect** revokes the saved token
when Google accepts the revocation request and removes the tokens while
keeping the OAuth client credentials. **Remove credentials** also deletes the
saved client ID and secret.

If TGDrive restarts while Google sign-in is in progress, start the connection
again. The short-lived sign-in state is kept only in memory.

## Browse, download and import

- Open **Google Drive** in the main navigation. Folder navigation and
  **Load more** read live data from Google; nothing is copied by browsing.
  Use **Open** on a folder to see the files inside it.
- **Open** on an image or video previews it directly in TGDrive through the
  server, without importing it first. Video playback supports seeking when
  Google returns byte ranges; formats the browser cannot decode can still be
  downloaded or imported.
- **Download** streams a file through the TGDrive server to your browser.
  Folders cannot be downloaded directly; import the folder instead.
- **Import to TGDrive** starts a background transfer. The destination is the
  TGDrive folder you were last browsing, shown at the top of the Google Drive
  page; opening Google Drive directly uses **My Files**.
- Folder imports preserve nested structure and reuse an existing TGDrive
  folder with the same name in the destination. Files are staged and uploaded
  one at a time through the normal TGDrive upload pipeline, so the usual
  upload-size, staging-budget and free-disk limits apply.
- A folder import can contain at most 10,000 items and 64 levels of nesting.
  Unsupported items, broken shortcuts, empty files and files above the upload
  limit are skipped or fail individually; Transfers shows imported, skipped
  and failed counts. Retrying or resuming the same import job skips
  destinations that job already completed.
- Shortcuts are followed to their target when Google exposes it. Shortcut
  cycles are skipped.

Google-native files are exported because Telegram cannot store them in their
native Google format:

| Google type | Imported/downloaded as |
| --- | --- |
| Google Docs | `.docx` |
| Google Sheets | `.xlsx` |
| Google Slides | `.pptx` |
| Google Drawings | `.png` |

Other Google-native types, such as Forms, cannot be downloaded or imported
through this integration and are reported as unsupported.

## Unverified apps and test users

A new OAuth app is normally unverified and may start in testing mode. While it
is in testing, only Google accounts listed as test users on the OAuth consent
screen can connect, and Google may show an unverified-app warning. Add the
account you plan to connect as a test user before signing in.

Publishing the app or completing Google verification is the installer's
responsibility. TGDrive cannot verify another installer's Google Cloud
project, and a shared client secret must never be embedded in open-source
code or published with a fork.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `redirect_uri_mismatch` from Google | Compare the redirect URI in Google Cloud with the exact value shown in TGDrive Connections, including `PUBLIC_URL`, scheme, host, port and path. |
| Access blocked or app not verified | Add the connecting Google account as a test user, or publish/verify the OAuth app in Google Cloud. |
| Google Drive API has not been used or is disabled | Enable **Google Drive API** in the same Google Cloud project as the OAuth client. |
| Sign-in returns but TGDrive says it did not complete | Start again from Connections. The state expires after 10 minutes and is lost on TGDrive restart. |
| Access expired or revoked | Reconnect from Connections. This can happen after revoking TGDrive in Google account permissions or changing the OAuth client. |
| Import reports skipped or failed items | Open Transfers for counts. Common causes are unsupported Google-native types, empty files, the TGDrive upload limit, staging budget or free-disk reserve. |

The owner API is documented in [Reference](reference.md#google-drive).
