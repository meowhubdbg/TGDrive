import Preview from "../previews/Preview";
import { useEffect, useState } from "react";
import {
    Folder,
    ChevronRight,
    RefreshCw,
    Move,
    Link,
    Copy,
    Download,
    AlertCircle,
    Code,
} from "lucide-react";
import { api, request, ApiError, errorMessage } from "../../shared/api";
import { performanceApi } from "../performance/performanceApi";
import {
    itemPath,
    formatBytes,
    formatTimestamp,
    type DriveItem,
    type RemoteInspectInfo,
} from "../../shared/types";
import { fileHostErrorMessage, transfers } from "../transfers/transfers";
import { Modal, ErrorNotice, Spinner } from "../../shared/components";
import { embedUrl } from "../shares/embedLinks";
import "./ActionDialog.css";
import ArchiveDialog, { type ArchiveDialogState } from "./ArchiveDialog";
import { t, useLanguage } from "../../shared/i18n";
import {
    googleDriveApi,
    googleDriveErrorMessage,
    googleDriveItem,
} from "../google-drive/googleDriveApi";
export type ActionDialogState =
    | ArchiveDialogState
    | { type: "folder" }
    | { type: "rename"; item: DriveItem }
    | { type: "url" }
    | { type: "torrent" }
    | { type: "share"; item: DriveItem }
    | { type: "move"; items: DriveItem[] }
    | { type: "delete"; items: DriveItem[] }
    | { type: "restore"; items: DriveItem[] }
    | { type: "preview"; item: DriveItem }
    | { type: "download-link"; item: DriveItem }
    | { type: "copy"; items: DriveItem[] }
    | { type: "import"; items: DriveItem[] }
    | { type: "prepare"; item: DriveItem };
