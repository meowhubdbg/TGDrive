import { ApiError, errorMessage, request } from "../../shared/api";
import { t } from "../../shared/i18n";
import type { Job } from "../../shared/types";

export interface GoogleDriveStatus {
    configured: boolean;
    connected: boolean;
    client_id: string;
    client_secret_configured: boolean;
    account_name: string;
    account_email: string;
    connected_at: number | null;
    redirect_uri: string;
    scope: string;
}

export interface GoogleDriveItem {
    id: string;
    name: string;
    mime_type: string;
    size: number | null;
    modified_time: string | null;
    is_folder: boolean;
    is_shortcut: boolean;
    target_id: string | null;
    target_mime_type: string | null;
    export_mime_type: string | null;
    export_name: string | null;
    downloadable: boolean;
    preview_kind: "image" | "video" | null;
    unsupported: boolean;
}

export interface GoogleDrivePage {
    folder_id: string;
    items: GoogleDriveItem[];
    next_page_token: string | null;
}

const ERROR_KEYS: Record<string, string> = {
    GOOGLE_DRIVE_NOT_CONFIGURED:
        "Save your Google OAuth client ID and secret first.",
    GOOGLE_DRIVE_NOT_CONNECTED: "Connect a Google Drive account first.",
    GOOGLE_DRIVE_CREDENTIALS_INVALID:
        "Enter a valid Google OAuth client ID and secret.",
    GOOGLE_DRIVE_REDIRECT_INVALID:
        "Google sign-in needs the public HTTPS address of this TGDrive. Set PUBLIC_URL and register the exact redirect URI shown here.",
    GOOGLE_DRIVE_STATE_INVALID:
        "The Google sign-in link expired or was not started by TGDrive. Start the connection again.",
    GOOGLE_DRIVE_OAUTH_FAILED:
        "Google did not accept the sign-in. Check the OAuth client and redirect URI, then start again.",
    GOOGLE_DRIVE_REFRESH_MISSING:
        "Google did not return offline access. Remove TGDrive from your Google account permissions and connect again.",
    GOOGLE_DRIVE_REAUTH_REQUIRED:
        "Google Drive access expired or was revoked. Connect the account again.",
    GOOGLE_DRIVE_INVALID_ID: "The Google Drive item identifier is invalid.",
    GOOGLE_DRIVE_INVALID_PAGE: "The Google Drive page token is invalid.",
    GOOGLE_DRIVE_NOT_FOUND: "That Google Drive item was not found.",
    GOOGLE_DRIVE_RATE_LIMITED:
        "Google Drive is rate limiting requests. Retry shortly.",
    GOOGLE_DRIVE_FORBIDDEN:
        "Google Drive refused access to that item or quota was exceeded.",
    GOOGLE_DRIVE_PROVIDER_ERROR:
        "Google Drive returned an error. Retry shortly.",
    GOOGLE_DRIVE_UNAVAILABLE:
        "Google Drive could not be reached. Check the server connection and retry.",
    GOOGLE_DRIVE_UNSUPPORTED:
        "That Google Drive item type cannot be downloaded or exported.",
    GOOGLE_DRIVE_FOLDER_DOWNLOAD:
        "Folders cannot be downloaded directly. Import the folder instead.",
    GOOGLE_DRIVE_FILE_TOO_LARGE: "That file exceeds the TGDrive upload limit.",
    GOOGLE_DRIVE_EMPTY_FILE:
        "That Google Drive file is empty and cannot be uploaded to Telegram.",
    GOOGLE_DRIVE_TOO_MANY_ITEMS:
        "That Google Drive folder has too many items to import at once.",
    GOOGLE_DRIVE_TOO_DEEP: "Folder nesting is too deep.",
    GOOGLE_DRIVE_SHORTCUT_CYCLE: "Shortcut cycle skipped.",
    GOOGLE_DRIVE_FOLDER_CREATE_FAILED:
        "A folder could not be created in TGDrive.",
    GOOGLE_DRIVE_UPLOAD_FAILED: "Upload to TGDrive failed.",
    GOOGLE_DRIVE_IMPORT_FAILED: "Google Drive import failed.",
    DEMO_MODE_READ_ONLY: "Google Drive is unavailable in the read-only demo.",
    DATABASE_UNAVAILABLE:
        "Google Drive settings are unavailable. Check MongoDB and retry.",
};

/** Translate by stable server code; never surface raw provider/server detail. */
export function googleDriveErrorMessage(error: unknown): string {
    if (error instanceof ApiError && error.code) {
        const key = ERROR_KEYS[error.code];
        if (key) return t(key);
        return t(
            "The Google Drive request could not be completed. Retry shortly.",
        );
    }
    return errorMessage(error);
}

export function googleDriveTypeKey(item: GoogleDriveItem): string {
    const mime = item.target_mime_type || item.mime_type;
    if (item.is_folder) return "Folder";
    if (mime === "application/vnd.google-apps.document")
        return "Google document";
    if (mime === "application/vnd.google-apps.spreadsheet")
        return "Google spreadsheet";
    if (mime === "application/vnd.google-apps.presentation")
        return "Google presentation";
    if (mime === "application/vnd.google-apps.drawing") return "Google drawing";
    if (mime.startsWith("application/vnd.google-apps."))
        return "Unsupported Google item";
    if (mime.startsWith("image/")) return "Image";
    if (mime.startsWith("video/")) return "Video";
    if (mime.startsWith("audio/")) return "Audio";
    if (mime === "application/pdf") return "PDF document";
    if (mime.startsWith("text/")) return "Text file";
    return "File";
}

export function googleDriveDownloadUrl(fileId: string): string {
    return (
        "/api/v1/google-drive/files/" + encodeURIComponent(fileId) + "/download"
    );
}

export function googleDrivePreviewUrl(fileId: string): string {
    return (
        "/api/v1/google-drive/files/" + encodeURIComponent(fileId) + "/preview"
    );
}

export const googleDriveApi = {
    status: (signal?: AbortSignal) =>
        request<GoogleDriveStatus>("/api/v1/google-drive/status", undefined, {
            cache: "no-store",
            signal,
        }),
    saveCredentials: (client_id: string, client_secret: string) =>
        request<GoogleDriveStatus>(
            "/api/v1/google-drive/credentials",
            { client_id, client_secret: client_secret || null },
            { method: "PUT" },
        ),
    removeCredentials: () =>
        request<GoogleDriveStatus>(
            "/api/v1/google-drive/credentials",
            undefined,
            {
                method: "DELETE",
            },
        ),
    connect: () =>
        request<{ authorization_url: string }>(
            "/api/v1/google-drive/connect",
            {},
        ),
    disconnect: () =>
        request<GoogleDriveStatus>("/api/v1/google-drive/disconnect", {}),
    files: (
        folderId: string,
        pageToken?: string | null,
        signal?: AbortSignal,
    ) => {
        const params = new URLSearchParams({
            folder_id: folderId,
            page_size: "100",
        });
        if (pageToken) params.set("page_token", pageToken);
        return request<GoogleDrivePage>(
            "/api/v1/google-drive/files?" + params.toString(),
            undefined,
            { cache: "no-store", signal },
        );
    },
    importItem: (file_id: string, destination: string) =>
        request<{ id: string; job: Job }>("/api/v1/google-drive/import", {
            file_id,
            destination,
        }),
};
