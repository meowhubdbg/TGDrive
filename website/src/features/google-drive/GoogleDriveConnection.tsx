import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Check, Copy, Link2, Plug, Trash2, Unplug } from "lucide-react";
import { ErrorNotice, Spinner } from "../../shared/components";
import { t, useLanguage } from "../../shared/i18n";
import {
    googleDriveApi,
    googleDriveErrorMessage,
    type GoogleDriveStatus,
} from "./googleDriveApi";
import "./GoogleDrive.css";

export default function GoogleDriveConnection({
    demoMode = false,
    onNotice,
}: {
    demoMode?: boolean;
    onNotice?: (message: string, error?: boolean) => void;
}) {
    useLanguage();
    const [status, setStatus] = useState<GoogleDriveStatus | null>(null);
    const [clientId, setClientId] = useState("");
    const [clientSecret, setClientSecret] = useState("");
    const [loading, setLoading] = useState(!demoMode);
    const [busy, setBusy] = useState("");
    const [error, setError] = useState("");
    const [confirming, setConfirming] = useState<"disconnect" | "remove" | "">(
        "",
    );

    const applyStatus = useCallback((value: GoogleDriveStatus) => {
        setStatus(value);
        setClientId(value.client_id);
        setClientSecret("");
        setConfirming("");
    }, []);

    const loadStatus = useCallback(
        async (signal?: AbortSignal) => {
            setLoading(true);
            setError("");
            try {
                const value = await googleDriveApi.status(signal);
                if (!signal?.aborted) applyStatus(value);
            } catch (cause) {
                if (!signal?.aborted) setError(googleDriveErrorMessage(cause));
            } finally {
                if (!signal?.aborted) setLoading(false);
            }
        },
        [applyStatus],
    );

    useEffect(() => {
        if (demoMode) return;
        const controller = new AbortController();
        void loadStatus(controller.signal);
        return () => controller.abort();
    }, [demoMode, loadStatus]);

    const run = async (
        action: string,
        work: () => Promise<GoogleDriveStatus>,
        success: string,
    ) => {
        setBusy(action);
        setError("");
        try {
            applyStatus(await work());
            onNotice?.(success);
        } catch (cause) {
            setError(googleDriveErrorMessage(cause));
        } finally {
            setBusy("");
        }
    };

    const save = (event: FormEvent) => {
        event.preventDefault();
        void run(
            "save",
            () => googleDriveApi.saveCredentials(clientId.trim(), clientSecret),
            t("Google OAuth credentials saved."),
        );
    };

    const connect = async () => {
        setBusy("connect");
        setError("");
        try {
            const result = await googleDriveApi.connect();
            window.location.assign(result.authorization_url);
        } catch (cause) {
            setError(googleDriveErrorMessage(cause));
            setBusy("");
        }
    };

    const copyRedirect = async () => {
        if (!status) return;
        try {
            await navigator.clipboard.writeText(status.redirect_uri);
            onNotice?.(t("Redirect URI copied."));
        } catch {
            setError(
                t(
                    "Copying failed. Select the redirect URI and copy it manually.",
                ),
            );
        }
    };

    const dirty = Boolean(
        status &&
        (clientId.trim() !== status.client_id || clientSecret.length > 0),
    );
    const disabled = demoMode || loading || Boolean(busy);

    return (
        <section
            className="settings-section google-drive-connection"
            aria-labelledby="google-drive-heading"
        >
            <div className="settings-section-title">
                <div>
                    <h2 id="google-drive-heading">Google Drive</h2>
                    <p>
                        {t(
                            "Manage your own Google Drive from TGDrive. A new connection requests full Drive access, so TGDrive can create, change, move, upload and delete files when you ask it to.",
                        )}
                    </p>
                    {status?.connected && status.reconnect_required && (
                        <p className="management-caption" role="status">
                            {t(
                                "This connection is read-only. Browsing, preview, download, import and sharing still work. Reconnect and approve full Drive access before changing files.",
                            )}
                        </p>
                    )}
                    <p className="connection-summary" role="status">
                        {demoMode
                            ? t(
                                  "Google Drive is unavailable in the read-only demo.",
                              )
                            : loading
                              ? t("Loading Google Drive connection…")
                              : status?.connected
                                ? t("Connected") +
                                  (status.account_email
                                      ? " · " + status.account_email
                                      : status.account_name
                                        ? " · " + status.account_name
                                        : "")
                                : status?.configured
                                  ? t("Not connected")
                                  : t("Not configured")}
                    </p>
                </div>
            </div>

            {loading ? (
                <div className="loading-state" role="status">
                    <Spinner /> {t("Loading Google Drive connection…")}
                </div>
            ) : (
                <form className="connection-editor" onSubmit={save}>
                    <fieldset disabled={disabled}>
                        <div className="management-fields">
                            <div>
                                <label htmlFor="google-client-id">
                                    {t("Google OAuth client ID")}
                                </label>
                                <input
                                    id="google-client-id"
                                    dir="ltr"
                                    autoComplete="off"
                                    spellCheck={false}
                                    maxLength={512}
                                    required
                                    value={clientId}
                                    onChange={(event) =>
                                        setClientId(event.target.value)
                                    }
                                />
                            </div>
                            <div>
                                <label htmlFor="google-client-secret">
                                    {t("Google OAuth client secret")}
                                </label>
                                <input
                                    id="google-client-secret"
                                    dir="ltr"
                                    type="password"
                                    autoComplete="new-password"
                                    spellCheck={false}
                                    maxLength={512}
                                    required={!status?.client_secret_configured}
                                    value={clientSecret}
                                    aria-describedby="google-secret-help"
                                    onChange={(event) =>
                                        setClientSecret(event.target.value)
                                    }
                                />
                                <p
                                    id="google-secret-help"
                                    className="management-caption"
                                >
                                    {status?.client_secret_configured
                                        ? t("Saved · hidden") +
                                          ". " +
                                          t(
                                              "Leave blank to keep the saved credential.",
                                          )
                                        : t(
                                              "Use credentials from your own Google Cloud project. The secret stays on the server and is never shown again.",
                                          )}
                                </p>
                            </div>
                        </div>

                        {status && (
                            <div className="google-redirect">
                                <label htmlFor="google-redirect-uri">
                                    {t("Authorized redirect URI")}
                                </label>
                                <div className="google-redirect-row">
                                    <input
                                        id="google-redirect-uri"
                                        dir="ltr"
                                        readOnly
                                        value={status.redirect_uri}
                                        onFocus={(event) =>
                                            event.currentTarget.select()
                                        }
                                    />
                                    <button
                                        type="button"
                                        className="secondary-button"
                                        onClick={() => void copyRedirect()}
                                    >
                                        <Copy size={16} /> {t("Copy")}
                                    </button>
                                </div>
                                <p className="management-caption">
                                    {t(
                                        "Register this exact address in your Google OAuth web client before connecting.",
                                    )}{" "}
                                    {t("Access")}:{" "}
                                    {status.connected
                                        ? status.write_access
                                            ? t("Full Drive access")
                                            : t("Read-only")
                                        : t("Full Drive access")}{" "}
                                    <code dir="ltr">
                                        {status.connected
                                            ? status.granted_scope ||
                                              status.scope
                                            : status.required_scope ||
                                              status.scope}
                                    </code>
                                </p>
                            </div>
                        )}

                        <ErrorNotice message={error} />
                        {error && !status && !demoMode && (
                            <button
                                type="button"
                                className="secondary-button"
                                onClick={() => void loadStatus()}
                            >
                                {t("Try Again")}
                            </button>
                        )}
                        <div className="management-actions google-connection-actions">
                            <button
                                type="submit"
                                className="primary-button"
                                disabled={disabled || !dirty}
                            >
                                {busy === "save" ? (
                                    <Spinner />
                                ) : (
                                    <Check size={17} />
                                )}
                                {t("Save Changes")}
                            </button>
                            {!status?.connected && (
                                <button
                                    type="button"
                                    className="secondary-button"
                                    disabled={
                                        disabled || !status?.configured || dirty
                                    }
                                    onClick={() => void connect()}
                                >
                                    {busy === "connect" ? (
                                        <Spinner />
                                    ) : (
                                        <Link2 size={17} />
                                    )}
                                    {t("Connect Google Drive")}
                                </button>
                            )}
                            {status?.connected && status.reconnect_required && (
                                <button
                                    type="button"
                                    className="secondary-button"
                                    disabled={disabled || dirty}
                                    onClick={() => void connect()}
                                >
                                    {busy === "connect" ? (
                                        <Spinner />
                                    ) : (
                                        <Link2 size={17} />
                                    )}
                                    {t("Reconnect Google Drive")}
                                </button>
                            )}
                            {status?.connected &&
                                (confirming === "disconnect" ? (
                                    <button
                                        type="button"
                                        className="secondary-button danger-text"
                                        disabled={disabled}
                                        onClick={() =>
                                            void run(
                                                "disconnect",
                                                googleDriveApi.disconnect,
                                                t("Google Drive disconnected."),
                                            )
                                        }
                                    >
                                        <Unplug size={17} />
                                        {t("Confirm disconnect")}
                                    </button>
                                ) : (
                                    <button
                                        type="button"
                                        className="secondary-button"
                                        disabled={disabled}
                                        onClick={() =>
                                            setConfirming("disconnect")
                                        }
                                    >
                                        <Unplug size={17} /> {t("Disconnect")}
                                    </button>
                                ))}
                            {status?.configured &&
                                (confirming === "remove" ? (
                                    <button
                                        type="button"
                                        className="text-button danger-text"
                                        disabled={disabled}
                                        onClick={() =>
                                            void run(
                                                "remove",
                                                googleDriveApi.removeCredentials,
                                                t(
                                                    "Google OAuth credentials removed.",
                                                ),
                                            )
                                        }
                                    >
                                        <Trash2 size={16} />
                                        {t("Confirm removal")}
                                    </button>
                                ) : (
                                    <button
                                        type="button"
                                        className="text-button danger-text"
                                        disabled={disabled}
                                        onClick={() => setConfirming("remove")}
                                    >
                                        <Trash2 size={16} />
                                        {t("Remove credentials")}
                                    </button>
                                ))}
                        </div>
                        {dirty && status?.configured && !status.connected && (
                            <p className="management-caption">
                                <Plug size={14} aria-hidden="true" />{" "}
                                {t("Save the credentials before connecting.")}
                            </p>
                        )}
                    </fieldset>
                </form>
            )}
        </section>
    );
}