export default function ActionDialog({
    dialog,
    destination,
    auth,
    onClose,
    onChanged,
    onNotice,
    onDelete,
    onRestore,
    source = "tgdrive",
    googleFolderId = "root",
    importDestination = "/",
    importDestinationName = "",
    onOpenTransfers,
}: {
    dialog: ActionDialogState;
    destination: string;
    auth: string;
    onClose: () => void;
    onChanged: () => void;
    onNotice: (message: string, error?: boolean) => void;
    onDelete: (items: DriveItem[]) => Promise<void>;
    onRestore: (items: DriveItem[]) => Promise<void>;
    source?: "tgdrive" | "google_drive";
    googleFolderId?: string;
    importDestination?: string;
    importDestinationName?: string;
    onOpenTransfers?: () => void;
}) {
    const isGoogle =
        source === "google_drive" ||
        ("item" in dialog && dialog.item.source === "google_drive") ||
        ("items" in dialog &&
            dialog.items.some((item) => item.source === "google_drive"));
    useLanguage();
    const originalName =
        dialog.type === "rename"
            ? dialog.item.google?.name || dialog.item.name
            : "";
    const extensionStart = originalName.lastIndexOf(".");
    const extension =
        dialog.type === "rename" &&
        !isGoogle &&
        dialog.item.type === "file" &&
        extensionStart > 0 &&
        extensionStart < originalName.length - 1
            ? originalName.slice(extensionStart)
            : "";
    const [name, setName] = useState(
        extension ? originalName.slice(0, -extension.length) : originalName,
    );
    const [url, setUrl] = useState("");
    const [password, setPassword] = useState("");
    const [inspectInfo, setInspectInfo] = useState<RemoteInspectInfo | null>(
        null,
    );
    const [inspectCode, setInspectCode] = useState("");
    const [inspecting, setInspecting] = useState(false);
    const [compat, setCompat] = useState(false);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [expires, setExpires] = useState("7");
    const [shareLabel, setShareLabel] = useState("");
    const [customExpiry, setCustomExpiry] = useState("");
    const [link, setLink] = useState("");
    const [expiry, setExpiry] = useState<string | null>(null);
    const [requestId, setRequestId] = useState(() =>
        crypto.randomUUID().replaceAll("-", "_"),
    );
    const fileHostSource = (() => {
        if (dialog.type !== "url") return null;
        try {
            const host = new URL(url.trim()).hostname.toLowerCase();
            const mf = "media" + "fire.com";
            const mg = "me" + "ga";
            if (host === mf || host === "www." + mf) return "MediaFire";
            if (
                host === mg + ".nz" ||
                host === "www." + mg + ".nz" ||
                host === mg + ".io" ||
                host === "www." + mg + ".io"
            )
                return "MEGA";
        } catch {
            return null;
        }
        return null;
    })();
    const passwordLink = url.includes("#P!");
    useEffect(() => {
        if (!fileHostSource) {
            setInspectInfo(null);
            setInspectCode("");
            setInspecting(false);
            return;
        }
        let cancelled = false;
        setInspecting(true);
        const timer = setTimeout(() => {
            void api
                .inspectRemote(url.trim(), password || undefined)
                .then((result) => {
                    if (cancelled) return;
                    setInspectInfo(result.data);
                    setInspectCode("");
                })
                .catch((error: unknown) => {
                    if (cancelled) return;
                    setInspectInfo(null);
                    setInspectCode(
                        error instanceof ApiError && error.code
                            ? error.code
                            : "provider",
                    );
                })
                .finally(() => {
                    if (!cancelled) setInspecting(false);
                });
        }, 600);
        return () => {
            cancelled = true;
            clearTimeout(timer);
        };
    }, [fileHostSource, url, password]);
    const close = () => {
        if (!busy) onClose();
    };
    const run = async (task: () => Promise<void>) => {
        setBusy(true);
        setError("");
        try {
            await task();
        } catch (error) {
            setError(
                isGoogle ? googleDriveErrorMessage(error) : errorMessage(error),
            );
        } finally {
            setBusy(false);
        }
    };
    if (dialog.type === "archive" || dialog.type === "extract")
        return (
            <ArchiveDialog
                dialog={dialog}
                destination={destination}
                onClose={onClose}
                onNotice={onNotice}
            />
        );
    if (dialog.type === "download-link" || dialog.type === "prepare")
        return (
            <Modal
                title={
                    dialog.type === "prepare"
                        ? t("Preload file")
                        : t("Copy Download Link")
                }
                onClose={close}
            >
                <p>{dialog.item.name}</p>
                <p>
                    {dialog.type === "prepare"
                        ? t(
                              "Cache the whole file on the server for faster later streaming and downloads. This uses the shared cache budget and runs behind active streams and downloads. Cached bytes may be removed when space is needed.",
                          )
                        : t(
                              "Anyone with this link can download the file without logging in. An active link is reused, or a new one-day link is created. Revoke it in Shared Links.",
                          )}
                </p>
                {dialog.type === "prepare" && (
                    <>
                        <p>
                            {t(
                                "Opening or streaming fetches requested chunks with adaptive, bounded read-ahead. Automatic preloading can warm additional upcoming playback chunks. Downloads fetch their requested ranges. Use this action to preload the entire file in advance. Your device still needs an internet connection to access the server copy.",
                            )}
                        </p>
                        <p>
                            {t("View progress and manage cached files in")}{" "}
                            <a className="inline-link" href="/?view=preloads">
                                {t("Preloads")}
                            </a>
                            .
                        </p>
                    </>
                )}
                {link && (
                    <label>
                        {t("Download link")}
                        <input
                            readOnly
                            value={link}
                            onFocus={(e) => e.currentTarget.select()}
                        />
                    </label>
                )}
                {link && (
                    <p className="muted">
                        {expiry
                            ? t("Expires ") + formatTimestamp(expiry)
                            : t("No expiry. Revoke access in Shared Links.")}
                    </p>
                )}
                <ErrorNotice message={error} />
                <div className="dialog-actions">
                    <button
                        className="secondary-button"
                        onClick={close}
                        disabled={busy}
                    >
                        {t("Close")}
                    </button>
                    <button
                        className="primary-button"
                        disabled={busy}
                        onClick={() =>
                            void run(async () => {
                                if (dialog.type === "prepare") {
                                    const job = await performanceApi.prepare(
                                        itemPath(dialog.item),
                                    );
                                    onNotice(
                                        job.state === "ready"
                                            ? t(
                                                  "File is already fully cached on the server. View it in Preloads.",
                                              )
                                            : job.state === "preparing"
                                              ? t(
                                                    "File is preloading on the server. View progress in Preloads.",
                                                )
                                              : t(
                                                    "Preload queued. View progress in Preloads.",
                                                ),
                                    );
                                    onClose();
                                } else {
                                    const result = isGoogle
                                        ? await googleDriveApi.downloadLink(
                                              dialog.item.id,
                                          )
                                        : await request<{
                                              url: string;
                                              expires_at: string | null;
                                          }>("/api/v1/download-links", {
                                              path: itemPath(dialog.item),
                                          });
                                    setLink(result.url);
                                    setExpiry(result.expires_at);
                                    onChanged();
                                    await navigator.clipboard.writeText(
                                        result.url,
                                    );
                                    onNotice(t("Download link copied."));
                                }
                            })
                        }
                    >
                        {busy ? <Spinner /> : null}
                        {dialog.type === "prepare"
                            ? t("Preload file")
                            : t("Create or Copy Link")}
                    </button>
                </div>
            </Modal>
        );
    if (dialog.type === "move" || dialog.type === "copy")
        return (
            <MoveDialog
                items={dialog.items}
                copy={dialog.type === "copy"}
                source={isGoogle ? "google_drive" : "tgdrive"}
                onClose={onClose}
                onChanged={onChanged}
                onNotice={onNotice}
            />
        );
    if (dialog.type === "import")
        return (
            <ImportDialog
                items={dialog.items}
                destination={importDestination}
                destinationName={importDestinationName}
                onClose={onClose}
                onChanged={onChanged}
                onNotice={onNotice}
                onOpenTransfers={onOpenTransfers}
            />
        );
    if (dialog.type === "preview")
        return <Preview item={dialog.item} auth={auth} onClose={onClose} />;
    if (dialog.type === "restore")
        return (
            <Modal title={t("Restore to a Shared Folder?")} onClose={close}>
                <p>
                    {t(
                        "The destination has an active public folder link. Restoring these items will make them accessible to anyone with that link. Previously revoked item links stay revoked.",
                    )}
                </p>
                <ErrorNotice message={error} />
                <div className="dialog-actions">
                    <button
                        className="secondary-button"
                        onClick={close}
                        disabled={busy}
                    >
                        {t("Cancel")}
                    </button>
                    <button
                        className="primary-button"
                        disabled={busy}
                        onClick={() =>
                            void run(async () => {
                                await onRestore(dialog.items);
                                onChanged();
                            })
                        }
                    >
                        {busy ? <Spinner /> : null}{" "}
                        {t("Restore and Allow Public Access")}
                    </button>
                </div>
            </Modal>
        );
    if (dialog.type === "delete")
        return (
            <Modal title={t("Delete Permanently?")} onClose={close}>
                <p>
                    {t("This will remove")}{" "}
                    {dialog.items.length === 1
                        ? "“" + dialog.items[0].name + "”"
                        : dialog.items.length + t(" selected items")}{" "}
                    {isGoogle
                        ? t(
                              "and all files inside from Google Drive permanently. This cannot be undone.",
                          )
                        : t(
                              "and all files inside from TGDrive’s database. The original files will remain in Telegram.",
                          )}
                </p>
                <p className="muted">
                    {isGoogle
                        ? t(
                              "Shared links to these items stop working. You cannot restore them after deletion.",
                          )
                        : t(
                              "Items disappear from Trash once deletion starts and are removed in the background. You cannot restore them after deletion. Failed items reappear in Trash so you can retry.",
                          )}
                </p>
                <ErrorNotice message={error} />
                <div className="dialog-actions">
                    <button
                        className="secondary-button"
                        disabled={busy}
                        onClick={onClose}
                    >
                        {t("Keep in Trash")}
                    </button>
                    <button
                        className="danger-button"
                        disabled={busy}
                        onClick={() =>
                            void run(async () => {
                                await onDelete(dialog.items);
                                onChanged();
                            })
                        }
                    >
                        {busy ? (
                            <>
                                <Spinner /> {t("Deleting…")}
                            </>
                        ) : (
                            t("Delete Permanently")
                        )}
                    </button>
                </div>
            </Modal>
        );
    if (dialog.type === "share")
        return (
            <Modal
                title={t("Share “") + dialog.item.name + "”"}
                onClose={close}
            >
                <p>
                    {t(
                        "Anyone with the link can {capability}. They cannot edit your drive.",
                        {
                            capability:
                                dialog.item.type === "folder"
                                    ? t(
                                          "view and download this folder’s current and future contents",
                                      )
                                    : t("download this file"),
                        },
                    )}
                </p>
                {!link && (
                    <p className="muted">
                        {t(
                            "Each link has its own expiry. Existing links keep working.",
                        )}
                    </p>
                )}
                {!link ? (
                    <form
                        onSubmit={(event) => {
                            event.preventDefault();
                            void run(async () => {
                                const expiryDays =
                                    expires === "never" || expires === "custom"
                                        ? null
                                        : Number(expires);
                                const expiryAt =
                                    expires === "custom"
                                        ? new Date(customExpiry).toISOString()
                                        : undefined;
                                const result = isGoogle
                                    ? await googleDriveApi.share(
                                          dialog.item.id,
                                          expiryDays,
                                          shareLabel,
                                          expiryAt,
                                      )
                                    : await api.share(
                                          itemPath(dialog.item),
                                          expiryDays,
                                          shareLabel,
                                          expiryAt,
                                      );
                                const params = new URLSearchParams({
                                    path:
                                        dialog.item.type === "folder"
                                            ? "/share_" + dialog.item.id
                                            : isGoogle
                                              ? "/" + dialog.item.id
                                              : itemPath(dialog.item),
                                    auth: result.auth,
                                });
                                setLink(
                                    window.location.origin +
                                        (dialog.item.type === "folder"
                                            ? "/"
                                            : "/file") +
                                        "?" +
                                        params,
                                );
                                setExpiry(result.expires_at);
                            });
                        }}
                    >
                        <label htmlFor="share-label">
                            {t("Link label (optional)")}
                        </label>
                        <input
                            id="share-label"
                            maxLength={80}
                            value={shareLabel}
                            placeholder={t(
                                "For example, Alex or project review",
                            )}
                            onChange={(event) =>
                                setShareLabel(event.target.value)
                            }
                        />
                        <fieldset className="share-expiry-options">
                            <legend>{t("Link Expires")}</legend>
                            <div>
                                {[
                                    ["1", t("1 day")],
                                    ["7", t("7 days")],
                                    ["30", t("30 days")],
                                    ["never", t("Never")],
                                    ["custom", t("Custom")],
                                ].map(([value, label]) => (
                                    <button
                                        type="button"
                                        key={value}
                                        aria-pressed={expires === value}
                                        onClick={() => setExpires(value)}
                                    >
                                        {label}
                                    </button>
                                ))}
                            </div>
                        </fieldset>
                        {expires === "custom" && (
                            <>
                                <label htmlFor="share-custom-expiry">
                                    {t("Expiry date and time")}
                                </label>
                                <input
                                    id="share-custom-expiry"
                                    type="datetime-local"
                                    required
                                    value={customExpiry}
                                    onChange={(event) =>
                                        setCustomExpiry(event.target.value)
                                    }
                                />
                            </>
                        )}
                        <ErrorNotice message={error} />
                        <div className="dialog-actions">
                            <button
                                className="secondary-button"
                                type="button"
                                onClick={close}
                            >
                                {t("Cancel")}
                            </button>
                            <button className="primary-button" disabled={busy}>
                                {busy ? <Spinner /> : <Link size={16} />}{" "}
                                {t("Create Share Link")}
                            </button>
                        </div>
                    </form>
                ) : (
                    <>
                        <label htmlFor="share-link">{t("Share Link")}</label>
                        <input
                            id="share-link"
                            value={link}
                            readOnly
                            onFocus={(event) => event.target.select()}
                        />
                        <label htmlFor="embed-link">{t("Embed Link")}</label>
                        <input
                            id="embed-link"
                            value={embedUrl(link)}
                            readOnly
                            onFocus={(event) => event.target.select()}
                        />
                        <p className="muted">
                            {t(
                                "Use the embed link as an iframe source on your website. It has the same access and expiry as this share link.",
                            )}
                        </p>
                        <p className="muted">
                            {expiry
                                ? t("Expires ") + formatTimestamp(expiry) + "."
                                : t("This link does not expire.")}{" "}
                            {t("Revoke access from Shared Links.")}
                        </p>
                        <ErrorNotice message={error} />
                        <div className="dialog-actions share-dialog-actions">
                            <button
                                className="secondary-button"
                                onClick={close}
                            >
                                {t("Done")}
                            </button>
                            <button
                                className="secondary-button"
                                onClick={() =>
                                    void run(async () => {
                                        if (!navigator.clipboard)
                                            throw new Error(
                                                t(
                                                    "Clipboard access is unavailable. Select and copy the embed link above.",
                                                ),
                                            );
                                        await navigator.clipboard.writeText(
                                            embedUrl(link),
                                        );
                                        onNotice(t("Embed Link copied."));
                                    })
                                }
                            >
                                <Code size={16} aria-hidden="true" />{" "}
                                {t("Copy Embed Link")}
                            </button>
                            <button
                                className="primary-button"
                                onClick={() =>
                                    void run(async () => {
                                        if (!navigator.clipboard)
                                            throw new Error(
                                                t(
                                                    "Clipboard access is unavailable. Select and copy the link above.",
                                                ),
                                            );
                                        await navigator.clipboard.writeText(
                                            link,
                                        );
                                        onNotice(t("Share Link copied."));
                                    })
                                }
                            >
                                <Copy size={16} /> {t("Copy Link")}
                            </button>
                        </div>
                    </>
                )}
            </Modal>
        );
    const isFolder = dialog.type === "folder";
    const isRename = dialog.type === "rename";
    const isTorrent = dialog.type === "torrent";
    return (
        <Modal
            title={
                isFolder
                    ? t("New Folder")
                    : isRename
                      ? t("Rename")
                      : isTorrent
                        ? t("Import torrent")
                        : t("Upload from URL")
            }
            onClose={close}
        >
            <form
                onSubmit={(event) => {
                    event.preventDefault();
                    void run(async () => {
                        if (isFolder) {
                            if (isGoogle)
                                await googleDriveApi.createFolder(
                                    googleFolderId,
                                    name,
                                );
                            else await api.folder(destination, name);
                            onNotice(t("Folder created."));
                            onChanged();
                        } else if (isRename) {
                            if (isGoogle)
                                await googleDriveApi.rename(
                                    dialog.item.id,
                                    name,
                                );
                            else
                                await api.rename(
                                    itemPath(dialog.item),
                                    name + extension,
                                );
                            onNotice(t("Name updated."));
                            onChanged();
                        } else if (isTorrent) {
                            transfers.startTorrent(url, destination, requestId);
                            onNotice(
                                t(
                                    "Starting torrent import. Follow progress in Transfers.",
                                ),
                            );
                            onClose();
                        } else {
                            transfers.startRemote(
                                url,
                                destination,
                                compat,
                                requestId,
                                "remote",
                                {
                                    password: password || undefined,
                                    displayName: inspectInfo?.file_name,
                                },
                            );
                            onNotice(
                                t(
                                    "Starting URL import. Follow progress in Transfers.",
                                ),
                            );
                            onClose();
                        }
                    });
                }}
            >
                {isFolder || isRename ? (
                    <>
                        <label htmlFor="item-name">
                            {isFolder ? t("Folder Name") : t("Name")}
                        </label>
                        <div className="item-name-field">
                            <input
                                id="item-name"
                                required
                                maxLength={255 - extension.length}
                                value={name}
                                aria-describedby={
                                    extension ? "item-name-hint" : undefined
                                }
                                onChange={(event) =>
                                    setName(event.target.value)
                                }
                            />
                            {extension && (
                                <span
                                    className="rename-extension"
                                    aria-hidden="true"
                                >
                                    {extension}
                                </span>
                            )}
                        </div>
                        {extension && (
                            <p id="item-name-hint" className="muted">
                                {t(
                                    "The {extension} extension will stay the same.",
                                    {
                                        extension,
                                    },
                                )}
                            </p>
                        )}
                    </>
                ) : (
                    <>
                        <p className="muted">
                            {isTorrent
                                ? t(
                                      "Paste a magnet link or a public .torrent URL. Every file is imported, with folders kept intact.",
                                  )
                                : t(
                                      "Import a direct HTTP or HTTPS file link, or a public MediaFire or MEGA link. The server downloads it and uploads the original bytes to Telegram.",
                                  )}
                        </p>
                        <label htmlFor="remote-url">
                            {isTorrent
                                ? t("Magnet link or torrent URL")
                                : t("File link")}
                        </label>
                        <input
                            id="remote-url"
                            type={isTorrent ? "text" : "url"}
                            required
                            autoComplete="off"
                            spellCheck={false}
                            aria-describedby={
                                isTorrent ? "torrent-import-hint" : undefined
                            }
                            placeholder={
                                isTorrent
                                    ? "magnet:?xt=urn:btih:…"
                                    : "https://example.com/file.zip"
                            }
                            value={url}
                            onChange={(event) => {
                                setUrl(event.target.value);
                                setRequestId(
                                    crypto.randomUUID().replaceAll("-", "_"),
                                );
                            }}
                        />
                        {!isTorrent && fileHostSource && (
                            <div className="muted" aria-live="polite">
                                {inspecting ? (
                                    <p>
                                        <Spinner /> {t("Checking link…")}
                                    </p>
                                ) : inspectInfo ? (
                                    <p>
                                        <strong>{fileHostSource}</strong>
                                        {" · "}
                                        {inspectInfo.file_name}
                                        {" · "}
                                        {formatBytes(inspectInfo.file_size)}
                                        {" · "}
                                        {inspectInfo.kind === "folder"
                                            ? t("Folder") +
                                              " · " +
                                              t("{count} files", {
                                                  count:
                                                      inspectInfo.file_count ??
                                                      0,
                                              })
                                            : inspectInfo.content_type ||
                                              t("File")}
                                    </p>
                                ) : inspectCode ? (
                                    <p>{fileHostErrorMessage(inspectCode)}</p>
                                ) : null}
                            </div>
                        )}
                        {!isTorrent &&
                            fileHostSource &&
                            (passwordLink ||
                                inspectCode === "password_required" ||
                                inspectCode === "wrong_password") && (
                                <>
                                    <label htmlFor="remote-password">
                                        {t("Password")}
                                    </label>
                                    <input
                                        id="remote-password"
                                        type="password"
                                        autoComplete="off"
                                        value={password}
                                        onChange={(event) =>
                                            setPassword(event.target.value)
                                        }
                                    />
                                </>
                            )}
                        {isTorrent || fileHostSource ? (
                            <p id="torrent-import-hint" className="muted">
                                {t(
                                    "Saves to the current folder. You can close this tab after the import starts; TGDrive must stay running.",
                                )}
                            </p>
                        ) : (
                            <label className="check-field">
                                <input
                                    type="checkbox"
                                    checked={compat}
                                    onChange={(event) =>
                                        setCompat(event.target.checked)
                                    }
                                />
                                <span>
                                    {t("Compatibility Mode")}
                                    <small>
                                        {t(
                                            "Use one connection. Unsupported sources fall back automatically.",
                                        )}
                                    </small>
                                </span>
                            </label>
                        )}
                    </>
                )}
                <ErrorNotice message={error} />
                <div className="dialog-actions">
                    <button
                        className="secondary-button"
                        type="button"
                        disabled={busy}
                        onClick={onClose}
                    >
                        {t("Cancel")}
                    </button>
                    <button
                        className="primary-button"
                        disabled={
                            busy ||
                            inspecting ||
                            Boolean(fileHostSource && !inspectInfo)
                        }
                    >
                        {busy ? <Spinner /> : null}
                        {isFolder
                            ? t("Create Folder")
                            : isRename
                              ? t("Save Name")
                              : t("Start Import")}
                    </button>
                </div>
            </form>
        </Modal>
    );
}
function FolderPicker({
    source,
    path,
    trail,
    folders,
    loading,
    onNavigate,
}: {
    source: "tgdrive" | "google_drive";
    path: string;
    trail: { path: string; name: string }[];
    folders: DriveItem[];
    loading: boolean;
    onNavigate: (path: string, trail: { path: string; name: string }[]) => void;
}) {
    useLanguage();
    return (
        <>
            <nav
                className="move-breadcrumbs"
                aria-label={t("Destination breadcrumb")}
            >
                {trail.map((crumb, index) => (
                    <button
                        key={crumb.path + "-" + index}
                        className="text-button"
                        onClick={() =>
                            onNavigate(crumb.path, trail.slice(0, index + 1))
                        }
                    >
                        {index > 0 && <ChevronRight size={13} />}{" "}
                        {crumb.name === "Google Drive"
                            ? crumb.name
                            : t(crumb.name)}
                    </button>
                ))}
            </nav>
            <div className="folder-picker" aria-busy={loading}>
                {loading ? (
                    <p>
                        <Spinner /> {t("Loading folders…")}
                    </p>
                ) : folders.length ? (
                    folders.map((folder) => (
                        <button
                            key={folder.id}
                            onClick={() => {
                                const next =
                                    source === "google_drive"
                                        ? folder.id
                                        : itemPath(folder);
                                onNavigate(next, [
                                    ...trail,
                                    { path: next, name: folder.name },
                                ]);
                            }}
                        >
                            <Folder size={19} />
                            <span>{folder.name}</span>
                            <ChevronRight size={17} />
                        </button>
                    ))
                ) : (
                    <p className="muted">
                        {t("No folders inside this destination.")}
                    </p>
                )}
            </div>
        </>
    );
}

