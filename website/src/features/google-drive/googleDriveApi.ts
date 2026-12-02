import { ApiError, errorMessage, request } from "../../shared/api";
import { t } from "../../shared/i18n";
import type { DriveItem, Job } from "../../shared/types";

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
    granted_scope?: string;
    required_scope?: string;
    write_access?: boolean;
    reconnect_required?: boolean;
}

export interface GoogleDriveItem {
    id: string;
    name: string;
    mime_type: string;
    effective_mime_type?: string;
    size: number | null;
    modified_time: string | null;
    created_time?: string | null;
    parents?: string[];
    trashed?: boolean;
    starred?: boolean;
    owned_by_me?: boolean;
    shared?: boolean;
    has_thumbnail?: boolean;
    capabilities?: Record<string, boolean>;
    is_folder: boolean;
    is_shortcut: boolean;
    target_id: string | null;
    target_mime_type: string | null;
    export_mime_type: string | null;
    export_name: string | null;
    downloadable: boolean;
    preview_kind: "image" | "video" | "audio" | null;
    unsupported: boolean;
}

export interface GoogleDrivePage {
    folder_id: string;
    view?: "files" | "starred" | "trash";
    query?: string;
    items: GoogleDriveItem[];
    next_page_token: string | null;
}

export type GoogleDriveViewKind = "files" | "starred" | "trash";

