# TGDrive

**Your Telegram files, organized like a cloud drive.**
Run TGDrive on your computer or server to upload files and folders, stream media,
read documents and share links from your browser. Files live in your private
Telegram channel; TGDrive adds the file browser and handles large-file splitting.

**[Try the demo](#try-the-public-demo)** · **[Set up TGDrive](docs/setup.md)** · **[Explore screenshots and videos](docs/showcase.md)** · **[README בעברית](README.he.md)**

[![TGDrive file browser with a current sample collection](docs/assets/drive-overview.jpg)](docs/showcase.md)

## Features

- **[Upload and resume](docs/usage.md#upload-files-or-folders).** Upload files or folders, keep their structure and resume interrupted device uploads by reselecting the originals. Large files split automatically.
- **[Import torrents and magnet links](docs/usage.md#import-a-torrent-or-magnet-link).** Bring in whole torrent folders with their nested structure. Direct file URLs and your configured Telegram upload bot are supported too.
- **[Manage Google Drive](docs/google-drive.md).** Connect your own Google account with full Drive access, manage and share it live with the same file manager, and import files or folders into TGDrive on demand.
- **[Import MediaFire and MEGA links](docs/usage.md#import-from-a-url).** Paste a public file or folder link in **Upload from URL**, see its name, size and type first, and let the server download, decrypt (MEGA) and upload it to Telegram as a background job. If the provider quota runs out, the import waits and resumes automatically instead of failing.
- **[Create ZIPs and extract archives](docs/usage.md#create-zips-and-extract-archives).** Bundle files/folders into a ZIP, or unpack ZIP, 7z, RAR, TAR and compressed files. Follow background jobs in Transfers.
- **[Watch where you left off](docs/usage.md#open-preview-and-download).** Stream supported video and audio. For videos, choose **Continue** from a position saved in this browser; use track/subtitle menus, chapters and seek previews when available.
- **Read and browse.** Open photos, PDFs, text, EPUB ebooks and CBZ/CBR comics. Search, star favorites, manage folders and restore from Trash.
- **Share and embed.** Create read-only file or folder links with expiry and revocation, or embed a viewer in your website.
- **Prepare and monitor.** Preload files for later access; follow transfers, history and server activity.
- **[One file for recovery](docs/backup-recovery.md).** Save an encrypted recovery file and its separate key. Restore the database using surviving Telegram files, or rebuild a lost channel from an optional independent copy.

TGDrive has no fixed total-storage quota. File-size limits, server resources and
Telegram availability still apply. [Learn the essentials →](docs/new-user-guide.md)

## Try the public demo

**[Open the live demo](https://tgdrive.nexgenbots.us/)** · **Password:** `password12345`

Explore **Demo Files**, or upload a disposable sample to **My Files**.
**The demo is shared:** other visitors can change or delete unprotected files.
Use only non-private samples. [Demo guide →](docs/usage.md#try-the-public-demo)

## See it in action

**[Watch the 62-second feature tour](docs/assets/current-features.mp4)** — torrent
imports, ZIP jobs, extraction, video Continue, player settings and the recovery form.

| Watch the tour | Your drive on mobile |
| :---: | :---: |
| [<img src="docs/assets/video-continue.jpg" alt="Video Continue in the current player; open the feature tour" width="560">](docs/assets/current-features.mp4) | <img src="docs/assets/mobile-drive.jpg" alt="Current TGDrive file browser in an emulated phone viewport" width="240"> |

Captured **28 October 2026**. The silent tour uses edited cuts; its recovery
screen is a local demo. The phone viewport is emulated.
[Gallery and video chapters](docs/showcase.md) · [Capture notes](docs/assets/README.md)

## Google Drive

TGDrive includes a live Google Drive file manager in the same design as its
Telegram files: browse folders, search, sort, preview, download, rename, move,
copy, create folders, upload files and folders, star, trash, restore,
permanently delete, share in the regular link format, and import into TGDrive.
Browsing and sharing do not copy anything; only **Import to TGDrive** copies
into the Telegram-backed drive.

The connection is optional and generic: every installer uses their own Google
Cloud project and OAuth client. TGDrive does not ship a shared Google client
secret.

> **Warning: new connections request full Drive access**
> (`https://www.googleapis.com/auth/drive`). That lets TGDrive create, edit,
> move, trash and permanently delete files in the connected account when you
> use those actions. Anyone who can sign in to TGDrive as the owner can use
> them. Connect only an account and OAuth client you control.

An older read-only connection keeps working for browsing, preview, download,
import and sharing. Actions that change Google Drive ask you to reconnect and
approve full access first.

### Connect Google Drive

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create
   or select a project.
2. Open **APIs & Services → Library**, find **Google Drive API**, and enable it
   in that project. Do not enable Drive Labels API; it is a different service.
3. Open **APIs & Services → OAuth consent screen** and configure the app. If
   Google asks for scopes, add the full Drive scope shown above. While the app
   is in testing, add the Google account you will connect as a test user.
4. Open **APIs & Services → Credentials → Create credentials → OAuth client
   ID** and choose application type **Web application**.
5. In TGDrive, open **Management → Connections → Google Drive** and copy the
   **Authorized redirect URI** shown there. It has this form:

   ```text
   https://drive.example.com/api/v1/google-drive/callback
   ```

6. Add that exact value under **Authorized redirect URIs** in Google Cloud.
   The scheme, host, port and path must match exactly.
7. Create the client and copy its client ID and client secret. The full secret
   is usually shown only once; never publish it in a fork.
8. Back in TGDrive, paste the client ID and client secret, choose **Save
   Changes**, then **Connect Google Drive** and approve access.

TGDrive must be reachable at a public HTTPS address for Google sign-in;
`http://localhost` and `http://127.0.0.1` also work for local testing. If the
public address differs from the address the server sees, set `PUBLIC_URL` to
the public origin.

Sharing a Google file or folder uses the same dialog and link formats as a
regular TGDrive share, with the Google item ID in place of the TGDrive node ID.
It does not change Google permissions or make the item public in Google;
recipients read through your TGDrive server until the link expires or is
revoked. Google links are managed together with TGDrive links in **Shared
Links**.

Full guide, limits and troubleshooting: [docs/google-drive.md](docs/google-drive.md).
Hebrew README: [README.he.md](README.he.md).

## Make it yours

TGDrive is free and open source, with every feature included. You provide a
Telegram channel, bot and MongoDB database. Hosting and database resources may
have their own costs.

| Where to run it | Get started |
| --- | --- |
| Your computer | [Local setup](docs/setup.md) for use while your computer is on |
| Your own server | [Server deployment](docs/setup.md#hosting-beyond-your-machine) for access while your laptop is off |

Keep TGDrive running for website access, share links and background work.
Keep separate copies of important files: TGDrive does not add end-to-end
encryption or guarantee permanent storage. [Privacy and backup basics](docs/new-user-guide.md).

## Find your guide

| What you want to do | Where to go |
| --- | --- |
| Understand how your drive works | [TGDrive basics](docs/new-user-guide.md) |
| Upload, organize, preview and share | [User guide](docs/usage.md) |
| Back up your drive or recover after a failure | [Backup & recovery](docs/backup-recovery.md) |
| Change settings, maintain the app or fix a problem | [Configuration](docs/configuration.md) · [Operations](docs/operations.md) |
| Find technical details or contributor resources | [Documentation home](docs/README.md) |

## Updates and support

Follow the [updates channel](https://t.me/TechZBots) for announcements, or join the
[support group](https://t.me/TechZBots_Support) for help with self-hosting, setup
and discussion.

## Contribute

[Report a bug or request a feature](https://github.com/TechShreyash/TGDrive/issues),
or use the [development guide](docs/development.md) and [contributor guidance](AGENTS.md).
Include your version and reproduction steps; remove credentials and private links.

[MIT License](LICENSE)
