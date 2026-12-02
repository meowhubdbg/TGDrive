import BrandLogo from "../shared/BrandLogo";
import GitHubMark from "../shared/GitHubMark";
import ThemeControl from "../shared/ThemeControl";
import {
    useCallback,
    useEffect,
    useLayoutEffect,
    useRef,
    useState,
    useSyncExternalStore,
    type FormEvent,
} from "react";
import {
    Star,
    FolderClosed,
    ArrowDownUp,
    ChartNoAxesCombined,
    Server,
    Database,
    Gauge,
    FolderPlus,
    FolderUp,
    HardDrive,
    Search,
    Trash2,
    Upload,
    Plus,
    Link,
    ChevronRight,
    BookOpen,
    X,
    Plug,
    Globe,
    Magnet,
    ShieldCheck,
    ShieldAlert,
    Menu,
    SlidersHorizontal,
    Cloud,
} from "lucide-react";
import { api, ApiError, errorMessage } from "../shared/api";
import {
    itemPath,
    formatBytes,
    setTimezone,
    type DriveItem,
    type Directory,
    type View,
} from "../shared/types";
import { transfers, type Transfer } from "../features/transfers/transfers";
import {
    transferFolderDestination,
    transferTaskId,
} from "../features/transfers/transferTasks";
import { needsDeviceUpload } from "../features/transfers/deviceUploadStatus";
import {
    createListingRefreshQueue,
    reconcileDirectory,
    reconcileDriveItems,
} from "../features/files/listingUpdates";
import { Modal, Spinner, ToastNotice as Toast } from "../shared/components";
import Login from "./Login";
import SharesView from "../features/shares/SharesView";
import StorageView from "../features/settings/StorageView";
import UploadSettings from "../features/settings/UploadSettings";
import SettingsManagement from "../features/settings/SettingsManagement";
import {
    googleDriveApi,
    googleDriveErrorMessage,
    googleDriveItem,
    type GoogleDriveStatus,
} from "../features/google-drive/googleDriveApi";
import "../features/google-drive/GoogleDrive.css";
import PerformanceSettings from "../features/performance/PerformanceSettings";
import Preloads from "../features/performance/Preloads";
import PerformancePanel from "../features/performance/PerformancePanel";
import FileBrowser from "../features/files/FileBrowser";
import { COMPACT_LAYOUT_QUERY } from "../shared/responsive";
import type { FileSort } from "../features/files/SortMenu";
import type { SortOrder } from "../features/files/fileSorting";
import ActionDialog, {
    type ActionDialogState,
} from "../features/files/ActionDialog";
import TransferPanel from "../features/transfers/TransferPanel";
import TransferHistory from "../features/transfers/TransferHistory";
import FolderUpload from "../features/transfers/FolderUpload";
import DeletionNotice from "../features/transfers/DeletionNotice";
import SidebarLogout from "./SidebarLogout";
import ChannelBackup from "../features/backup/ChannelBackup";
import DatabaseRestore, {
    DatabaseRestoreResult,
    type DatabaseRestoreState,
} from "../features/backup/DatabaseRestore";
import BotModeSettings from "../features/settings/BotModeSettings";
import { useManualRefresh } from "../shared/useManualRefresh";
import { startStatusPolling } from "./statusPolling";
import { t, useLanguage } from "../shared/i18n";
function getLocation() {
    const url = new URL(window.location.href);
    const path = url.searchParams.get("path") || "/";
    const requested = url.searchParams.get("view");
    const section = url.searchParams.get("section");
    const view: View = path.startsWith("/share_")
        ? "files"
        : path === "/trash"
          ? "trash"
          : [
                  "activity",
                  "starred",
                  "shares",
                  "google-drive",
                  "connections",
                  "storage",
                  "settings",
                  "preloads",
                  "performance",
              ].includes(requested || "")
            ? (requested as View)
            : "files";
    return {
        path,
        auth: url.searchParams.get("auth") || "",
        view,
        settingsSection: ["cache", "transfers", "regional"].includes(
            section || "",
        )
            ? section!
            : "cache",
        previewId: url.searchParams.get("preview") || "",
        highlightId:
            typeof window.history.state?.tgdriveHighlight === "string"
                ? window.history.state.tgdriveHighlight
                : "",
    };
}
const TOOL_VIEWS: View[] = [
    "performance",
    "preloads",
    "settings",
    "connections",
    "storage",
];
const ROOT_CRUMB = { path: "/", name: "My Files" };
const ADMIN_SETTING_TITLES: Record<string, string> = {
    cache: "Cache & preloading",
    transfers: "Uploads & Telegram",
    regional: "Regional settings",
};
function searchHistoryOffset() {
    const value = window.history.state?.tgdriveSearchOffset;
    return Number.isSafeInteger(value) && value >= 0 && value % 100 === 0
        ? value
        : 0;
}
export default function App() {
    useLanguage();
    const [location, setLocation] = useState(getLocation);
    const [toolsOpen, setToolsOpen] = useState(() =>
        TOOL_VIEWS.includes(location.view),
    );
    useEffect(() => {
        setToolsOpen(TOOL_VIEWS.includes(location.view));
    }, [location.view, location.settingsSection]);
    const [authenticated, setAuthenticated] = useState<boolean | null>(null);
    const [databaseRestore, setDatabaseRestore] =
        useState<DatabaseRestoreState>({ phase: "idle" });
    const databaseRestorePhase = useRef<DatabaseRestoreState["phase"]>("idle");
    const [admissionPaused, setAdmissionPaused] = useState(false);
    const databaseRestoreChanged = useCallback(
        (state: DatabaseRestoreState) => {
            databaseRestorePhase.current = state.phase;
            setDatabaseRestore(state);
            if (state.phase !== "idle") setAdmissionPaused(true);
        },
        [],
    );
    useEffect(() => {
        if (databaseRestore.phase !== "restoring") return;
        const beforeUnload = (event: BeforeUnloadEvent) => {
            event.preventDefault();
            event.returnValue = "";
        };
        window.addEventListener("beforeunload", beforeUnload);
        return () => window.removeEventListener("beforeunload", beforeUnload);
    }, [databaseRestore.phase]);
    useEffect(() => {
        if (
            databaseRestore.phase === "restored" ||
            databaseRestore.phase === "restart_required"
        )
            document.getElementById("main-content")?.focus();
    }, [databaseRestore.phase]);
    const [telegramWarning, setTelegramWarning] = useState("");
    const [config, setConfig] = useState<{
        max_file_size: number;
        demo_data?: boolean;
        demo_mode?: boolean;
        demo_read_only?: boolean;
        demo_admin?: boolean;
        recovery_only?: boolean;
    }>({ max_file_size: 0, recovery_only: false });
    const demoReadOnly = Boolean(config.demo_read_only ?? config.demo_mode);
    const [configLoad, setConfigLoad] = useState<"loading" | "ready" | "error">(
        "loading",
    );
    const [configError, setConfigError] = useState("");
    const [configReady, setConfigReady] = useState(false);
    const configGeneration = useRef(0);
    const loadConfig = useCallback(async () => {
        const generation = ++configGeneration.current;
        // Refreshing the same session must not unmount unsaved settings drafts.
        setConfigLoad((current) => (current === "ready" ? current : "loading"));
        setConfigError("");
        try {
            const value = await api.config();
            if (generation !== configGeneration.current) return;
            setConfig(value);
            setTimezone(value.timezone || "Asia/Kolkata");
            setConfigLoad("ready");
            setConfigReady(true);
        } catch (cause) {
            if (generation !== configGeneration.current) return;
            setConfigError(errorMessage(cause));
            setConfigLoad("error");
        }
    }, []);
    const [directory, setDirectory] = useState<Directory>({ contents: {} });
    const [loading, setLoading] = useState(true);
    const [loadError, setLoadError] = useState("");
    const [refresh, setRefresh] = useState(0);
    const [metadataRefresh, setMetadataRefresh] = useState(0);
    const [dialog, setDialog] = useState<ActionDialogState | null>(null);
    const [googleStatus, setGoogleStatus] = useState<GoogleDriveStatus | null>(
        null,
    );
    const [googleUploadConfirm, setGoogleUploadConfirm] = useState<{
        files: File[];
        folderId: string;
    } | null>(null);
    const [googleUploading, setGoogleUploading] = useState(false);
    const [oauthResult] = useState(
        () => new URLSearchParams(window.location.search).get("google") || "",
    );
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
    const [demoFilesReadOnly, setDemoFilesReadOnly] = useState(false);
    const [query, setQuery] = useState("");
    const [scopedQuery, setScopedQuery] = useState("");
    const [searchOffset, setSearchOffset] = useState(searchHistoryOffset);
    const [searchSort, setSearchSort] = useState<FileSort>("name");
    const [searchOrder, setSearchOrder] = useState<SortOrder>("asc");
    const [searchMore, setSearchMore] = useState(false);
    const [searchItems, setSearchItems] = useState<DriveItem[]>([]);
    const [nextSearchOffset, setNextSearchOffset] = useState<number | null>(
        null,
    );
    const searchInput = useRef<HTMLInputElement>(null);
    const searchTrigger = useRef<HTMLButtonElement>(null);
    const [searchExpanded, setSearchExpanded] = useState(false);
    const requestedSearchFocus = useRef<{ select: boolean } | null>(null);
    const revealSearch = useCallback((select = false) => {
        setSearchExpanded(true);
        const input = searchInput.current;
        if (input && input.getClientRects().length) {
            input.focus();
            if (select) input.select();
        } else requestedSearchFocus.current = { select };
    }, []);
    const searchTimer = useRef<ReturnType<typeof setTimeout> | undefined>(
        undefined,
    );
    const searchComposing = useRef(false);
    const ownSearchNavigation = useRef<string | null>(null);
    const searchOrigin = useRef<string | null>(
        typeof window.history.state?.tgdriveSearchOrigin === "string"
            ? window.history.state.tgdriveSearchOrigin
            : null,
    );
    const lastFolder = useRef("/");
    const [toast, setToast] = useState<{
        message: string;
        error: boolean;
    } | null>(null);
    const [newOpen, setNewOpen] = useState(false);
    useEffect(() => {
        if (!newOpen) return;
        const menu = document.getElementById("new-menu");
        const trigger = document.activeElement;
        const buttons = () =>
            Array.from(
                menu?.querySelectorAll<HTMLButtonElement>(
                    "button:not(:disabled)",
                ) || [],
            );
        buttons()[0]?.focus();
        const keydown = (event: KeyboardEvent) => {
            if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                setNewOpen(false);
                if (trigger instanceof HTMLElement) trigger.focus();
                return;
            }
            if (!menu?.contains(event.target as Node)) return;
            if (event.key === "Tab") {
                setNewOpen(false);
                if (trigger instanceof HTMLElement) trigger.focus();
                return;
            }
            const actions = buttons();
            const current = actions.indexOf(
                document.activeElement as HTMLButtonElement,
            );
            let next = current;
            if (event.key === "ArrowDown")
                next = (current + 1) % actions.length;
            else if (event.key === "ArrowUp")
                next = (current + actions.length - 1) % actions.length;
            else if (event.key === "Home") next = 0;
            else if (event.key === "End") next = actions.length - 1;
            else return;
            event.preventDefault();
            actions[next]?.focus();
        };
        document.addEventListener("keydown", keydown, true);
        return () => document.removeEventListener("keydown", keydown, true);
    }, [newOpen]);
    const [mobileNav, setMobileNav] = useState(false);
    useEffect(() => {
        if (!mobileNav) return;
        const navigation = document.getElementById("drive-navigation");
        const opener = document.getElementById("navigation-toggle");
        if (navigation) navigation.scrollTop = 0;
        const controls = () =>
            Array.from(
                navigation?.querySelectorAll<HTMLElement>(
                    "a[href],button:not(:disabled),summary",
                ) || [],
            ).filter((element) => element.getClientRects().length > 0);
        (
            navigation?.querySelector<HTMLElement>('[aria-current="page"]') ||
            controls()[0]
        )?.focus();
        const keydown = (event: KeyboardEvent) => {
            if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                setMobileNav(false);
            } else if (event.key === "Tab") {
                const available = controls();
                const first = available[0],
                    last = available.at(-1);
                if (
                    event.shiftKey &&
                    (document.activeElement === first ||
                        !navigation?.contains(document.activeElement))
                ) {
                    event.preventDefault();
                    last?.focus();
                } else if (
                    !event.shiftKey &&
                    (document.activeElement === last ||
                        !navigation?.contains(document.activeElement))
                ) {
                    event.preventDefault();
                    first?.focus();
                }
            }
        };
        document.addEventListener("keydown", keydown, true);
        return () => {
            document.removeEventListener("keydown", keydown, true);
            if (opener?.isConnected) opener.focus({ preventScroll: true });
        };
    }, [mobileNav]);

    const [mobile, setMobile] = useState(
        () => window.matchMedia(COMPACT_LAYOUT_QUERY).matches,
    );
    useEffect(() => {
        const media = window.matchMedia(COMPACT_LAYOUT_QUERY);
        const update = () => {
            setMobile(media.matches);
            if (!media.matches) setMobileNav(false);
        };
        media.addEventListener("change", update);
        return () => media.removeEventListener("change", update);
    }, []);
    const [crumbs, setCrumbs] = useState([ROOT_CRUMB]);
    const [shareRoot, setShareRoot] = useState("");
    const fileInput = useRef<HTMLInputElement>(null);
    const folderInput = useRef<HTMLInputElement>(null);
    const [folderSupported] = useState(
        () => "webkitdirectory" in document.createElement("input"),
    );
    const folderDestination = useRef({ path: "/", name: t("My Files") });
    const [folderSelection, setFolderSelection] = useState<{
        files: File[];
        destination: string;
        name: string;
    } | null>(null);
    const names = useRef(new Map([["/", "My Files"]]));
    const currentPath = location.path;
    const isPublic = currentPath.startsWith("/share_");
    const isSearch = currentPath.startsWith("/search_");
    const view = location.view;
    const isGoogle = view === "google-drive" && !isPublic;
    const googleKind: "files" | "starred" | "trash" =
        currentPath === "/gtrash"
            ? "trash"
            : currentPath === "/gstarred"
              ? "starred"
              : "files";
    const googleFolderId =
        googleKind === "files"
            ? currentPath.split("/").filter(Boolean).at(-1) || "root"
            : "root";
    const searchLabel =
        view === "files"
            ? t("Search Files and Folders")
            : view === "trash"
              ? t("Search Trash")
              : view === "starred"
                ? t("Search Starred")
                : view === "activity"
                  ? t("Search Transfers")
                  : view === "shares"
                    ? t("Search Shared Links")
                    : view === "preloads"
                      ? t("Search cached files")
                      : view === "google-drive"
                        ? t("Search Google Drive")
                        : "";
    useLayoutEffect(() => {
        const requested = requestedSearchFocus.current;
        const input = searchInput.current;
        if (!requested || !input?.getClientRects().length) return;
        requestedSearchFocus.current = null;
        input.focus();
        if (requested.select) input.select();
    }, [searchExpanded, mobile, query, searchLabel]);
    const isFiles =
        view === "files" ||
        view === "trash" ||
        view === "starred" ||
        view === "google-drive";
    const listingKey = JSON.stringify([
        authenticated,
        view,
        currentPath,
        location.auth,
        isSearch ? searchOffset : 0,
        isSearch ? searchSort : "",
        isSearch ? searchOrder : "",
        ["trash", "starred", "google-drive"].includes(view) ? scopedQuery : "",
    ]);
    const loadedListing = useRef<string | null>(null);
    const listingRefresh = useRef<ReturnType<
        typeof createListingRefreshQueue
    > | null>(null);
    const workspace = useRef<HTMLElement>(null);
    useLayoutEffect(() => {
        if (workspace.current) workspace.current.scrollTop = 0;
    }, [currentPath, view, location.settingsSection, searchOffset]);
    const items = useSyncExternalStore(transfers.subscribe, transfers.snapshot);
    const deletionProgress = useSyncExternalStore(
        transfers.subscribe,
        transfers.deletionSnapshot,
    );
    const activeCount = new Set(
        items
            .filter(
                (item) =>
                    !["completed", "error", "cancelled"].includes(item.state),
            )
            .map(transferTaskId),
    ).size;
    const mobileUploadIssues = items.some(
        (item) =>
            item.initiatedHere &&
            ["error", "awaiting_file"].includes(item.state),
    );
    const mobileActiveCount = new Set(
        items
            .filter(
                (item) =>
                    ![
                        "completed",
                        "error",
                        "cancelled",
                        "awaiting_file",
                    ].includes(item.state),
            )
            .map(transferTaskId),
    ).size;
    const deviceUploadPending =
        authenticated === true && !isPublic && items.some(needsDeviceUpload);
    useEffect(() => {
        if (!deviceUploadPending) return;
        const beforeUnload = (event: BeforeUnloadEvent) => {
            event.preventDefault();
            event.returnValue = "";
        };
        window.addEventListener("beforeunload", beforeUnload);
        return () => window.removeEventListener("beforeunload", beforeUnload);
    }, [deviceUploadPending]);
    const notify = useCallback(
        (message: string, error = false) => setToast({ message, error }),
        [],
    );
    const endSession = useCallback(() => {
        setConfig((value) => ({
            ...value,
            demo_read_only: Boolean(value.demo_mode),
            demo_admin: false,
        }));
        setAuthenticated(false);
        setDialog(null);
        setFolderSelection(null);
        setDemoFilesReadOnly(false);
        setConfigLoad("loading");
        setConfigReady(false);
        void loadConfig();
    }, [loadConfig]);
    const listingRefreshAction = useManualRefresh(notify);
    useEffect(() => {
        if (
            !deletionProgress.completed ||
            deletionProgress.jobs.some(
                (job) =>
                    ![
                        "completed",
                        "cancelled",
                        "error",
                        "failed",
                        "interrupted",
                    ].includes(job.status),
            )
        )
            return;
        notify(
            t("Permanently deleted ") +
                deletionProgress.completed +
                (deletionProgress.completed === 1 ? t(" item.") : t(" items.")),
        );
        // Acknowledge the result once so later polls and page changes cannot replay it.
        transfers.dismissDeletionResult();
    }, [deletionProgress, notify]);
    const reload = useCallback(() => setRefresh((value) => value + 1), []);
    const invalidateMetadata = useCallback(() => {
        names.current = new Map([["/", "My Files"]]);
        setMetadataRefresh((value) => value + 1);
    }, []);
    const reloadMetadata = useCallback(() => {
        invalidateMetadata();
        reload();
    }, [invalidateMetadata, reload]);
    const navigate = useCallback(
        (
            path: string,
            view: View = "files",
            auth = "",
            replace = false,
            state: Record<string, unknown> = {},
            settingsSection = "cache",
        ) => {
            clearTimeout(searchTimer.current);
            const params = new URLSearchParams();
            if (path !== "/") params.set("path", path);
            if (view !== "files" && view !== "trash") params.set("view", view);
            if (view === "settings") params.set("section", settingsSection);
            if (auth) params.set("auth", auth);
            const target = "/" + (params.size ? "?" + params.toString() : "");
            if (replace) window.history.replaceState(state, "", target);
            else window.history.pushState(state, "", target);
            setLocation(getLocation());
            setDialog(null);
            setNewOpen(false);
            setMobileNav(false);
        },
        [],
    );
    useEffect(() => {
        const pop = () => {
            clearTimeout(searchTimer.current);
            ownSearchNavigation.current = null;
            searchOrigin.current =
                typeof window.history.state?.tgdriveSearchOrigin === "string"
                    ? window.history.state.tgdriveSearchOrigin
                    : null;
            setSearchOffset(searchHistoryOffset());
            setLocation(getLocation());
            setDialog(null);
        };
        window.addEventListener("popstate", pop);
        return () => window.removeEventListener("popstate", pop);
    }, []);
    useEffect(() => {
        setConfigLoad("loading");
        setConfigReady(false);
        void loadConfig();
        return () => {
            ++configGeneration.current;
        };
    }, [isPublic, loadConfig]);
    useEffect(() => {
        if (isPublic) {
            setAuthenticated(false);
            return;
        }
        void api
            .session()
            .then((result) => setAuthenticated(result.authenticated))
            .catch(() => setAuthenticated(false));
    }, [isPublic]);
    useEffect(() => {
        if (databaseRestore.phase !== "idle") return;
        if (authenticated !== true || isPublic) {
            setAdmissionPaused(false);
            setTelegramWarning("");
            return;
        }
        return startStatusPolling((status) => {
            setAdmissionPaused(
                Boolean(status.admission_paused || status.restart_required),
            );
            setTelegramWarning(
                status.telegram_issues?.[0]?.detail ||
                    (status.telegram_ready === false &&
                    !status.demo &&
                    !status.recovery_only
                        ? t(
                              "No usable Telegram account is connected. Open Connections and Refresh to check bot tokens, Premium sessions and channel permissions. Existing files and saved upload progress are preserved.",
                          )
                        : ""),
            );
        });
    }, [authenticated, isPublic, databaseRestore.phase]);
    useEffect(() => {
        const saved = (event: Event) => {
            const detail = (
                event as CustomEvent<{
                    admission_paused?: boolean;
                    restart_required?: boolean;
                }>
            ).detail;
            setAdmissionPaused(
                Boolean(detail?.admission_paused || detail?.restart_required),
            );
            setNewOpen(false);
        };
        const required = () => {
            setAdmissionPaused(true);
            setNewOpen(false);
        };
        window.addEventListener("tgdrive:settings-saved", saved);
        window.addEventListener("tgdrive:restart-required", required);
        return () => {
            window.removeEventListener("tgdrive:settings-saved", saved);
            window.removeEventListener("tgdrive:restart-required", required);
        };
    }, []);
    useEffect(() => {
        transfers.setAdmissionPaused(admissionPaused);
    }, [admissionPaused]);
    useEffect(() => {
        transfers.setEnabled(
            authenticated === true &&
                !isPublic &&
                !config.recovery_only &&
                databaseRestore.phase === "idle",
        );
        return () => transfers.setEnabled(false);
    }, [authenticated, isPublic, config.recovery_only, databaseRestore.phase]);
    useEffect(() => {
        const expired = () => {
            // Restoring revokes sessions before its response arrives. Preserve
            // the outcome and restart instructions instead of showing Login.
            if (databaseRestorePhase.current !== "idle") return;
            endSession();
            notify(t("Your session expired. Log in to continue."), true);
        };
        window.addEventListener("tgdrive:auth-required", expired);
        window.addEventListener("tgdrive:files-changed", reload);
        return () => {
            window.removeEventListener("tgdrive:auth-required", expired);
            window.removeEventListener("tgdrive:files-changed", reload);
        };
    }, [endSession, notify, reload]);
    useEffect(() => {
        const refused = () => {
            setDialog(null);
            setFolderSelection(null);
            setNewOpen(false);
            setDemoFilesReadOnly(true);
        };
        window.addEventListener("tgdrive:demo-files-read-only", refused);
        return () =>
            window.removeEventListener("tgdrive:demo-files-read-only", refused);
    }, []);
    useEffect(() => {
        if (ownSearchNavigation.current === currentPath) {
            ownSearchNavigation.current = null;
        } else {
            setQuery(isSearch ? currentPath.slice(8) : "");
            setScopedQuery("");
            setSearchExpanded(false);
        }
        if (!isSearch && !isPublic && view === "files")
            lastFolder.current = currentPath;
    }, [isSearch, currentPath, isPublic, view]);
    useEffect(() => {
        if (!isSearch) return;
        window.history.replaceState(
            { ...window.history.state, tgdriveSearchOffset: searchOffset },
            "",
            window.location.href,
        );
    }, [isSearch, searchOffset]);
    useEffect(() => {
        const shortcut = (event: KeyboardEvent) => {
            if (
                isPublic ||
                !searchLabel ||
                authenticated !== true ||
                document.querySelector("dialog[open]")
            )
                return;
            const target = event.target as HTMLElement | null;
            const editing = target?.closest(
                "input,textarea,select,[contenteditable=true]",
            );
            const command =
                (event.ctrlKey || event.metaKey) &&
                !event.altKey &&
                event.key.toLowerCase() === "k";
            const slash =
                event.key === "/" &&
                !event.ctrlKey &&
                !event.metaKey &&
                !event.altKey;
            if (
                (!command && !slash) ||
                (editing && !(command && target === searchInput.current))
            )
                return;
            event.preventDefault();
            revealSearch(command);
        };
        window.addEventListener("keydown", shortcut);
        return () => {
            clearTimeout(searchTimer.current);
            window.removeEventListener("keydown", shortcut);
        };
    }, [authenticated, isPublic, searchLabel, revealSearch]);
    useEffect(() => {
        listingRefresh.current?.request();
    }, [refresh]);
    useEffect(() => {
        if (
            databaseRestore.phase !== "idle" ||
            config.recovery_only ||
            (!authenticated && !isPublic) ||
            !isFiles
        ) {
            loadedListing.current = null;
            setLoading(false);
            return;
        }
        const controller = new AbortController();
        // Keep the current table mounted when uploads update the same listing.
        let retryTimer: ReturnType<typeof setTimeout> | undefined;
        const retryNotice = t(
            "Could not update your files. Retrying automatically.",
        );
        const queue = createListingRefreshQueue(async () => {
            clearTimeout(retryTimer);
            const background = loadedListing.current === listingKey;
            if (!background) loadedListing.current = null;
            setLoading(!background);
            setLoadError("");
            const resultPromise = isGoogle
                ? (async () => {
                      if (demoReadOnly)
                          throw Object.assign(
                              new Error(
                                  t(
                                      "Google Drive is unavailable in the read-only demo.",
                                  ),
                              ),
                              { code: "DEMO_MODE_READ_ONLY" },
                          );
                      const status = await googleDriveApi.status(
                          controller.signal,
                      );
                      if (!controller.signal.aborted) setGoogleStatus(status);
                      if (!status.connected)
                          return {
                              data: {
                                  name: "Google Drive",
                                  contents: {},
                              } as Directory,
                              auth_home_path: undefined,
                          };
                      const page = await googleDriveApi.files(googleFolderId, {
                          query: scopedQuery,
                          view: googleKind,
                          allItems: true,
                          signal: controller.signal,
                      });
                      const parentPath =
                          googleKind === "files" && !scopedQuery
                              ? currentPath
                              : "/";
                      let name =
                          googleKind === "trash"
                              ? t("Trash")
                              : googleKind === "starred"
                                ? t("Starred")
                                : currentPath === "/"
                                  ? "Google Drive"
                                  : names.current.get(currentPath) || "";
                      if (!name && googleFolderId !== "root") {
                          try {
                              const meta = await googleDriveApi.metadata(
                                  googleFolderId,
                                  controller.signal,
                              );
                              name = meta.name;
                          } catch {
                              name = t("Folder");
                          }
                      }
                      return {
                          data: {
                              name,
                              contents: Object.fromEntries(
                                  page.items.map((item) => [
                                      item.id,
                                      googleDriveItem(item, parentPath),
                                  ]),
                              ),
                          } as Directory,
                          auth_home_path: undefined,
                      };
                  })()
                : view === "starred"
                  ? api.starred(scopedQuery, controller.signal)
                  : view === "trash"
                    ? api.trash(scopedQuery, controller.signal)
                    : isSearch && !isPublic
                      ? api
                            .search(
                                currentPath.slice(8),
                                searchOffset,
                                searchSort === "modified" ? "date" : searchSort,
                                controller.signal,
                                searchOrder,
                            )
                            .then((result) => {
                                if (!controller.signal.aborted) {
                                    setSearchMore(result.has_more);
                                    setNextSearchOffset(result.next_offset);
                                    setSearchItems((previous) =>
                                        reconcileDriveItems(
                                            previous,
                                            result.items,
                                        ),
                                    );
                                    if (
                                        !result.items.length &&
                                        searchOffset > 0
                                    )
                                        setSearchOffset(0);
                                }
                                return {
                                    data: {
                                        name: t("Search Results"),
                                        contents: Object.fromEntries(
                                            result.items.map((item) => [
                                                item.id,
                                                item,
                                            ]),
                                        ),
                                    } as Directory,
                                    auth_home_path: undefined,
                                };
                            })
                      : api.directory(
                            currentPath,
                            location.auth,
                            controller.signal,
                        );
            return await resultPromise
                .then((result) => {
                    if (controller.signal.aborted) return false;
                    loadedListing.current = listingKey;
                    setToast((current) =>
                        current?.message === retryNotice ? null : current,
                    );
                    setDirectory((previous) =>
                        reconcileDirectory(previous, result.data),
                    );
                    setShareRoot(result.auth_home_path || "");
                    const name = result.data.name;
                    if (name && names.current.get(currentPath) !== name) {
                        names.current.set(currentPath, name);
                        setCrumbs((previous) =>
                            previous.map((crumb) =>
                                crumb.path === currentPath
                                    ? { ...crumb, name }
                                    : crumb,
                            ),
                        );
                    }
                    return true;
                })
                .catch((error) => {
                    if (controller.signal.aborted) return false;
                    if (error.name !== "AbortError") {
                        if (
                            background &&
                            (!error.status ||
                                error.status === 408 ||
                                error.status === 429 ||
                                error.status >= 500)
                        ) {
                            notify(retryNotice, true);
                            retryTimer = setTimeout(reload, 3000);
                            return false;
                        }
                        loadedListing.current = null;
                        if (isSearch) {
                            setSearchItems([]);
                            setSearchMore(false);
                            setNextSearchOffset(null);
                        }
                        setLoadError(
                            isPublic &&
                                (error.status === 401 || error.status === 403)
                                ? t(
                                      "This link has expired, was revoked, or is not valid. Ask the owner for a new link.",
                                  )
                                : isGoogle
                                  ? googleDriveErrorMessage(error)
                                  : errorMessage(error),
                        );
                        setDirectory({ contents: {} });
                    }
                    return false;
                })
                .finally(() => {
                    if (!controller.signal.aborted) setLoading(false);
                });
        });
        listingRefresh.current = queue;
        queue.request();
        return () => {
            controller.abort();
            queue.dispose();
            if (listingRefresh.current === queue) listingRefresh.current = null;
            clearTimeout(retryTimer);
        };
    }, [
        authenticated,
        isPublic,
        isFiles,
        isSearch,
        currentPath,
        location.auth,
        searchOffset,
        searchSort,
        searchOrder,
        scopedQuery,
        listingKey,
        notify,
        config.recovery_only,
        databaseRestore.phase,
        reload,
        isGoogle,
        googleFolderId,
        googleKind,
        demoReadOnly,
    ]);
    useEffect(() => {
        if (
            config.recovery_only ||
            databaseRestore.phase !== "idle" ||
            (!authenticated && !isPublic) ||
            !isFiles ||
            isSearch ||
            view === "trash" ||
            view === "starred"
        )
            return;
        const controller = new AbortController();
        if (isGoogle) {
            if (googleKind !== "files" || scopedQuery) {
                setCrumbs([]);
                return () => controller.abort();
            }
            const segments = currentPath.split("/").filter(Boolean);
            const paths = segments.map(
                (_, index) => "/" + segments.slice(0, index + 1).join("/"),
            );
            void Promise.all(
                paths.map(async (path, index) => {
                    let name = names.current.get(path);
                    if (!name) {
                        try {
                            const meta = await googleDriveApi.metadata(
                                segments[index],
                                controller.signal,
                            );
                            name = meta.name;
                            names.current.set(path, name);
                        } catch {
                            name = t("Folder");
                        }
                    }
                    return { path, name };
                }),
            ).then((items) => {
                if (!controller.signal.aborted)
                    setCrumbs([{ path: "/", name: "Google Drive" }, ...items]);
            });
            return () => controller.abort();
        }
        const realPath = isPublic
            ? "/" + currentPath.slice(7).replace(/^\/+/, "")
            : currentPath;
        const segments = realPath.split("/").filter(Boolean);
        let start = 0;
        const base = [ROOT_CRUMB];
        if (isPublic) {
            const root = shareRoot || realPath;
            start = root.split("/").filter(Boolean).length;
            base[0] = {
                path: "/share_" + root.replace(/^\/+/, ""),
                name: t("Shared Files"),
            };
        }
        const paths = segments
            .map((_, index) => "/" + segments.slice(0, index + 1).join("/"))
            .slice(start);
        void Promise.all(
            paths.map(async (path) => {
                const navPath = isPublic ? "/share_" + path.slice(1) : path;
                let name = names.current.get(navPath);
                // The listing request already supplies the current folder's name.
                if (navPath === currentPath)
                    return { path: navPath, name: name || t("Folder") };
                if (!name) {
                    try {
                        const result = await api.directory(
                            navPath,
                            location.auth,
                            controller.signal,
                        );
                        if (controller.signal.aborted) return;
                        name = result.data.name || t("Folder");
                        names.current.set(navPath, name);
                    } catch {
                        name = t("Folder");
                    }
                }
                return { path: navPath, name };
            }),
        ).then((result) => {
            if (!controller.signal.aborted)
                setCrumbs([
                    ...base,
                    ...result
                        .filter((item) => item !== undefined)
                        .map((crumb) => ({
                            ...crumb,
                            name: names.current.get(crumb.path) || crumb.name,
                        })),
                ]);
        });
        return () => {
            controller.abort();
        };
    }, [
        currentPath,
        authenticated,
        isPublic,
        isSearch,
        isFiles,
        view,
        shareRoot,
        config.recovery_only,
        databaseRestore.phase,
        location.auth,
        metadataRefresh,
    ]);
    useEffect(() => {
        if (
            !location.previewId ||
            loading ||
            (view !== "files" && view !== "google-drive")
        )
            return;
        const item = directory.contents[location.previewId];
        if (item?.type === "file") setDialog({ type: "preview", item });
    }, [location.previewId, directory.contents, loading, view]);
    const closeDialog = () => {
        if (dialog?.type !== "preview") {
            if (
                dialog &&
                !["url", "torrent", "prepare", "archive", "extract"].includes(
                    dialog.type,
                )
            )
                reloadMetadata();
            setDialog(null);
            return;
        }
        setDialog(null);
        if (window.history.state?.tgdrivePreview) {
            window.history.back();
        } else {
            const url = new URL(window.location.href);
            url.searchParams.delete("preview");
            window.history.replaceState({}, "", url.pathname + url.search);
            setLocation(getLocation());
        }
    };
    const title =
        view === "starred"
            ? t("Starred")
            : view === "preloads"
              ? t("Preloads")
              : view === "performance"
                ? t("Performance")
                : view === "trash"
                  ? t("Trash")
                  : view === "activity"
                    ? t("Transfers")
                    : view === "shares"
                      ? t("Shared Links")
                      : view === "google-drive"
                        ? googleKind === "trash"
                            ? t("Trash")
                            : googleKind === "starred"
                              ? t("Starred")
                              : scopedQuery
                                ? t("Search Results")
                                : currentPath === "/"
                                  ? "Google Drive"
                                  : directory.name || t("Folder")
                        : view === "connections"
                          ? t("Connections")
                          : view === "storage"
                            ? t("Storage & Backups")
                            : view === "settings"
                              ? t(
                                    ADMIN_SETTING_TITLES[
                                        location.settingsSection
                                    ] || "Settings",
                                )
                              : isSearch
                                ? t("Search Results")
                                : isPublic
                                  ? directory.name && directory.name !== "/"
                                      ? directory.name
                                      : t("Shared Files")
                                  : currentPath === "/"
                                    ? t("My Files")
                                    : directory.name || t("Folder");
    useEffect(() => {
        document.title =
            (config.recovery_only ? t("Storage recovery") : title) +
            " · TGDrive";
    }, [title, config.recovery_only]);
    const destination = isSearch || view === "trash" ? "/" : currentPath;
    const googleUpload = async (
        files: File[],
        folderId = googleFolderId,
        allowPublicExposure = false,
    ) => {
        if (!files.length || googleUploading) return;
        if (googleKind !== "files" || scopedQuery) {
            notify(t("Open a Google Drive folder before uploading."), true);
            return;
        }
        setGoogleUploading(true);
        try {
            const count = await googleDriveApi.uploadFiles(
                folderId,
                files,
                undefined,
                allowPublicExposure,
            );
            notify(t("{count} file(s) uploaded to Google Drive.", { count }));
            reloadMetadata();
        } catch (error) {
            if (
                error instanceof ApiError &&
                error.code ===
                    "GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED" &&
                !allowPublicExposure
            )
                setGoogleUploadConfirm({ files, folderId });
            else notify(googleDriveErrorMessage(error), true);
        } finally {
            setGoogleUploading(false);
        }
    };
    useEffect(() => {
        if (!googleUploading) return;
        const warn = (event: BeforeUnloadEvent) => event.preventDefault();
        window.addEventListener("beforeunload", warn);
        return () => window.removeEventListener("beforeunload", warn);
    }, [googleUploading]);
    const addFiles = (files: File[]) => {
        if (!authenticated || isPublic) return;
        if (isGoogle) {
            setNewOpen(false);
            void googleUpload(files);
            return;
        }
        if (admissionPaused) {
            notify(
                t(
                    "Restart TGDrive to apply the saved connection changes before uploading.",
                ),
                true,
            );
            return;
        }
        const rejected = transfers.add(
            files,
            destination,
            config.max_file_size || Number.MAX_SAFE_INTEGER,
        );
        if (rejected.length) notify(rejected.join("; "), true);
        setNewOpen(false);
    };
    const pickFiles = () => {
        setNewOpen(false);
        if (isGoogle) {
            if (googleKind !== "files" || scopedQuery)
                notify(t("Open a Google Drive folder before uploading."), true);
            else fileInput.current?.click();
            return;
        }
        if (admissionPaused) {
            notify(
                t(
                    "Restart TGDrive to apply the saved connection changes before uploading.",
                ),
                true,
            );
            return;
        }
        if (destination !== currentPath)
            notify(t("Files will be uploaded to My Files."));
        fileInput.current?.click();
    };
    const pickFolder = () => {
        if (!authenticated || isPublic) return;
        if (isGoogle) {
            setNewOpen(false);
            if (googleKind !== "files" || scopedQuery)
                notify(t("Open a Google Drive folder before uploading."), true);
            else folderInput.current?.click();
            return;
        }
        if (admissionPaused) {
            notify(
                t(
                    "Restart TGDrive to apply the saved connection changes before uploading.",
                ),
                true,
            );
            return;
        }
        setNewOpen(false);
        folderDestination.current = {
            path: destination,
            name:
                destination === currentPath && view === "files" && !isSearch
                    ? title
                    : t("My Files"),
        };
        if (!folderSupported) {
            setFolderSelection({
                files: [],
                destination,
                name: folderDestination.current.name,
            });
            return;
        }
        folderInput.current?.click();
    };
    const locateTransfer = async (item: Transfer, folder = false) => {
        if (item.state !== "completed") return;
        try {
            const destination = folder
                ? transferFolderDestination(item)
                : item.destination;
            const target = await api.transferLocation(
                folder ? undefined : item.jobId,
                destination,
                !folder &&
                    !["torrent", "extract"].includes(item.kind || "") &&
                    item.state === "completed",
            );
            if (!target.available || !target.folder_path) {
                notify(
                    target.reason || t("Location is no longer available"),
                    true,
                );
                return;
            }
            let parent = target.folder_path;
            let highlight = target.item_id || "";
            if (folder && parent !== "/") {
                highlight = parent.split("/").pop() || "";
                parent = parent.slice(0, parent.lastIndexOf("/")) || "/";
            }
            navigate(parent, "files", "", false, {
                tgdriveHighlight: highlight,
                tgdriveReveal: true,
            });
        } catch (cause) {
            notify(errorMessage(cause), true);
        }
    };
    const open = (item: DriveItem) => {
        if (item.type === "folder") {
            const path = isPublic
                ? "/share_" + itemPath(item).replace(/^\/+/, "")
                : itemPath(item);
            names.current.set(path, item.name);
            navigate(path, isGoogle ? "google-drive" : "files", location.auth);
        } else {
            const url = new URL(window.location.href);
            url.searchParams.set("preview", item.id);
            window.history.pushState(
                { ...window.history.state, tgdrivePreview: true },
                "",
                url.pathname + url.search,
            );
            setLocation(getLocation());
            setDialog({ type: "preview", item });
        }
    };
    const action = async (
        type: "trash" | "restore" | "delete",
        targets: DriveItem[],
        allowPublic = false,
    ) => {
        if (isGoogle) {
            try {
                const ids = targets.map((item) => item.id);
                if (type === "trash") await googleDriveApi.trash(ids);
                else if (type === "restore")
                    await googleDriveApi.restore(ids, allowPublic);
                else await googleDriveApi.deletePermanently(ids);
                notify(
                    type === "trash"
                        ? t("Moved to trash. Public access has been removed.")
                        : type === "restore"
                          ? t("Restored to your drive.")
                          : t("Deleted permanently."),
                );
                reloadMetadata();
            } catch (error) {
                if (
                    type === "restore" &&
                    error instanceof ApiError &&
                    error.code.includes("PUBLIC_EXPOSURE")
                )
                    setDialog({ type: "restore", items: targets });
                else if (type !== "delete" && !allowPublic)
                    notify(googleDriveErrorMessage(error), true);
                reloadMetadata();
                throw error;
            }
            return;
        }
        try {
            const response = await api.bulk(
                targets.map(itemPath),
                type,
                allowPublic,
            );
            if (type === "delete") {
                const accepted = new Set(
                    (response.results || [])
                        .filter((result) => result.id)
                        .map((result) => result.path),
                );
                setDirectory((current) => ({
                    ...current,
                    contents: Object.fromEntries(
                        Object.entries(current.contents).filter(
                            ([, item]) => !accepted.has(itemPath(item)),
                        ),
                    ),
                }));
                const names = new Map(
                    targets.map((item) => [itemPath(item), item.name]),
                );
                transfers.trackDeletions(
                    (response.results || []).flatMap((result) =>
                        result.id
                            ? [
                                  {
                                      id: result.id,
                                      name: names.get(result.path) || t("Item"),
                                  },
                              ]
                            : [],
                    ),
                );
            }
            const failed =
                response.results?.filter(
                    (result) => result.error || result.status === "error",
                ) || [];
            if (failed.length)
                throw new Error(
                    failed.length +
                        t(" item(s) could not be processed. ") +
                        (failed[0].error || t("Refresh and try again.")),
                );
            notify(
                type === "trash"
                    ? t("Moved to trash. Public access has been removed.")
                    : type === "restore"
                      ? t("Restored to your drive.")
                      : t("Deletion started."),
            );
            reloadMetadata();
        } catch (error) {
            if (
                type === "restore" &&
                error instanceof ApiError &&
                error.code.includes("PUBLIC_EXPOSURE")
            )
                setDialog({ type: "restore", items: targets });
            else if (type !== "delete" && !allowPublic)
                notify(errorMessage(error), true);
            reloadMetadata();
            throw error;
        }
    };
    const clearSearch = () => {
        clearTimeout(searchTimer.current);
        setQuery("");
        setScopedQuery("");
        setSearchOffset(0);
        if (view === "files" && isSearch) {
            const origin = searchOrigin.current || lastFolder.current;
            searchOrigin.current = null;
            ownSearchNavigation.current = null;
            navigate(origin, "files", "", true);
        }
        searchInput.current?.focus();
    };
    const applySearch = (raw: string, commit = false) => {
        const term = raw.trim().normalize("NFC");
        if (!term) {
            clearSearch();
            return;
        }
        if ([...term].length > 255) {
            notify(t("Search names with at most 255 characters."), true);
            return;
        }
        if (view !== "files") {
            setScopedQuery(term);
            return;
        }
        const path = "/search_" + term;
        if (path === currentPath && view === "files") return;
        if (!isSearch)
            searchOrigin.current =
                view === "files" ? currentPath : lastFolder.current;
        const origin = searchOrigin.current || "/";
        ownSearchNavigation.current = path;
        setSearchOffset(0);
        navigate(path, "files", "", isSearch && !commit, {
            tgdriveSearchOrigin: origin,
        });
    };
    const changeSearch = (value: string) => {
        setQuery(value);
        clearTimeout(searchTimer.current);
        if (searchComposing.current) return;
        if (!value.trim()) {
            clearSearch();
            return;
        }
        searchTimer.current = setTimeout(() => applySearch(value), 300);
    };
    const onSearch = (event: FormEvent) => {
        event.preventDefault();
        if (searchComposing.current) return;
        clearTimeout(searchTimer.current);
        applySearch(query, true);
    };
    const navigationLink = (item: {
        view: View;
        label: string;
        icon: typeof HardDrive;
        path?: string;
        section?: string;
    }) => {
        const params = new URLSearchParams();
        if (item.view === "trash") params.set("path", "/trash");
        else if (item.view !== "files") params.set("view", item.view);
        if (item.section) params.set("section", item.section);
        const current =
            view === item.view &&
            (item.view !== "settings" ||
                location.settingsSection === (item.section || "cache"));
        return (
            <a
                key={item.label}
                href={"/" + (params.size ? "?" + params.toString() : "")}
                aria-current={current ? "page" : undefined}
                onClick={(event) => {
                    event.preventDefault();
                    navigate(
                        item.path || "/",
                        item.view,
                        "",
                        false,
                        {},
                        item.section,
                    );
                }}
            >
                <item.icon size={19} aria-hidden="true" />
                <span>{item.label}</span>
                {item.view === "activity" && activeCount > 0 && (
                    <span className="nav-count">{activeCount}</span>
                )}
            </a>
        );
    };
    const pageHeading = (
        <div className="page-heading">
            <div>
                {isFiles &&
                    !isSearch &&
                    view !== "trash" &&
                    view !== "starred" &&
                    !(isGoogle && (googleKind !== "files" || scopedQuery)) &&
                    crumbs.length > 1 && (
                        <nav
                            className="breadcrumbs"
                            aria-label={t("Breadcrumb")}
                        >
                            {crumbs.slice(0, -1).map((crumb, index) => (
                                <span key={crumb.path}>
                                    {index > 0 && (
                                        <ChevronRight
                                            size={14}
                                            aria-hidden="true"
                                        />
                                    )}
                                    <a
                                        href={
                                            "/?" +
                                            new URLSearchParams({
                                                ...(isGoogle
                                                    ? { view: "google-drive" }
                                                    : {}),
                                                path: crumb.path,
                                                ...(location.auth
                                                    ? { auth: location.auth }
                                                    : {}),
                                            })
                                        }
                                        onClick={(event) => {
                                            event.preventDefault();
                                            navigate(
                                                crumb.path,
                                                isGoogle
                                                    ? "google-drive"
                                                    : "files",
                                                location.auth,
                                            );
                                        }}
                                        aria-current={
                                            index === crumbs.length - 1
                                                ? "page"
                                                : undefined
                                        }
                                    >
                                        {t(crumb.name)}
                                    </a>
                                </span>
                            ))}
                        </nav>
                    )}
                <div className="page-title-line">
                    <h1>{title}</h1>
                    {config.demo_data && (
                        <span
                            className="demo-marker"
                            title={t(
                                "Synthetic local preview content and metrics",
                            )}
                        >
                            {t("Demo")}
                        </span>
                    )}
                </div>
                {isSearch && (
                    <p className="page-subtitle">
                        {t(
                            "Files and folders matching “{query}” across your drive",
                            { query: currentPath.slice(8) },
                        )}
                    </p>
                )}
                {view === "trash" && (
                    <p className="page-subtitle">
                        {t(
                            "Trashed items cannot be opened through public links.",
                        )}
                    </p>
                )}
            </div>
            {!isPublic && searchLabel && mobile && (
                <button
                    ref={searchTrigger}
                    type="button"
                    className="icon-button compact-search-trigger"
                    aria-label={searchLabel}
                    aria-controls="page-search-form"
                    aria-expanded={searchExpanded || Boolean(query)}
                    onClick={() => revealSearch()}
                >
                    <Search size={19} aria-hidden="true" />
                </button>
            )}
            {!isPublic && searchLabel && (
                <form
                    id="page-search-form"
                    hidden={mobile && !searchExpanded && !query}
                    className={
                        "search-form" +
                        (isSearch && loading ? " search-pending" : "")
                    }
                    role="search"
                    aria-label={searchLabel}
                    onSubmit={onSearch}
                    onBlur={(event) => {
                        if (
                            mobile &&
                            !query &&
                            !event.currentTarget.contains(event.relatedTarget)
                        )
                            setSearchExpanded(false);
                    }}
                    aria-busy={isSearch && loading}
                >
                    <button
                        type="submit"
                        className="icon-button"
                        aria-label={t("Search")}
                    >
                        <Search size={18} aria-hidden="true" />
                    </button>
                    <label className="sr-only" htmlFor="file-search">
                        {searchLabel}
                    </label>
                    <input
                        id="file-search"
                        ref={searchInput}
                        type="search"
                        maxLength={255}
                        aria-describedby="search-help"
                        value={query}
                        onFocus={() => setSearchExpanded(true)}
                        onChange={(event) => changeSearch(event.target.value)}
                        onCompositionStart={() => {
                            searchComposing.current = true;
                            clearTimeout(searchTimer.current);
                        }}
                        onCompositionEnd={(event) => {
                            searchComposing.current = false;
                            changeSearch(event.currentTarget.value);
                        }}
                        onKeyDown={(event) => {
                            if (
                                event.key === "Escape" &&
                                !searchComposing.current
                            ) {
                                event.preventDefault();
                                clearSearch();
                                if (mobile) {
                                    requestedSearchFocus.current = null;
                                    setSearchExpanded(false);
                                    searchTrigger.current?.focus();
                                }
                            }
                        }}
                        placeholder={searchLabel}
                    />
                    <span id="search-help" className="sr-only">
                        {view === "files"
                            ? t(
                                  "Search names across your drive. Press Escape to return to the previous folder.",
                              )
                            : t(
                                  "Search this page. Press Escape to clear the search.",
                              )}
                    </span>
                    {mobile && !query && (
                        <button
                            className="icon-button"
                            type="button"
                            aria-label={t("Close Search")}
                            onClick={() => {
                                requestedSearchFocus.current = null;
                                setSearchExpanded(false);
                                searchTrigger.current?.focus();
                            }}
                        >
                            <X size={17} aria-hidden="true" />
                        </button>
                    )}
                    {query && (
                        <button
                            className="icon-button"
                            type="button"
                            aria-label={t("Clear Search")}
                            onClick={clearSearch}
                        >
                            <X size={17} />
                        </button>
                    )}
                </form>
            )}
            {!mobile && <ThemeControl />}
        </div>
    );
    const configGate = (
        <div
            className="deployment-config-state settings-section"
            role={configLoad === "error" ? "alert" : "status"}
            aria-busy={configLoad === "loading"}
        >
            {configLoad === "error" ? (
                <>
                    <p>
                        {t(
                            "Configuration and management are unavailable until TGDrive’s configuration can be loaded. You can continue using file features.",
                        )}
                    </p>
                    <p className="settings-help">{configError}</p>
                    <button
                        type="button"
                        className="secondary-button"
                        onClick={() => void loadConfig()}
                    >
                        {t("Try Again")}
                    </button>
                </>
            ) : (
                <p>
                    <Spinner /> {t("Loading configuration…")}
                </p>
            )}
        </div>
    );
    if (
        !isPublic &&
        (databaseRestore.phase === "restored" ||
            databaseRestore.phase === "restart_required")
    )
        return (
            <div className="channel-recovery-shell">
                <header className="channel-recovery-topbar">
                    <a href="/" className="brand">
                        <BrandLogo />
                    </a>
                    <ThemeControl />
                </header>
                <main
                    id="main-content"
                    className="channel-recovery-main"
                    tabIndex={-1}
                >
                    <h1>{t("Storage recovery")}</h1>
                    <DatabaseRestoreResult
                        error={
                            databaseRestore.phase === "restart_required"
                                ? databaseRestore.message
                                : ""
                        }
                    />
                </main>
            </div>
        );
    if (authenticated === null && !isPublic)
        return (
            <div className="startup" role="status">
                <BrandLogo size="large" />
                <span className="startup-status">
                    <Spinner /> {t("Opening TGDrive…")}
                </span>
            </div>
        );
    if (authenticated === false && !isPublic)
        return (
            <>
                <Login
                    onSuccess={() => {
                        setConfigLoad("loading");
                        setConfigReady(false);
                        void loadConfig();
                        setAuthenticated(true);
                        reload();
                        setToast(null);
                    }}
                />
                {googleUploadConfirm && (
                    <Modal
                        title={t("Publicly Shared Destination")}
                        onClose={() => setGoogleUploadConfirm(null)}
                    >
                        <p>
                            {t(
                                "This folder is publicly shared. Uploading here will make these files available through the existing public link.",
                            )}
                        </p>
                        <div className="dialog-actions">
                            <button
                                type="button"
                                className="secondary-button"
                                onClick={() => setGoogleUploadConfirm(null)}
                            >
                                {t("Cancel")}
                            </button>
                            <button
                                type="button"
                                className="primary-button"
                                onClick={() => {
                                    const pending = googleUploadConfirm;
                                    setGoogleUploadConfirm(null);
                                    void googleUpload(
                                        pending.files,
                                        pending.folderId,
                                        true,
                                    );
                                }}
                            >
                                {t("Upload and Allow Public Access")}
                            </button>
                        </div>
                    </Modal>
                )}
                {toast && <Toast toast={toast} close={() => setToast(null)} />}
            </>
        );
    if (config.recovery_only && !isPublic)
        return (
            <div className="channel-recovery-shell">
                <header className="channel-recovery-topbar">
                    <a href="/" className="brand">
                        <BrandLogo />
                    </a>
                    <div>
                        <ThemeControl />
                        <SidebarLogout onLoggedOut={endSession} />
                    </div>
                </header>
                <main id="main-content" className="channel-recovery-main">
                    <h1>{t("Storage recovery")}</h1>
                    <p className="channel-recovery-intro">
                        {t(
                            "Your MongoDB catalog needs recovery. File changes are paused while you restore it.",
                        )}
                    </p>
                    {configLoad === "ready" ? (
                        <>
                            <ChannelBackup
                                recoveryOnly
                                demoMode={demoReadOnly}
                                onNotice={notify}
                            />
                            <DatabaseRestore
                                demoMode={demoReadOnly}
                                onRestoreStateChange={databaseRestoreChanged}
                            />
                        </>
                    ) : (
                        configGate
                    )}
                </main>
                {toast && <Toast toast={toast} close={() => setToast(null)} />}
            </div>
        );
    return (
        <div className={"app-shell " + (isPublic ? "public-shell" : "")}>
            <a className="skip-link" href="#main-content">
                {t("Skip to Files")}
            </a>
            {!isPublic && (
                <aside
                    id="drive-navigation"
                    role={mobile && mobileNav ? "dialog" : undefined}
                    aria-modal={mobile && mobileNav ? true : undefined}
                    className={"sidebar " + (mobileNav ? "nav-open" : "")}
                    aria-label={t("Drive navigation")}
                    inert={mobile && !mobileNav}
                >
                    <a
                        className="brand"
                        href="/"
                        onClick={(event) => {
                            event.preventDefault();
                            navigate("/");
                        }}
                    >
                        <BrandLogo />
                    </a>
                    {mobile && (
                        <div className="mobile-nav-heading">
                            <span className="mobile-drawer-brand">
                                <BrandLogo />
                            </span>
                            <button
                                className="icon-button"
                                aria-label={t("Close Navigation")}
                                onClick={() => setMobileNav(false)}
                            >
                                <X size={20} aria-hidden="true" />
                            </button>
                        </div>
                    )}
                    <button
                        id="new-button"
                        disabled={admissionPaused}
                        className="new-button"
                        aria-expanded={newOpen}
                        aria-controls="new-menu"
                        onClick={() => {
                            if (view !== "files" && view !== "google-drive") {
                                navigate("/", "files");
                                setNewOpen(true);
                            } else setNewOpen(!newOpen);
                        }}
                    >
                        <Plus size={23} /> {t("New")}
                    </button>
                    <nav className="drive-nav">
                        {navigationLink({
                            view: "files",
                            label: t("My Files"),
                            icon: FolderClosed,
                        })}
                        {navigationLink({
                            view: "starred",
                            label: t("Starred"),
                            icon: Star,
                        })}
                        {navigationLink({
                            view: "activity",
                            label: t("Transfers"),
                            icon: ArrowDownUp,
                        })}
                        {navigationLink({
                            view: "shares",
                            label: t("Shared Links"),
                            icon: Link,
                        })}
                        {navigationLink({
                            view: "google-drive",
                            label: "Google Drive",
                            icon: Cloud,
                            path: lastFolder.current,
                        })}
                        {navigationLink({
                            view: "trash",
                            label: t("Trash"),
                            icon: Trash2,
                            path: "/trash",
                        })}
                        <details
                            className="sidebar-tools"
                            open={toolsOpen}
                            onToggle={(event) =>
                                setToolsOpen(event.currentTarget.open)
                            }
                        >
                            <summary
                                id="tools-settings-summary"
                                aria-controls="tools-settings-content"
                            >
                                <SlidersHorizontal
                                    size={19}
                                    aria-hidden="true"
                                />
                                <span>{t("Tools & settings")}</span>
                                <ChevronRight
                                    className="nav-disclosure"
                                    size={16}
                                    aria-hidden="true"
                                />
                            </summary>
                            <div
                                className="sidebar-tools-content"
                                id="tools-settings-content"
                                role="group"
                                aria-labelledby="tools-settings-summary"
                            >
                                <div
                                    className="monitor-nav"
                                    role="group"
                                    aria-label={t("Monitor")}
                                >
                                    <span className="nav-section-label">
                                        {t("Monitor")}
                                    </span>
                                    {navigationLink({
                                        view: "performance",
                                        label: t("Performance"),
                                        icon: ChartNoAxesCombined,
                                    })}
                                    {navigationLink({
                                        view: "preloads",
                                        label: t("Preloads"),
                                        icon: Server,
                                    })}
                                </div>
                                <div
                                    className="admin-nav"
                                    role="group"
                                    aria-label={t("Configuration")}
                                >
                                    <span className="nav-section-label">
                                        {t("Configuration")}
                                    </span>
                                    {navigationLink({
                                        view: "settings",
                                        section: "cache",
                                        label: t("Cache settings"),
                                        icon: Database,
                                    })}
                                    {navigationLink({
                                        view: "settings",
                                        section: "transfers",
                                        label: t("Transfer limits"),
                                        icon: Gauge,
                                    })}
                                    {navigationLink({
                                        view: "settings",
                                        section: "regional",
                                        label: t("Timezone"),
                                        icon: Globe,
                                    })}
                                </div>
                                <div
                                    className="admin-nav"
                                    role="group"
                                    aria-label={t("Management")}
                                >
                                    <span className="nav-section-label">
                                        {t("Management")}
                                    </span>
                                    {navigationLink({
                                        view: "connections",
                                        label: t("Connections"),
                                        icon: Plug,
                                    })}
                                    {navigationLink({
                                        view: "storage",
                                        label: t("Storage & Backups"),
                                        icon: ShieldCheck,
                                    })}
                                </div>
                            </div>
                        </details>
                    </nav>
                    <div className="sidebar-bottom">
                        {config.demo_data && (
                            <small className="demo-data-label">
                                {t("Local demo · sample content & metrics")}
                            </small>
                        )}
                        <div className="sidebar-support">
                            <a
                                className="sidebar-help"
                                href="https://github.com/TechShreyash/TGDrive/blob/main/docs/README.md"
                                target="_blank"
                                rel="noopener noreferrer"
                            >
                                <BookOpen size={18} aria-hidden="true" />{" "}
                                {t("Documentation")}
                            </a>
                            <a
                                className="sidebar-project"
                                href="https://github.com/TechShreyash/TGDrive"
                                target="_blank"
                                rel="noopener noreferrer"
                                aria-label={t("TGDrive on GitHub")}
                                title={t("View TGDrive on GitHub")}
                            >
                                <GitHubMark />
                            </a>
                        </div>
                        <SidebarLogout
                            onLoggedOut={() => {
                                setMobileNav(false);
                                setNewOpen(false);
                                endSession();
                                notify(
                                    t("Logged out. Server transfers continue."),
                                );
                            }}
                        />
                    </div>
                </aside>
            )}
            {mobile && mobileNav && (
                <button
                    className="nav-dismiss"
                    tabIndex={-1}
                    aria-label={t("Close Navigation")}
                    onClick={() => setMobileNav(false)}
                />
            )}
            <main
                id="main-content"
                className="main-content"
                tabIndex={-1}
                inert={mobile && mobileNav}
                onDragOver={(event) => {
                    if (event.dataTransfer.types.includes("Files"))
                        event.preventDefault();
                }}
                onDrop={(event) => {
                    if (!event.dataTransfer.files.length) return;
                    event.preventDefault();
                    if (isPublic) return;
                    if (
                        (view !== "files" && !isGoogle) ||
                        isSearch ||
                        (isGoogle && (googleKind !== "files" || scopedQuery)) ||
                        dialog ||
                        folderSelection
                    ) {
                        notify(
                            isGoogle
                                ? t(
                                      "Open a Google Drive folder before uploading.",
                                  )
                                : t(
                                      "Open a folder in My Files before dropping files.",
                                  ),
                            true,
                        );
                        return;
                    }
                    if (
                        Array.from(event.dataTransfer.items).some(
                            (item) => item.webkitGetAsEntry?.()?.isDirectory,
                        )
                    ) {
                        notify(
                            t(
                                "Use New → Upload Folder to keep the folder structure.",
                            ),
                            true,
                        );
                        return;
                    }
                    addFiles(Array.from(event.dataTransfer.files));
                }}
            >
                <header className="topbar" hidden={!mobile && !isPublic}>
                    {isPublic ? (
                        <a href="/" className="brand">
                            <BrandLogo />
                        </a>
                    ) : (
                        <>
                            <button
                                id="navigation-toggle"
                                className="icon-button mobile-menu"
                                aria-controls="drive-navigation"
                                aria-label={t("Toggle Navigation")}
                                aria-expanded={mobileNav}
                                onClick={() => setMobileNav(!mobileNav)}
                            >
                                <Menu size={22} />
                            </button>
                        </>
                    )}
                    {mobile && !isPublic && (
                        <>
                            <a
                                className="mobile-brand"
                                href="/"
                                onClick={(event) => {
                                    event.preventDefault();
                                    navigate("/");
                                }}
                            >
                                <BrandLogo size="compact" />
                            </a>
                            {(view === "files" || isGoogle) &&
                                !isSearch &&
                                !dialog && (
                                    <button
                                        id="compact-new-button"
                                        disabled={admissionPaused}
                                        className="mobile-new primary-button"
                                        onClick={() => setNewOpen(!newOpen)}
                                        aria-expanded={newOpen}
                                        aria-controls="new-menu"
                                    >
                                        <Plus size={18} /> {t("New")}
                                    </button>
                                )}
                        </>
                    )}
                    {mobile && <ThemeControl />}
                    {isPublic && (
                        <span className="public-label">
                            <Globe size={16} /> {t("Read-Only Shared Folder")}
                        </span>
                    )}
                </header>
                <section
                    ref={workspace}
                    className={"workspace" + (isFiles ? " file-workspace" : "")}
                    aria-label={title}
                >
                    {!isPublic && admissionPaused && (
                        <div className="restart-required-banner" role="status">
                            <ShieldAlert size={20} />
                            <div>
                                <strong>
                                    {t(
                                        "Restart TGDrive to apply connection changes",
                                    )}
                                </strong>
                                <p>
                                    {t(
                                        "File changes and new uploads are paused. You can still browse, preview and download.",
                                    )}
                                </p>
                            </div>
                            {view !== "connections" && (
                                <button
                                    type="button"
                                    className="text-button"
                                    onClick={() => navigate("/", "connections")}
                                >
                                    {t("Open Connections")}
                                </button>
                            )}
                        </div>
                    )}
                    {!isPublic && telegramWarning && (
                        <div className="restart-required-banner" role="status">
                            <ShieldAlert size={20} />
                            <div>
                                <strong>
                                    {t("A Telegram connection needs attention")}
                                </strong>
                                <p>{telegramWarning}</p>
                            </div>
                            {view !== "connections" && (
                                <button
                                    type="button"
                                    className="text-button"
                                    onClick={() => navigate("/", "connections")}
                                >
                                    {t("Open Connections")}
                                </button>
                            )}
                        </div>
                    )}
                    {!isFiles && pageHeading}
                    {!isPublic && view === "trash" && (
                        <DeletionNotice
                            jobs={deletionProgress.jobs}
                            completed={deletionProgress.completed}
                            progressError={deletionProgress.error}
                        />
                    )}
                    {isFiles ? (
                        <>
                            {isGoogle && oauthResult && (
                                <div
                                    className="restart-required-banner"
                                    role="status"
                                >
                                    <Cloud size={20} />
                                    <div>
                                        <p>
                                            {oauthResult === "connected"
                                                ? t("Google Drive connected.")
                                                : t(
                                                      "Google Drive connection failed. Try again.",
                                                  )}
                                        </p>
                                    </div>
                                </div>
                            )}
                            {isGoogle &&
                                googleStatus &&
                                !googleStatus.connected && (
                                    <div
                                        className="restart-required-banner"
                                        role="status"
                                    >
                                        <Cloud size={20} />
                                        <div>
                                            <strong>
                                                {t(
                                                    "Google Drive is not connected.",
                                                )}
                                            </strong>
                                            <p>
                                                {t(
                                                    "Connect your own Google Drive from Connections to browse and manage it here.",
                                                )}
                                            </p>
                                        </div>
                                        <button
                                            type="button"
                                            className="text-button"
                                            onClick={() =>
                                                navigate("/", "connections")
                                            }
                                        >
                                            {t("Open Connections")}
                                        </button>
                                    </div>
                                )}
                            {isGoogle &&
                                googleStatus?.connected &&
                                googleStatus.reconnect_required && (
                                    <div
                                        className="restart-required-banner"
                                        role="status"
                                    >
                                        <ShieldAlert size={20} />
                                        <div>
                                            <strong>
                                                {t(
                                                    "Reconnect Google Drive for full access",
                                                )}
                                            </strong>
                                            <p>
                                                {t(
                                                    "This connection is read-only. Browsing, preview, download, import and sharing still work. Reconnect and approve full Drive access before changing files.",
                                                )}
                                            </p>
                                        </div>
                                        <button
                                            type="button"
                                            className="text-button"
                                            onClick={() =>
                                                navigate("/", "connections")
                                            }
                                        >
                                            {t("Open Connections")}
                                        </button>
                                    </div>
                                )}
                            {isGoogle && googleUploading && (
                                <div
                                    className="restart-required-banner"
                                    role="status"
                                >
                                    <Cloud size={20} />
                                    <div>
                                        <p>
                                            {t(
                                                "Uploading to Google Drive. Keep this tab open until it finishes.",
                                            )}
                                        </p>
                                    </div>
                                </div>
                            )}
                            {isGoogle && (
                                <nav
                                    className="google-subnav"
                                    aria-label="Google Drive"
                                >
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-pressed={googleKind === "files"}
                                        onClick={() =>
                                            navigate("/", "google-drive")
                                        }
                                    >
                                        {t("My Drive")}
                                    </button>
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-pressed={googleKind === "starred"}
                                        onClick={() =>
                                            navigate(
                                                "/gstarred",
                                                "google-drive",
                                            )
                                        }
                                    >
                                        {t("Starred")}
                                    </button>
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-pressed={googleKind === "trash"}
                                        onClick={() =>
                                            navigate("/gtrash", "google-drive")
                                        }
                                    >
                                        {t("Trash")}
                                    </button>
                                </nav>
                            )}
                            <FileBrowser
                                header={pageHeading}
                                searchQuery={
                                    [
                                        "trash",
                                        "starred",
                                        "google-drive",
                                    ].includes(view)
                                        ? scopedQuery
                                        : ""
                                }
                                source={isGoogle ? "google_drive" : "tgdrive"}
                                directory={directory}
                                listingKey={listingKey}
                                shareRefreshKey={JSON.stringify([
                                    view,
                                    isSearch ? "search" : currentPath,
                                    metadataRefresh,
                                ])}
                                highlightId={location.highlightId}
                                loading={loading}
                                refreshing={listingRefreshAction.refreshing}
                                error={loadError}
                                isPublic={isPublic}
                                isTrash={
                                    view === "trash" ||
                                    (isGoogle && googleKind === "trash")
                                }
                                isStarred={
                                    view === "starred" ||
                                    (isGoogle && googleKind === "starred")
                                }
                                onStar={(item) => {
                                    void (
                                        isGoogle
                                            ? googleDriveApi.star(
                                                  [item.id],
                                                  !item.starred,
                                              )
                                            : api.star(
                                                  itemPath(item),
                                                  !item.starred,
                                              )
                                    )
                                        .then(() => {
                                            notify(
                                                item.starred
                                                    ? t("Removed from Starred.")
                                                    : t("Added to Starred."),
                                            );
                                            reload();
                                        })
                                        .catch((error) =>
                                            notify(
                                                isGoogle
                                                    ? googleDriveErrorMessage(
                                                          error,
                                                      )
                                                    : errorMessage(error),
                                                true,
                                            ),
                                        );
                                }}
                                isSearch={isSearch}
                                auth={location.auth}
                                onReload={() =>
                                    void listingRefreshAction.run(
                                        async () => {
                                            invalidateMetadata();
                                            return (
                                                listingRefresh.current?.request() ??
                                                false
                                            );
                                        },
                                        view === "trash"
                                            ? t("Trash refreshed.")
                                            : view === "starred"
                                              ? t("Starred files refreshed.")
                                              : t("Files refreshed."),
                                    )
                                }
                                onUpload={pickFiles}
                                onOpen={open}
                                onDialog={setDialog}
                                onAction={(type, targets) =>
                                    void action(type, targets).catch(() => {})
                                }
                                searchPagination={
                                    isSearch
                                        ? {
                                              offset: searchOffset,
                                              hasMore: searchMore,
                                              onPrevious: () =>
                                                  setSearchOffset(
                                                      Math.max(
                                                          0,
                                                          searchOffset - 100,
                                                      ),
                                                  ),
                                              onNext: () => {
                                                  if (nextSearchOffset !== null)
                                                      setSearchOffset(
                                                          nextSearchOffset,
                                                      );
                                              },
                                          }
                                        : undefined
                                }
                                searchItems={isSearch ? searchItems : undefined}
                                searchSort={isSearch ? searchSort : undefined}
                                searchOrder={isSearch ? searchOrder : undefined}
                                onSearchOrder={(value) => {
                                    setSearchOrder(value);
                                    setSearchOffset(0);
                                }}
                                onSearchSort={(value) => {
                                    setSearchSort(value);
                                    setSearchOffset(0);
                                }}
                            />
                        </>
                    ) : view === "shares" ? (
                        <SharesView
                            query={scopedQuery}
                            refresh={refresh}
                            onError={(message) => notify(message, true)}
                            onNotice={notify}
                            onChange={reloadMetadata}
                            onLocate={(share) =>
                                share.source === "google_drive"
                                    ? navigate(
                                          share.parent_id
                                              ? "/" + share.parent_id
                                              : "/",
                                          "google-drive",
                                          "",
                                          false,
                                          {
                                              tgdriveHighlight:
                                                  share.requested_id ||
                                                  share.google_id ||
                                                  share.node_id,
                                              tgdriveReveal: true,
                                          },
                                      )
                                    : navigate(
                                          share.folder_path ||
                                              share.path.slice(
                                                  0,
                                                  share.path.lastIndexOf("/"),
                                              ) ||
                                              "/",
                                          "files",
                                          "",
                                          false,
                                          {
                                              tgdriveHighlight:
                                                  share.node_id ||
                                                  share.path.split("/").pop(),
                                              tgdriveReveal: true,
                                          },
                                      )
                            }
                        />
                    ) : view === "preloads" ? (
                        <Preloads
                            query={scopedQuery}
                            onError={(message) => notify(message, true)}
                            onNotice={notify}
                        />
                    ) : view === "performance" ? (
                        <PerformancePanel onNotice={notify} />
                    ) : ["connections", "storage", "settings"].includes(
                          view,
                      ) ? (
                        !configReady ? (
                            configGate
                        ) : (
                            <>
                                {configLoad !== "ready" && configGate}
                                <fieldset
                                    style={{ display: "contents" }}
                                    disabled={configLoad !== "ready"}
                                    inert={configLoad !== "ready"}
                                >
                                    {view === "connections" ? (
                                        <SettingsManagement
                                            demoMode={demoReadOnly}
                                            onNotice={notify}
                                        />
                                    ) : view === "storage" ? (
                                        <StorageView
                                            config={config}
                                            demoMode={demoReadOnly}
                                            onNotice={notify}
                                            onTransfers={() =>
                                                navigate("/", "activity")
                                            }
                                            onTrash={() =>
                                                navigate("/trash", "trash")
                                            }
                                            onRestoreStateChange={
                                                databaseRestoreChanged
                                            }
                                        />
                                    ) : view === "settings" ? (
                                        <PerformanceSettings
                                            demoMode={demoReadOnly}
                                            onNotice={notify}
                                            category={
                                                location.settingsSection ===
                                                "transfers"
                                                    ? "transfers"
                                                    : location.settingsSection ===
                                                        "regional"
                                                      ? "regional"
                                                      : "cache"
                                            }
                                            uploadPreferences={
                                                <>
                                                    <UploadSettings
                                                        demoMode={demoReadOnly}
                                                        onNotice={notify}
                                                    />
                                                    <BotModeSettings
                                                        demoMode={demoReadOnly}
                                                        onNotice={notify}
                                                    />
                                                </>
                                            }
                                            onSaved={(value) => {
                                                setTimezone(value.timezone);
                                                void loadConfig();
                                                notify(
                                                    t(
                                                        "Performance settings saved.",
                                                    ),
                                                );
                                                reload();
                                            }}
                                        />
                                    ) : null}
                                </fieldset>
                            </>
                        )
                    ) : (
                        <TransferHistory
                            onNotice={notify}
                            query={scopedQuery}
                            items={items}
                            onLocate={(item, folder) =>
                                void locateTransfer(item, folder)
                            }
                            onError={(message) => notify(message, true)}
                        />
                    )}
                </section>
                {mobile &&
                    !isPublic &&
                    view !== "activity" &&
                    (mobileActiveCount > 0 || mobileUploadIssues) && (
                        <button
                            className="mobile-transfer-status"
                            onClick={() => navigate("/", "activity")}
                            aria-label={t("Open transfer progress")}
                        >
                            <Upload size={18} aria-hidden="true" />
                            <span>
                                {mobileActiveCount > 0
                                    ? mobileActiveCount +
                                      (mobileActiveCount === 1
                                          ? t(" upload in progress")
                                          : t(" uploads in progress"))
                                    : t("Uploads need attention")}
                            </span>
                            <ChevronRight size={18} aria-hidden="true" />
                        </button>
                    )}
            </main>
            {!mobile &&
                !isPublic &&
                ["files", "trash", "shares"].includes(view) && (
                    <TransferPanel
                        pageContext={view}
                        items={items}
                        onLocate={(item, folder) =>
                            void locateTransfer(item, folder)
                        }
                        onError={(message) => notify(message, true)}
                    />
                )}
            {newOpen && (
                <>
                    <button
                        className="menu-dismiss"
                        aria-label={t("Close New Item Menu")}
                        onClick={() => setNewOpen(false)}
                    />
                    <div
                        id="new-menu"
                        className="new-menu"
                        role="group"
                        aria-label={t("New Item Actions")}
                    >
                        <button id="file-upload-action" onClick={pickFiles}>
                            <Upload size={18} /> {t("Upload Files")}
                        </button>
                        <button id="folder-upload-action" onClick={pickFolder}>
                            <FolderUp size={18} /> {t("Upload Folder")}
                        </button>
                        <button
                            onClick={() => {
                                if (
                                    isGoogle &&
                                    (googleKind !== "files" || scopedQuery)
                                ) {
                                    notify(
                                        t(
                                            "Open a Google Drive folder before creating a folder.",
                                        ),
                                        true,
                                    );
                                    setNewOpen(false);
                                    return;
                                }
                                setDialog({ type: "folder" });
                                setNewOpen(false);
                            }}
                        >
                            <FolderPlus size={18} /> {t("New Folder")}
                        </button>
                        {!isGoogle && (
                            <button
                                onClick={() => {
                                    setDialog({ type: "url" });
                                    setNewOpen(false);
                                }}
                            >
                                <Globe size={18} /> {t("Upload from URL")}
                            </button>
                        )}
                        {!isGoogle && (
                            <button
                                onClick={() => {
                                    setDialog({ type: "torrent" });
                                    setNewOpen(false);
                                }}
                            >
                                <Magnet size={18} /> {t("Import torrent")}
                            </button>
                        )}
                    </div>
                </>
            )}
            <input
                id="file-input"
                ref={fileInput}
                type="file"
                multiple
                hidden
                onChange={(event) => {
                    addFiles(Array.from(event.target.files || []));
                    event.target.value = "";
                }}
            />
            <input
                id="folder-input"
                ref={(node) => {
                    folderInput.current = node;
                    if (node) node.webkitdirectory = true;
                }}
                type="file"
                multiple
                hidden
                aria-label={t("Choose Folder to Upload")}
                onChange={(event) => {
                    const selected = Array.from(event.target.files || []);
                    event.target.value = "";
                    if (isGoogle) {
                        void googleUpload(selected);
                        return;
                    }
                    setFolderSelection({
                        files: selected,
                        destination: folderDestination.current.path,
                        name: folderDestination.current.name,
                    });
                }}
            />
            {folderSelection && !isPublic && authenticated && (
                <FolderUpload
                    files={folderSelection.files}
                    destination={folderSelection.destination}
                    destinationName={folderSelection.name}
                    maxSize={config.max_file_size || Number.MAX_SAFE_INTEGER}
                    supported={folderSupported}
                    onClose={() => setFolderSelection(null)}
                    onChanged={reload}
                    onFilesFallback={pickFiles}
                    onQueued={(root, count) => {
                        setFolderSelection(null);
                        notify(
                            count.toLocaleString() +
                                t(" files queued in “") +
                                root.name +
                                t("”. Track each file in Transfers."),
                        );
                    }}
                />
            )}
            {dialog && (
                <ActionDialog
                    key={
                        dialog.type +
                        ("item" in dialog
                            ? dialog.item.id
                            : "items" in dialog
                              ? dialog.items.map((item) => item.id).join(",")
                              : "")
                    }
                    dialog={dialog}
                    destination={isGoogle ? "/" : destination}
                    auth={location.auth}
                    source={isGoogle ? "google_drive" : "tgdrive"}
                    googleFolderId={googleFolderId}
                    importDestination="/"
                    importDestinationName={t("My Files")}
                    onOpenTransfers={() => {
                        setDialog(null);
                        navigate("/", "activity");
                    }}
                    onClose={closeDialog}
                    onChanged={() => {
                        reloadMetadata();
                        if (
                            dialog.type !== "download-link" &&
                            dialog.type !== "import"
                        )
                            setDialog(null);
                    }}
                    onNotice={notify}
                    onDelete={(targets) => action("delete", targets)}
                    onRestore={(targets) => action("restore", targets, true)}
                />
            )}
            {demoFilesReadOnly && (
                <Modal
                    title={t("Demo Files is read-only")}
                    initialFocus="#demo-files-dismiss"
                    onClose={() => setDemoFilesReadOnly(false)}
                >
                    <p>
                        {t(
                            "Demo Files and its contents are read-only for demo visitors. You can open, preview and download them. Open My Files to upload files, create folders and try changes outside Demo Files.",
                        )}
                    </p>
                    <div className="dialog-actions">
                        <button
                            id="demo-files-dismiss"
                            type="button"
                            className="secondary-button"
                            onClick={() => setDemoFilesReadOnly(false)}
                        >
                            {t("Close")}
                        </button>
                        <button
                            type="button"
                            className="primary-button"
                            onClick={() => {
                                setDemoFilesReadOnly(false);
                                navigate("/");
                            }}
                        >
                            {t("Open My Files")}
                        </button>
                    </div>
                </Modal>
            )}
            {toast && <Toast toast={toast} close={() => setToast(null)} />}
        </div>
    );
}