const ERROR_KEYS: Record<string, string> = {
    GOOGLE_DRIVE_NOT_CONFIGURED:
        "Save your Google OAuth client ID and secret first.",
    GOOGLE_DRIVE_NOT_CONNECTED: "Connect a Google Drive account first.",
    GOOGLE_DRIVE_WRITE_RECONNECT_REQUIRED:
        "This Google Drive connection is read-only. Reconnect it and approve full Drive access before changing files.",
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
    GOOGLE_DRIVE_NAME_INVALID: "Enter a valid name without path separators.",
    GOOGLE_DRIVE_NOT_FOUND: "That Google Drive item was not found.",
    GOOGLE_DRIVE_RATE_LIMITED:
        "Google Drive is rate limiting requests. Retry shortly.",
    GOOGLE_DRIVE_FORBIDDEN:
        "Google Drive refused access to that item or quota was exceeded.",
    GOOGLE_DRIVE_PERMISSION_DENIED:
        "Google Drive refused access to that item. You may not have permission to change it.",
    GOOGLE_DRIVE_QUOTA_EXCEEDED: "Google Drive storage quota was exceeded.",
    GOOGLE_DRIVE_CONFLICT:
        "Google Drive reported a conflict. Refresh and retry.",
    GOOGLE_DRIVE_INVALID_OPERATION:
        "That Google Drive action is not available for this item.",
    GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED:
        "This destination is publicly shared. Confirm to expose these items.",
    GOOGLE_DRIVE_SHARE_INVALID:
        "That share link could not be created. Check the label and expiry.",
    GOOGLE_DRIVE_SHARE_LIMIT:
        "This item has 100 links. Remove an old link first.",
    GOOGLE_DRIVE_SHARE_AMBIGUOUS: "Choose the individual link in Shared Links.",
    GOOGLE_DRIVE_SHARE_EXPIRED: "This link has expired.",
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
        "That Google Drive folder has too many items to show at once.",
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

/** Convert a Google item to the exact DriveItem shape FileBrowser renders. */
export function googleDriveItem(
    item: GoogleDriveItem,
    parentPath = "/",
): DriveItem {
    const result: DriveItem = {
        id: item.id,
        name: item.export_name || item.name,
        path: parentPath,
        type: item.is_folder ? "folder" : "file",
        upload_date: item.modified_time || item.created_time || undefined,
        starred: Boolean(item.starred),
        source: "google_drive",
        google: {
            name: item.name,
            mime_type: item.mime_type,
            effective_mime_type: item.effective_mime_type,
            parents: item.parents || [],
            trashed: Boolean(item.trashed),
            is_shortcut: item.is_shortcut,
            target_id: item.target_id,
            target_mime_type: item.target_mime_type,
            export_name: item.export_name,
            downloadable: item.downloadable,
            unsupported: item.unsupported,
            owned_by_me: item.owned_by_me !== false,
            shared: Boolean(item.shared),
            capabilities: item.capabilities || {},
            has_thumbnail: Boolean(item.has_thumbnail),
        },
    };
    if (item.size !== null && item.size !== undefined) result.size = item.size;
    return result;
}

function fileBase(fileId: string): string {
    return "/api/v1/google-drive/files/" + encodeURIComponent(fileId);
}

export function googleDriveDownloadUrl(fileId: string): string {
    return fileBase(fileId) + "/download";
}

export function googleDrivePreviewUrl(fileId: string): string {
    return fileBase(fileId) + "/preview";
}

export function googleDriveContentUrl(fileId: string): string {
    return fileBase(fileId) + "/content?preview=1";
}

export function googleDriveThumbnailUrl(fileId: string): string {
    return fileBase(fileId) + "/thumbnail";
}

export function googleDrivePosterUrl(fileId: string): string {
    return fileBase(fileId) + "/poster";
}

export function googleDriveDescriptorUrl(fileId: string): string {
    return fileBase(fileId) + "/preview-descriptor";
}

export function googleDriveMediaUrl(fileId: string): string {
    return fileBase(fileId) + "/media";
}

export function googleDriveBookUrl(fileId: string, entry?: string): string {
    const params = new URLSearchParams();
    if (entry) params.set("entry", entry);
    const query = params.toString();
    return fileBase(fileId) + "/books" + (query ? "?" + query : "");
}

async function uploadFile(
    folderId: string,
    file: File,
    name: string,
    allowPublicExposure = false,
): Promise<GoogleDriveItem> {
    const params = new URLSearchParams({
        folder_id: folderId,
        name,
        mime_type: file.type || "application/octet-stream",
    });
    if (allowPublicExposure) params.set("allow_public_exposure", "true");
    const response = await fetch(
        "/api/v1/google-drive/uploads?" + params.toString(),
        {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/octet-stream" },
            body: file,
        },
    );
    let data: Record<string, unknown> = {};
    try {
        data = (await response.json()) as Record<string, unknown>;
    } catch {
        /* The status check below reports a translated failure. */
    }
    if (!response.ok)
        throw new ApiError(
            typeof data.detail === "string" ? data.detail : "",
            response.status,
            typeof data.code === "string" ? data.code : "",
        );
    return (data as { item: GoogleDriveItem }).item;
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
            { client_id, client_secret },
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
        options: {
            pageToken?: string | null;
            query?: string;
            view?: GoogleDriveViewKind;
            allItems?: boolean;
            signal?: AbortSignal;
        } = {},
    ) => {
        const params = new URLSearchParams({
            folder_id: folderId,
            page_size: "100",
        });
        if (options.pageToken) params.set("page_token", options.pageToken);
        if (options.query) params.set("q", options.query);
        if (options.view) params.set("view", options.view);
        if (options.allItems) params.set("all_items", "true");
        return request<GoogleDrivePage>(
            "/api/v1/google-drive/files?" + params.toString(),
            undefined,
            { cache: "no-store", signal: options.signal },
        );
    },
    metadata: (fileId: string, signal?: AbortSignal) =>
        request<GoogleDriveItem>(fileBase(fileId), undefined, {
            cache: "no-store",
            signal,
        }),
    importItem: (file_id: string, destination: string) =>
        request<{ id: string; job: Job }>("/api/v1/google-drive/import", {
            file_id,
            destination,
        }),
    createFolder: (parent_id: string, name: string, reuse_existing = false) =>
        request<{ item: GoogleDriveItem }>("/api/v1/google-drive/folders", {
            parent_id,
            name,
            reuse_existing,
        }),
    rename: (fileId: string, name: string) =>
        request<{ item: GoogleDriveItem }>(
            fileBase(fileId) + "/rename",
            { name },
            { method: "PATCH" },
        ),
    star: (file_ids: string[], starred: boolean) =>
        request(
            "/api/v1/google-drive/items/star",
            { file_ids, starred },
            { timeoutMs: 600000 },
        ),
    move: (
        file_ids: string[],
        destination_id: string,
        conflict: string,
        allow_public_exposure = false,
    ) =>
        request(
            "/api/v1/google-drive/items/move",
            { file_ids, destination_id, conflict, allow_public_exposure },
            { timeoutMs: 600000 },
        ),
    copy: (
        file_ids: string[],
        destination_id?: string | null,
        allow_public_exposure = false,
    ) =>
        request(
            "/api/v1/google-drive/items/copy",
            {
                file_ids,
                destination_id: destination_id ?? null,
                allow_public_exposure,
            },
            { timeoutMs: 600000 },
        ),
    trash: (file_ids: string[]) =>
        request(
            "/api/v1/google-drive/items/trash",
            { file_ids },
            { timeoutMs: 600000 },
        ),
    restore: (file_ids: string[], allow_public_exposure = false) =>
        request(
            "/api/v1/google-drive/items/restore",
            { file_ids, allow_public_exposure },
            { timeoutMs: 600000 },
        ),
    deletePermanently: (file_ids: string[]) =>
        request(
            "/api/v1/google-drive/items/delete",
            { file_ids },
            { timeoutMs: 600000 },
        ),
    share: (
        file_id: string,
        expires_in_days: number | null,
        label = "",
        expires_at?: string,
    ) =>
        request<{
            auth: string;
            id: string;
            path: string;
            type: "file" | "folder";
            node_id: string;
            expires_at: string | null;
            label: string;
        }>("/api/v1/google-drive/shares", {
            file_id,
            expires_in_days,
            label,
            expires_at,
        }),
    downloadLink: (file_id: string) =>
        request<{ url: string; expires_at: string | null; path: string }>(
            "/api/v1/google-drive/download-links",
            { file_id },
        ),
    uploadFile,
    /** Upload files, preserving folder structure from webkitRelativePath. */
    uploadFiles: async (
        folderId: string,
        files: File[],
        onProgress?: (done: number, total: number) => void,
        allowPublicExposure = false,
    ): Promise<number> => {
        const folderIds = new Map<string, string>([["", folderId]]);
        let done = 0;
        for (const file of files) {
            const relative =
                (file as File & { webkitRelativePath?: string })
                    .webkitRelativePath || file.name;
            const parts = relative.split("/").filter(Boolean);
            const name = parts.pop() || file.name;
            let parent = folderId;
            let key = "";
            for (const part of parts) {
                key = key ? key + "/" + part : part;
                let id = folderIds.get(key);
                if (!id) {
                    const created = await googleDriveApi.createFolder(
                        parent,
                        part,
                        true,
                    );
                    id = created.item.id;
                    folderIds.set(key, id);
                }
                parent = id;
            }
            await uploadFile(parent, file, name, allowPublicExposure);
            done++;
            onProgress?.(done, files.length);
        }
        return done;
    },
};
