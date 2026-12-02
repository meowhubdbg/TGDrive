# Google Drive

TGDrive includes a live Google Drive file manager. Browse, preview, download,
organize, upload and share files from a connected Google account, or import
selected files and folders into TGDrive. Browsing and sharing do not copy
anything; **Import to TGDrive** copies into the Telegram-backed drive.

The connection is optional and generic: every installer uses their own Google
Cloud project and OAuth client. TGDrive does not ship a shared Google client
secret, and the connected account does not have to own the Cloud project.

> **Warning: new connections request full Drive access**
> (`https://www.googleapis.com/auth/drive`). That lets TGDrive create, edit,
> move, trash and permanently delete files in the connected account when you
> use those actions. Anyone who can sign in to TGDrive as the owner can use
> them. Connect only an account and OAuth client you control, and protect the
> TGDrive owner password accordingly.

An older connection that granted only
`https://www.googleapis.com/auth/drive.readonly` keeps working for browsing,
preview, download, import and sharing. Actions that change Google Drive ask
you to reconnect and approve full access first.

Sharing a Google item does not change its Google permissions or make it
public in Google. Recipients read it through your TGDrive server, using your
connection, until the link expires or is revoked. See
[Share Google Drive items](#share-google-drive-items).

## Before you start

- TGDrive must be reachable at a public HTTPS address for Google sign-in.
  `http://localhost` and `http://127.0.0.1` also work for local testing.
- If TGDrive is behind a proxy or its public address differs from the address
  it sees, set `PUBLIC_URL` to the public origin, for example
  `https://drive.example.com`. The redirect URI shown in TGDrive is the exact
  value Google must contain.
- An unverified or testing OAuth app can restrict who may connect. See
  [Unverified apps and test users](#unverified-apps-and-test-users).

## Create your Google OAuth client

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create
   or select a project.
2. Open **APIs & Services → Library**, find **Google Drive API**, and enable it
   for that project.
3. Open **APIs & Services → OAuth consent screen** and configure the app.
   Use an app name and support email you control. If Google asks for scopes,
   add the full Drive scope shown in the warning above.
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
3. Choose **Connect Google Drive**, read Google's consent screen, and approve
   full Drive access only if you intend to manage files from TGDrive.
4. Google returns to TGDrive. The Connections page shows the connected
   account name or email, and the **Google Drive** page in the main navigation
   lists the account's folders and files.

Changing the client ID or secret disconnects the previous account and makes a
best-effort attempt to revoke its token. **Disconnect** revokes the saved token
when Google accepts the revocation request and removes the tokens while
keeping the OAuth client credentials. **Remove credentials** also deletes the
saved client ID and secret. Disconnecting breaks existing Google share links;
see [what breaks a link](#what-breaks-a-link).

If TGDrive restarts while Google sign-in is in progress, start the connection
again. The short-lived sign-in state is kept only in memory.

## Manage files

Open **Google Drive** in the main navigation. Everything reads live data from
Google; nothing is copied by browsing.

- Open folders, search by name, sort the view, and switch to **Starred** or
  **Trash**. Search matches names, not document contents, and searches beyond
  the current folder; in Starred and Trash it searches that view.
- Preview supported media, PDF, text and books in the regular TGDrive preview,
  or **Download** a file through the TGDrive server. Folders cannot be
  downloaded directly; share or import the folder instead.
- Create folders; rename, move, copy, star, trash and restore items; and use
  multi-select for bulk actions. Copying a folder copies its contents
  recursively. Bulk actions apply item by item, so after an error, refresh to
  see which items already changed.
- Upload files and folders into the current Google folder. **Keep the browser
  open until each upload finishes.** Google uploads stream through the server
  with no server queue or resume: closing the tab or losing the connection
  interrupts that file, and it must be uploaded again. Files that already
  finished stay in Google Drive.
- **Delete permanently** is available only for items already in Trash and
  asks for confirmation. It deletes the item in Google Drive and cannot be
  undone from TGDrive. It does not delete copies previously imported into
  TGDrive or Telegram.

Name conflicts depend on the action. Moving offers **keep both** (the moved
item gets a numbered name) or **skip**. Copying and uploading keep both
automatically with a numbered name. Moving, copying or uploading an item into a publicly shared folder, or
restoring it into one, asks for confirmation because the item becomes
reachable through that folder's links.

Shortcuts behave in two ways. Rename, move, trash, restore, star and
permanent delete act on the shortcut itself. Preview, download, share, copy and import follow the shortcut
to its target. A broken shortcut or shortcut cycle cannot be followed.

Items shared with the connected account keep Google's permissions. If Google
does not allow editing, moving, copying, downloading or deleting an item,
TGDrive refuses that action even with full Drive access.

### Google-native files

Google-native files are exported because they have no ordinary file bytes to
download or store in Telegram:

| Google type | Downloaded/imported as | Preview |
| --- | --- | --- |
| Google Docs | `.docx` | Text |
| Google Sheets | `.xlsx` | Text (CSV) |
| Google Slides | `.pptx` | Text |
| Google Drawings | `.png` | Image |

Other Google-native types, such as Forms, cannot be downloaded, shared as a
file or imported through this integration. They can still appear inside a
shared folder, where they remain unavailable to recipients.

## Import to TGDrive

**Import to TGDrive** starts a background transfer and copies a file, or a
folder and its contents recursively, into the TGDrive folder you were last
browsing, shown at the top of the Google Drive page. Opening Google Drive
directly uses **My Files**. Follow the job in **Transfers**; you can close the
tab while it runs.

Folder imports preserve nested structure and reuse an existing TGDrive folder
with the same name in the destination. Files are staged and uploaded one at a
time through the normal TGDrive upload pipeline, so the usual upload-size,
staging-budget and free-disk limits apply. Unsupported items, broken
shortcuts, empty files and files above the upload limit are skipped or fail
individually; Transfers shows imported, skipped and failed counts. Retrying or
resuming the same import job skips destinations that job already completed.

## Share Google Drive items

Share a Google file or folder with the same dialog as a TGDrive item:
optional label, expiry of one, seven or 30 days, no expiry, or a custom
date/time. Each link is independent, and each item can have up to 100 links.
Link formats match regular shares, with the Google item ID in place of the
TGDrive node ID:

```text
File:   /file?path=/<google-id>&auth=<token>
Folder: /?path=/share_<google-id>&auth=<token>
Embed:  /embed?path=/<google-id>&auth=<token>
        /embed?path=/share_<google-id>&auth=<token>
```

**Anyone with the link can read its contents** without signing in. A file
link reaches only that file. A folder link reaches the folder and its
descendants, including content added later, nested folders, and shortcut
targets reachable through shortcuts inside it. It does not reach parents,
siblings or other parts of the account. Recipients get the regular preview
(media, PDF, text and books where supported), downloads with range and HEAD
support, and nested folder browsing. They cannot change anything.

**Copy Download Link** creates or reuses a separate link labelled
**Download link** and copies a `/file?...&download=1` URL; a newly created one
expires after one day.

Google links appear together with TGDrive links in **Shared Links**, with
**Active / Expired / All** filters and search. Edit a link's label or expiry,
copy it, copy its embed link, revoke it, or locate its source item in Google
Drive. A link whose URL TGDrive can no longer reconstruct is shown as
unavailable for copying; copies already handed out keep working until expiry
or revocation. Expiry and revocation are enforced on every request, including
during long downloads.

Moving or renaming a shared item does not break its link. Moving an item out
of a shared folder removes the access it inherited from that folder, while
its own explicit links keep working.

### What breaks a link

- Revoking the link, or letting it expire.
- Trashing or permanently deleting the item in TGDrive, which revokes links
  for the item and its subtree (for a shortcut, its target's links too).
  Restoring it afterwards does not revive them.
- Disconnecting Google Drive, removing the OAuth credentials, or revoking
  TGDrive's access in the Google account. The server can no longer read the
  item for recipients.
- Deleting the item in Google, or moving it to Google's trash outside
  TGDrive. The link stops working while the item is trashed or gone.

## Limits and differences from TGDrive files

- A folder view, search, Starred or Trash listing shows at most 10,000 items
  at once. Recursive copy and import handle at most 10,000 items and 64
  levels of nesting.
- Google content streams live from Google on every request. There is no
  Telegram-style preload, media cache, archive creation/extraction, torrent
  or URL import into Google Drive. Import an item into TGDrive first to use
  TGDrive features on the copy.
- Video and audio have one original source; there are no alternative quality
  versions. Thumbnails and posters appear only when Google supplies one.
- Downloads and public share traffic use your server's bandwidth, and Google
  rate limits or storage quota can refuse requests. Retry later when TGDrive
  reports rate limiting.

## Unverified apps and test users

A new OAuth app is normally unverified and may start in testing mode. While it
is in testing, only Google accounts listed as test users on the OAuth consent
screen can connect, and Google may show an unverified-app warning. Add the
account you plan to connect as a test user before signing in.

Publishing the app or completing Google verification is the installer's
responsibility, especially with the full Drive scope. TGDrive cannot verify
another installer's Google Cloud project, and a shared client secret must
never be embedded in open-source code or published with a fork.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `redirect_uri_mismatch` from Google | Compare the redirect URI in Google Cloud with the exact value shown in TGDrive Connections, including `PUBLIC_URL`, scheme, host, port and path. |
| Access blocked or app not verified | Add the connecting Google account as a test user, or publish/verify the OAuth app in Google Cloud. |
| Google Drive API has not been used or is disabled | Enable **Google Drive API** in the same Google Cloud project as the OAuth client. |
| Sign-in returns but TGDrive says it did not complete | Start again from Connections. The state expires after 10 minutes and is lost on TGDrive restart. |
| Changes ask you to reconnect | The connection still has the old read-only scope. Reconnect and approve full Drive access, or keep using it read-only. |
| Access expired or revoked | Reconnect from Connections. This can happen after revoking TGDrive in Google account permissions or changing the OAuth client. Share links stay broken until reconnected. |
| An action is refused for one item | The item may be shared with you without edit permission, or Google may not allow downloading or copying it. |
| A folder or search has too many items | Narrow the search or open a subfolder; listings stop at 10,000 items. |
| An upload stopped when the tab closed | Google uploads have no server queue or resume. Upload the interrupted file again with the browser open. |
| Import reports skipped or failed items | Open Transfers for counts. Common causes are unsupported Google-native types, empty files, the TGDrive upload limit, staging budget or free-disk reserve. |

The owner API is documented in [Reference](reference.md#google-drive).