function useFolderPicker(
    source: "tgdrive" | "google_drive",
    initialPath: string,
    initialTrail: { path: string; name: string }[],
    excludeIds: Set<string>,
) {
    const [path, setPath] = useState(initialPath);
    const [trail, setTrail] = useState(initialTrail);
    const [folders, setFolders] = useState<DriveItem[]>([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState("");
    useEffect(() => {
        let ignore = false;
        setLoading(true);
        setFolders([]);
        setError("");
        const load =
            source === "google_drive"
                ? googleDriveApi
                      .files(path, { allItems: true })
                      .then((result) =>
                          result.items
                              .filter(
                                  (item) =>
                                      item.is_folder &&
                                      !excludeIds.has(item.id),
                              )
                              .map((item) =>
                                  googleDriveItem(
                                      item,
                                      path === "root" ? "/" : "/" + path,
                                  ),
                              ),
                      )
                : api
                      .directory(path)
                      .then((result) =>
                          Object.values(result.data.contents).filter(
                              (item) =>
                                  item.type === "folder" &&
                                  !excludeIds.has(item.id),
                          ),
                      );
        void load
            .then((result) => {
                if (!ignore) setFolders(result);
            })
            .catch((cause) => {
                if (!ignore)
                    setError(
                        source === "google_drive"
                            ? googleDriveErrorMessage(cause)
                            : errorMessage(cause),
                    );
            })
            .finally(() => {
                if (!ignore) setLoading(false);
            });
        return () => {
            ignore = true;
        };
        // excludeIds is derived from the dialog items and stable per mount.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [path, source]);
    return {
        path,
        trail,
        folders,
        loading,
        error,
        setError,
        navigate: (
            next: string,
            nextTrail: { path: string; name: string }[],
        ) => {
            setPath(next);
            setTrail(nextTrail);
        },
    };
}

function MoveDialog({
    items,
    copy = false,
    source = "tgdrive",
    onClose,
    onChanged,
    onNotice,
}: {
    items: DriveItem[];
    copy?: boolean;
    source?: "tgdrive" | "google_drive";
    onClose: () => void;
    onChanged: () => void;
    onNotice?: (message: string, error?: boolean) => void;
}) {
    useLanguage();
    const isGoogle = source === "google_drive";
    const picker = useFolderPicker(
        source,
        isGoogle ? "root" : "/",
        [
            {
                path: isGoogle ? "root" : "/",
                name: isGoogle ? "Google Drive" : "My Files",
            },
        ],
        new Set(items.map((item) => item.id)),
    );
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [conflict, setConflict] = useState("keep_both");
    const [exposure, setExposure] = useState(false);
    const [allow, setAllow] = useState(false);
    useEffect(() => {
        setExposure(false);
        setAllow(false);
        setError("");
    }, [picker.path]);
    const move = async () => {
        setBusy(true);
        setError("");
        try {
            if (isGoogle) {
                if (copy)
                    await googleDriveApi.copy(
                        items.map((item) => item.id),
                        picker.path,
                        allow,
                    );
                else
                    await googleDriveApi.move(
                        items.map((item) => item.id),
                        picker.path,
                        conflict,
                        allow,
                    );
            } else {
                const result = await api.move(
                    items.map(itemPath),
                    picker.path,
                    conflict,
                    allow,
                );
                const failed = result.results?.filter(
                    (result) => result.error || result.status === "error",
                );
                if (failed?.length)
                    throw new Error(
                        failed.length +
                            t(" item(s) could not be moved. ") +
                            (failed[0].error || t("Refresh and try again.")),
                    );
            }
            onNotice?.(copy ? t("Copied.") : t("Moved."));
            onChanged();
        } catch (cause) {
            if (
                cause instanceof ApiError &&
                cause.code.includes("PUBLIC_EXPOSURE")
            ) {
                setExposure(true);
                setError(
                    t(
                        "This move would make some files accessible through a public folder link. Confirm below to continue.",
                    ),
                );
            } else
                setError(
                    isGoogle
                        ? googleDriveErrorMessage(cause)
                        : errorMessage(cause),
                );
        } finally {
            setBusy(false);
        }
    };
    const sameDestination =
        !copy &&
        items.every((item) =>
            isGoogle
                ? (item.google?.parents || []).includes(picker.path) ||
                  (picker.path === "root" &&
                      !(item.google?.parents || []).length)
                : (item.path || "/") === picker.path,
        );
    return (
        <Modal
            title={
                (copy ? t("Copy ") : t("Move ")) +
                (items.length === 1
                    ? "“" + items[0].name + "”"
                    : items.length + t(" items"))
            }
            onClose={() => {
                if (!busy) onClose();
            }}
        >
            <p className="muted">
                {copy
                    ? t(
                          "Choose a destination folder. Existing files are never overwritten.",
                      )
                    : t(
                          "Choose a different destination folder. Existing files are never overwritten.",
                      )}
            </p>
            <FolderPicker
                source={source}
                path={picker.path}
                trail={picker.trail}
                folders={picker.folders}
                loading={picker.loading}
                onNavigate={picker.navigate}
            />
            {!copy && (
                <fieldset className="dialog-choice-options">
                    <legend>{t("Name Conflicts")}</legend>
                    <div>
                        <button
                            type="button"
                            aria-pressed={conflict === "keep_both"}
                            onClick={() => setConflict("keep_both")}
                        >
                            {t("Keep Both")}
                        </button>
                        <button
                            type="button"
                            aria-pressed={conflict === "skip"}
                            onClick={() => setConflict("skip")}
                        >
                            {t("Skip Existing")}
                        </button>
                    </div>
                    <p className="muted">
                        {conflict === "keep_both"
                            ? t(
                                  "Add a number to the moved item if its name is already used.",
                              )
                            : t(
                                  "Leave items with matching names in their original location.",
                              )}
                    </p>
                </fieldset>
            )}
            <ErrorNotice message={error || picker.error} />
            {exposure && (
                <label className="check-field">
                    <input
                        type="checkbox"
                        checked={allow}
                        onChange={(event) => setAllow(event.target.checked)}
                    />
                    <span>
                        {t(
                            "I understand that files moved here may become public.",
                        )}
                    </span>
                </label>
            )}
            <div className="dialog-actions">
                <button
                    className="secondary-button"
                    onClick={onClose}
                    disabled={busy}
                >
                    {t("Cancel")}
                </button>
                <button
                    className="primary-button"
                    disabled={
                        busy ||
                        picker.loading ||
                        sameDestination ||
                        (exposure && !allow)
                    }
                    onClick={() => void move()}
                >
                    {busy ? (
                        <Spinner />
                    ) : copy ? (
                        <Copy size={16} />
                    ) : (
                        <Move size={16} />
                    )}{" "}
                    {copy ? t("Copy Here") : t("Move Here")}
                </button>
            </div>
        </Modal>
    );
}

function ImportDialog({
    items,
    destination,
    destinationName,
    onClose,
    onChanged,
    onNotice,
    onOpenTransfers,
}: {
    items: DriveItem[];
    destination: string;
    destinationName: string;
    onClose: () => void;
    onChanged: () => void;
    onNotice: (message: string, error?: boolean) => void;
    onOpenTransfers?: () => void;
}) {
    useLanguage();
    const picker = useFolderPicker(
        "tgdrive",
        destination || "/",
        destination && destination !== "/"
            ? [
                  { path: "/", name: "My Files" },
                  { path: destination, name: destinationName || "Folder" },
              ]
            : [{ path: "/", name: "My Files" }],
        new Set(),
    );
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [started, setStarted] = useState(false);
    const start = async () => {
        setBusy(true);
        setError("");
        try {
            for (const item of items)
                await googleDriveApi.importItem(item.id, picker.path);
            setStarted(true);
            onNotice(t("Google Drive import started. Track it in Transfers."));
            onChanged();
        } catch (cause) {
            setError(googleDriveErrorMessage(cause));
        } finally {
            setBusy(false);
        }
    };
    return (
        <Modal
            title={
                t("Import to TGDrive") +
                (items.length === 1
                    ? " “" + items[0].name + "”"
                    : " " + items.length + t(" items"))
            }
            onClose={() => {
                if (!busy) onClose();
            }}
        >
            <p className="muted">
                {t(
                    "Browsing is live and does not copy files. Import copies the selected file or folder into TGDrive.",
                )}
            </p>
            <p className="muted">
                {t("Imports go to {destination}.", {
                    destination:
                        picker.trail[picker.trail.length - 1]?.name ===
                        "My Files"
                            ? t("My Files")
                            : picker.trail[picker.trail.length - 1]?.name ||
                              t("My Files"),
                })}
            </p>
            <FolderPicker
                source="tgdrive"
                path={picker.path}
                trail={picker.trail}
                folders={picker.folders}
                loading={picker.loading}
                onNavigate={picker.navigate}
            />
            {started && (
                <p className="management-notice" role="status">
                    {t("Google Drive import started. Track it in Transfers.")}{" "}
                    {onOpenTransfers && (
                        <button
                            type="button"
                            className="inline-link"
                            onClick={onOpenTransfers}
                        >
                            {t("Transfers")}
                        </button>
                    )}
                </p>
            )}
            <ErrorNotice message={error || picker.error} />
            <div className="dialog-actions">
                <button
                    className="secondary-button"
                    onClick={onClose}
                    disabled={busy}
                >
                    {started ? t("Done") : t("Cancel")}
                </button>
                {!started && (
                    <button
                        className="primary-button"
                        disabled={busy || picker.loading}
                        onClick={() => void start()}
                    >
                        {busy ? <Spinner /> : <Download size={16} />}{" "}
                        {t("Import to TGDrive")}
                    </button>
                )}
            </div>
        </Modal>
    );
}
