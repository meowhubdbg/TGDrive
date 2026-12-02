import { useCallback, useEffect, useRef, useState } from "react";
import {
    ChevronRight,
    Download,
    Eye,
    File,
    FileAudio,
    FileImage,
    FileSpreadsheet,
    FileText,
    FileVideo,
    Folder,
    FolderOpen,
    Import,
    Link2,
    Plug,
    Presentation,
    RefreshCw,
} from "lucide-react";
import { ErrorNotice, Modal, Spinner } from "../../shared/components";
import { t, useLanguage } from "../../shared/i18n";
import { formatBytes, formatDate } from "../../shared/types";
import {
    googleDriveApi,
    googleDriveDownloadUrl,
    googleDriveErrorMessage,
    googleDrivePreviewUrl,
    googleDriveTypeKey,
    type GoogleDriveItem,
    type GoogleDriveStatus,
} from "./googleDriveApi";
import "./GoogleDrive.css";

interface Crumb {
    id: string;
    name: string;
    root?: boolean;
}

function ItemIcon({ item }: { item: GoogleDriveItem }) {
    const mime = item.target_mime_type || item.mime_type;
    if (item.is_folder) return <Folder size={22} aria-hidden="true" />;
    if (mime === "application/vnd.google-apps.spreadsheet")
        return <FileSpreadsheet size={22} aria-hidden="true" />;
    if (mime === "application/vnd.google-apps.presentation")
        return <Presentation size={22} aria-hidden="true" />;
    if (mime.startsWith("image/"))
        return <FileImage size={22} aria-hidden="true" />;
    if (mime.startsWith("video/"))
        return <FileVideo size={22} aria-hidden="true" />;
    if (mime.startsWith("audio/"))
        return <FileAudio size={22} aria-hidden="true" />;
    if (
        mime.startsWith("text/") ||
        mime === "application/pdf" ||
        mime.startsWith("application/vnd.google-apps.")
    )
        return <FileText size={22} aria-hidden="true" />;
    return <File size={22} aria-hidden="true" />;
}

