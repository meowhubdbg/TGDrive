import { describe, expect, it } from "vitest";
import { ApiError } from "../../shared/api";
import { setLanguage, STRINGS } from "../../shared/i18n";
import type { Job } from "../../shared/types";
import { fromJob } from "../transfers/transfers";
import {
    googleDriveBookUrl,
    googleDriveContentUrl,
    googleDriveDescriptorUrl,
    googleDriveDownloadUrl,
    googleDriveErrorMessage,
    googleDriveItem,
    googleDriveMediaUrl,
    googleDrivePosterUrl,
    googleDrivePreviewUrl,
    googleDriveThumbnailUrl,
    googleDriveTypeKey,
    type GoogleDriveItem,
} from "./googleDriveApi";

const item = (change: Partial<GoogleDriveItem> = {}): GoogleDriveItem => ({
    id: "file-1",
    name: "Report",
    mime_type: "application/vnd.google-apps.document",
    size: null,
    modified_time: "2026-12-02T00:00:00Z",
    is_folder: false,
    is_shortcut: false,
    target_id: null,
    target_mime_type: null,
    export_mime_type:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    export_name: "Report.docx",
    downloadable: true,
    preview_kind: null,
    unsupported: false,
    ...change,
});

describe("Google Drive frontend helpers", () => {
    it("keeps English and Hebrew dictionaries in parity", () => {
        expect(Object.keys(STRINGS.he).sort()).toEqual(
            Object.keys(STRINGS.en).sort(),
        );
        expect(Object.keys(STRINGS.en).length).toBeGreaterThan(1487);
    });

    it("translates server errors by code instead of showing raw detail", () => {
        setLanguage("he");
        const error = new ApiError(
            "Google Drive access expired or was revoked. Connect the account again.",
            409,
            "GOOGLE_DRIVE_REAUTH_REQUIRED",
        );
        expect(googleDriveErrorMessage(error)).toBe(
            "הגישה ל-Google Drive פגה או בוטלה. יש לחבר את החשבון מחדש.",
        );
        expect(
            googleDriveErrorMessage(
                new ApiError("raw provider detail", 502, "UNKNOWN_CODE"),
            ),
        ).not.toContain("raw provider detail");
    });

    it("labels Google-native and shortcut target types", () => {
        expect(googleDriveTypeKey(item())).toBe("Google document");
        expect(
            googleDriveTypeKey(
                item({
                    mime_type: "application/vnd.google-apps.shortcut",
                    is_shortcut: true,
                    target_mime_type: "application/vnd.google-apps.spreadsheet",
                }),
            ),
        ).toBe("Google spreadsheet");
        expect(
            googleDriveTypeKey(
                item({ mime_type: "application/vnd.google-apps.form" }),
            ),
        ).toBe("Unsupported Google item");
    });

    it("encodes download and preview identifiers", () => {
        expect(googleDriveDownloadUrl("a/b?c")).toBe(
            "/api/v1/google-drive/files/a%2Fb%3Fc/download",
        );
        expect(googleDrivePreviewUrl("a/b?c")).toBe(
            "/api/v1/google-drive/files/a%2Fb%3Fc/preview",
        );
    });

    it("converts to the regular DriveItem shape with Google metadata", () => {
        const converted = googleDriveItem(
            item({ has_thumbnail: true, starred: true }),
            "/folder-1",
        );
        expect(converted).toMatchObject({
            id: "file-1",
            name: "Report.docx",
            path: "/folder-1",
            type: "file",
            starred: true,
            source: "google_drive",
        });
        expect(converted.google?.name).toBe("Report");
        expect(converted.google?.has_thumbnail).toBe(true);
    });

    it("builds owner preview, media, poster, thumbnail and book URLs", () => {
        expect(googleDriveContentUrl("a/b")).toBe(
            "/api/v1/google-drive/files/a%2Fb/content?preview=1",
        );
        expect(googleDriveDescriptorUrl("a/b")).toBe(
            "/api/v1/google-drive/files/a%2Fb/preview-descriptor",
        );
        expect(googleDriveMediaUrl("a/b")).toBe(
            "/api/v1/google-drive/files/a%2Fb/media",
        );
        expect(googleDrivePosterUrl("a/b")).toBe(
            "/api/v1/google-drive/files/a%2Fb/poster",
        );
        expect(googleDriveThumbnailUrl("a/b")).toBe(
            "/api/v1/google-drive/files/a%2Fb/thumbnail",
        );
        expect(googleDriveBookUrl("a/b", "chapter 1.xhtml")).toBe(
            "/api/v1/google-drive/files/a%2Fb/books?entry=chapter+1.xhtml",
        );
    });

    it("translates the read-only reconnect requirement to Hebrew", () => {
        setLanguage("he");
        const message = googleDriveErrorMessage(
            new ApiError(
                "raw detail",
                409,
                "GOOGLE_DRIVE_WRITE_RECONNECT_REQUIRED",
            ),
        );
        expect(message).toContain("לקריאה בלבד");
        expect(message).not.toContain("raw detail");
    });

    it("renders Google import jobs with translated counts, not raw errors", () => {
        setLanguage("he");
        const job: Job = {
            id: "job-1",
            status: "completed",
            phase: "completed",
            current: 10,
            total: 10,
            kind: "google_drive",
            name: "Folder",
            destination: "/",
            error: "Google Drive import completed with skipped or failed items.",
            google_files: {
                total: 3,
                completed: 2,
                skipped: 1,
                failed: 0,
                errors: [
                    {
                        name: "Form",
                        code: "GOOGLE_DRIVE_UNSUPPORTED",
                        detail: "Unsupported Google Drive item type.",
                    },
                ],
            },
        };
        const transfer = fromJob(job);
        expect(transfer.name).toBe("Folder");
        expect(transfer.phase).toContain("יובא מ-Google Drive");
        expect(transfer.error).toBe("2 יובאו · 1 דולגו · 0 נכשלו");
        expect(transfer.error).not.toContain("skipped or failed");
    });
});