export default function GoogleDriveView({
    destination,
    destinationName,
    demoMode = false,
    onNotice,
    onOpenConnections,
    onOpenTransfers,
}: {
    destination: string;
    destinationName: string;
    demoMode?: boolean;
    onNotice?: (message: string, error?: boolean) => void;
    onOpenConnections: () => void;
    onOpenTransfers: () => void;
}) {
    useLanguage();
    const [status, setStatus] = useState<GoogleDriveStatus | null>(null);
    const [crumbs, setCrumbs] = useState<Crumb[]>([
        { id: "root", name: "My Drive", root: true },
    ]);
    const [items, setItems] = useState<GoogleDriveItem[]>([]);
    const [nextPageToken, setNextPageToken] = useState<string | null>(null);
    const [loading, setLoading] = useState(!demoMode);
    const [loadingMore, setLoadingMore] = useState(false);
    const [importingId, setImportingId] = useState("");
    const [error, setError] = useState("");
    const [importStarted, setImportStarted] = useState(false);
    const [previewItem, setPreviewItem] = useState<GoogleDriveItem | null>(
        null,
    );
    const [previewError, setPreviewError] = useState(false);
    const [oauthResult] = useState(() =>
        typeof window === "undefined"
            ? ""
            : new URLSearchParams(window.location.search).get("google") || "",
    );
    const generation = useRef(0);
    const currentFolder = crumbs[crumbs.length - 1];

    useEffect(() => {
        if (!oauthResult) return;
        const url = new URL(window.location.href);
        url.searchParams.delete("google");
        window.history.replaceState(
            window.history.state,
            "",
            url.pathname + url.search,
        );
    }, [oauthResult]);

    const loadFolder = useCallback(
        async (folderId: string, pageToken?: string | null) => {
            const requestId = ++generation.current;
            if (pageToken) setLoadingMore(true);
            else setLoading(true);
            setError("");
            try {
                const page = await googleDriveApi.files(folderId, pageToken);
                if (requestId !== generation.current) return;
                setItems((previous) => {
                    if (!pageToken) return page.items;
                    const seen = new Set(previous.map((item) => item.id));
                    return [
                        ...previous,
                        ...page.items.filter((item) => !seen.has(item.id)),
                    ];
                });
                setNextPageToken(page.next_page_token);
            } catch (cause) {
                if (requestId === generation.current)
                    setError(googleDriveErrorMessage(cause));
            } finally {
                if (requestId === generation.current) {
                    setLoading(false);
                    setLoadingMore(false);
                }
            }
        },
        [],
    );

    useEffect(() => {
        if (demoMode) return;
        const controller = new AbortController();
        void (async () => {
            setLoading(true);
            try {
                const value = await googleDriveApi.status(controller.signal);
                if (controller.signal.aborted) return;
                setStatus(value);
                if (value.connected) await loadFolder("root");
                else setLoading(false);
            } catch (cause) {
                if (!controller.signal.aborted) {
                    setError(googleDriveErrorMessage(cause));
                    setLoading(false);
                }
            }
        })();
        return () => controller.abort();
    }, [demoMode, loadFolder]);

    const openFolder = (item: GoogleDriveItem) => {
        const id = item.target_id || item.id;
        setCrumbs((previous) => [...previous, { id, name: item.name }]);
        setItems([]);
        setNextPageToken(null);
        void loadFolder(id);
    };

    const openCrumb = (index: number) => {
        const next = crumbs.slice(0, index + 1);
        setCrumbs(next);
        setItems([]);
        setNextPageToken(null);
        void loadFolder(next[next.length - 1].id);
    };

    const openPreview = (item: GoogleDriveItem) => {
        setPreviewError(false);
        setPreviewItem(item);
    };

    const importItem = async (item: GoogleDriveItem) => {
        setImportingId(item.id);
        setError("");
        setImportStarted(false);
        try {
            await googleDriveApi.importItem(item.id, destination);
            setImportStarted(true);
            onNotice?.(
                t("Google Drive import started. Track it in Transfers."),
            );
        } catch (cause) {
            setError(googleDriveErrorMessage(cause));
        } finally {
            setImportingId("");
        }
    };

    if (demoMode) {
        return (
            <div className="page-body google-drive-view">
                <div className="google-empty" role="status">
                    <Plug size={28} aria-hidden="true" />
                    <p>
                        {t(
                            "Google Drive is unavailable in the read-only demo.",
                        )}
                    </p>
                </div>
            </div>
        );
    }

    return (
        <div className="page-body google-drive-view" aria-busy={loading}>
            {oauthResult === "connected" && (
                <p className="management-notice" role="status">
                    {t("Google Drive connected.")}
                </p>
            )}
            {oauthResult === "error" && (
                <ErrorNotice
                    message={t(
                        "Google sign-in did not complete. Check the connection settings and start again.",
                    )}
                />
            )}
            <div className="google-drive-toolbar">
                <nav
                    className="google-breadcrumbs"
                    aria-label={t("Google Drive folder path")}
                >
                    {crumbs.map((crumb, index) => (
                        <span key={crumb.id + "-" + index}>
                            {index > 0 && (
                                <ChevronRight size={14} aria-hidden="true" />
                            )}
                            <button
                                type="button"
                                className="text-button"
                                aria-current={
                                    index === crumbs.length - 1
                                        ? "page"
                                        : undefined
                                }
                                disabled={
                                    loading || index === crumbs.length - 1
                                }
                                onClick={() => openCrumb(index)}
                            >
                                {crumb.root ? t("My Drive") : crumb.name}
                            </button>
                        </span>
                    ))}
                </nav>
                <button
                    type="button"
                    className="text-button"
                    disabled={loading || !status?.connected}
                    onClick={() => void loadFolder(currentFolder.id)}
                >
                    {loading ? <Spinner /> : <RefreshCw size={16} />}
                    {t("Refresh")}
                </button>
            </div>

            <p className="management-caption google-destination">
                {t("Imports go to {destination}.", {
                    destination: destinationName,
                })}{" "}
                {t(
                    "Browsing is live and does not copy files. Import copies the selected file or folder into TGDrive.",
                )}
            </p>

            <ErrorNotice message={error} />
            {importStarted && (
                <p className="management-notice" role="status">
                    {t("Google Drive import started. Track it in Transfers.")}{" "}
                    <button
                        type="button"
                        className="inline-link"
                        onClick={onOpenTransfers}
                    >
                        {t("Transfers")}
                    </button>
                </p>
            )}

            {loading && items.length === 0 ? (
                <div className="loading-state" role="status">
                    <Spinner /> {t("Loading Google Drive…")}
                </div>
            ) : status && !status.connected ? (
                <div className="google-empty">
                    <Plug size={28} aria-hidden="true" />
                    <p>
                        {status.configured
                            ? t("Connect a Google Drive account first.")
                            : t(
                                  "Save your Google OAuth client ID and secret first.",
                              )}
                    </p>
                    <button
                        type="button"
                        className="primary-button"
                        onClick={onOpenConnections}
                    >
                        {t("Connections")}
                    </button>
                </div>
            ) : items.length === 0 && !error ? (
                <div className="google-empty" role="status">
                    <Folder size={28} aria-hidden="true" />
                    <p>{t("This Google Drive folder is empty.")}</p>
                </div>
            ) : (
                <>
                    <div className="google-file-head" aria-hidden="true">
                        <span>{t("Name")}</span>
                        <span>{t("Size")}</span>
                        <span>{t("Type")}</span>
                        <span>{t("Modified")}</span>
                        <span />
                    </div>
                    <ul
                        className="google-file-list"
                        aria-label={t("Google Drive files")}
                    >
                        {items.map((item) => {
                            const extension = item.export_name
                                ?.split(".")
                                .pop()
                                ?.toUpperCase();
                            return (
                                <li key={item.id} className="google-file-row">
                                    <div className="google-file-name">
                                        <span className="google-file-icon">
                                            <ItemIcon item={item} />
                                        </span>
                                        <span className="google-file-title">
                                            {item.is_folder ? (
                                                <button
                                                    type="button"
                                                    className="google-folder-button"
                                                    onClick={() =>
                                                        openFolder(item)
                                                    }
                                                >
                                                    {item.name}
                                                </button>
                                            ) : item.preview_kind ? (
                                                <button
                                                    type="button"
                                                    className="google-folder-button"
                                                    onClick={() =>
                                                        openPreview(item)
                                                    }
                                                >
                                                    {item.name}
                                                </button>
                                            ) : (
                                                <strong>{item.name}</strong>
                                            )}
                                            {(item.is_shortcut ||
                                                item.unsupported ||
                                                extension) && (
                                                <small>
                                                    {item.is_shortcut && (
                                                        <>
                                                            <Link2
                                                                size={12}
                                                                aria-hidden="true"
                                                            />{" "}
                                                            {t("Shortcut")}
                                                        </>
                                                    )}
                                                    {item.unsupported &&
                                                        (item.is_shortcut
                                                            ? " · "
                                                            : "") +
                                                            t("Unsupported")}
                                                    {extension &&
                                                        (item.is_shortcut ||
                                                        item.unsupported
                                                            ? " · "
                                                            : "") + extension}
                                                </small>
                                            )}
                                        </span>
                                    </div>
                                    <span className="google-file-meta">
                                        <span className="google-file-size">
                                            {item.size === null
                                                ? "—"
                                                : formatBytes(item.size)}
                                        </span>
                                        <span className="google-file-type">
                                            {t(googleDriveTypeKey(item))}
                                        </span>
                                        <span className="google-file-date">
                                            {formatDate(item.modified_time)}
                                        </span>
                                    </span>
                                    <span className="google-file-actions">
                                        {item.is_folder && (
                                            <button
                                                type="button"
                                                className="text-button"
                                                aria-label={
                                                    t("Open") + " " + item.name
                                                }
                                                onClick={() =>
                                                    openFolder(item)
                                                }
                                            >
                                                <FolderOpen size={16} />
                                                <span>{t("Open")}</span>
                                            </button>
                                        )}
                                        {!item.is_folder &&
                                            item.preview_kind && (
                                                <button
                                                    type="button"
                                                    className="text-button"
                                                    aria-label={
                                                        t("Open") +
                                                        " " +
                                                        item.name
                                                    }
                                                    onClick={() =>
                                                        openPreview(item)
                                                    }
                                                >
                                                    <Eye size={16} />
                                                    <span>{t("Open")}</span>
                                                </button>
                                            )}
                                        {!item.is_folder &&
                                            item.downloadable && (
                                                <a
                                                    className="text-button"
                                                    href={googleDriveDownloadUrl(
                                                        item.id,
                                                    )}
                                                    download
                                                    aria-label={
                                                        t("Download") +
                                                        " " +
                                                        item.name
                                                    }
                                                >
                                                    <Download size={16} />
                                                    <span>{t("Download")}</span>
                                                </a>
                                            )}
                                        <button
                                            type="button"
                                            className="text-button"
                                            disabled={
                                                item.unsupported ||
                                                Boolean(importingId)
                                            }
                                            aria-label={
                                                t("Import to TGDrive") +
                                                " " +
                                                item.name
                                            }
                                            onClick={() =>
                                                void importItem(item)
                                            }
                                        >
                                            {importingId === item.id ? (
                                                <Spinner />
                                            ) : (
                                                <Import size={16} />
                                            )}
                                            <span>
                                                {t("Import to TGDrive")}
                                            </span>
                                        </button>
                                    </span>
                                </li>
                            );
                        })}
                    </ul>
                    {nextPageToken && (
                        <div className="google-load-more">
                            <button
                                type="button"
                                className="secondary-button"
                                disabled={loadingMore}
                                onClick={() =>
                                    void loadFolder(
                                        currentFolder.id,
                                        nextPageToken,
                                    )
                                }
                            >
                                {loadingMore && <Spinner />}
                                {t("Load more")}
                            </button>
                        </div>
                    )}
                </>
            )}
            {previewItem && (
                <Modal
                    title={previewItem.name}
                    wide
                    onClose={() => setPreviewItem(null)}
                >
                    <div className="google-preview">
                        {previewError ? (
                            <div className="google-empty" role="alert">
                                <p>
                                    {t(
                                        "This preview could not be loaded. Try Again.",
                                    )}
                                </p>
                                <a
                                    className="secondary-button"
                                    href={googleDriveDownloadUrl(
                                        previewItem.id,
                                    )}
                                    download
                                >
                                    <Download size={16} /> {t("Download")}
                                </a>
                            </div>
                        ) : previewItem.preview_kind === "video" ? (
                            <video
                                key={previewItem.id}
                                src={googleDrivePreviewUrl(previewItem.id)}
                                controls
                                autoPlay
                                playsInline
                                preload="metadata"
                                onError={() => setPreviewError(true)}
                            />
                        ) : (
                            <img
                                key={previewItem.id}
                                src={googleDrivePreviewUrl(previewItem.id)}
                                alt={previewItem.name}
                                onError={() => setPreviewError(true)}
                            />
                        )}
                    </div>
                </Modal>
            )}
        </div>
    );
}
