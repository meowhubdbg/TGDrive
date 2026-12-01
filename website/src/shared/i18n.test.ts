import { describe, expect, it } from "vitest";
import { getLanguage, readLanguage, setLanguage, t } from "./i18n";
import { deviceUploadMessage } from "../features/transfers/deviceUploadStatus";
import { historyDuration } from "../features/performance/PerformancePanel";
import type { Transfer } from "../features/transfers/transfers";

const local = (change: Partial<Transfer> = {}): Transfer => ({
    key: "device-file",
    name: "Photo.jpg",
    size: 100,
    total: 100,
    current: 0,
    lastModified: 0,
    destination: "/",
    initiatedHere: true,
    state: "queued",
    phase: "Waiting to send from this device",
    ...change,
});

describe("language system", () => {
    it("defaults to Hebrew", () => {
        expect(readLanguage()).toBe("he");
        expect(getLanguage()).toBe("he");
        expect(t("My Files")).toBe("הקבצים שלי");
        expect(t("Transfers")).toBe("העברות");
    });

    it("renders English when English is chosen", () => {
        setLanguage("en");
        expect(getLanguage()).toBe("en");
        expect(t("My Files")).toBe("My Files");
        expect(t("Transfers")).toBe("Transfers");
        expect(t("Try Again in {seconds}s", { seconds: 5 })).toBe(
            "Try Again in 5s",
        );
        expect(deviceUploadMessage([local()])).toBe("Keep this tab open");
    });

    it("renders Hebrew when Hebrew is chosen", () => {
        setLanguage("he");
        expect(getLanguage()).toBe("he");
        expect(t("My Files")).toBe("הקבצים שלי");
        expect(t("Transfers")).toBe("העברות");
        expect(t("Try Again in {seconds}s", { seconds: 5 })).toBe(
            "נסה שוב בעוד 5 שניות",
        );
        expect(deviceUploadMessage([local()])).toBe(
            "השאר את הלשונית הזו פתוחה",
        );
        expect(
            deviceUploadMessage([local({ state: "error", jobId: "job-1" })]),
        ).toBe("אפשר לסגור את הלשונית הזו");
    });

    it("switches back and forth without losing either language", () => {
        setLanguage("en");
        expect(t("Uploads complete")).toBe("Uploads complete");
        setLanguage("he");
        expect(t("Uploads complete")).toBe("ההעלאות הושלמו");
        setLanguage("en");
        expect(t("Uploads complete")).toBe("Uploads complete");
    });

    it("interpolates placeholders in both languages", () => {
        setLanguage("en");
        expect(
            t(
                "Cancel {count} unfinished {operation}? Files already in your drive will be kept.",
                { count: 2, operation: t("transfers") },
            ),
        ).toBe(
            "Cancel 2 unfinished transfers? Files already in your drive will be kept.",
        );
        setLanguage("he");
        expect(
            t(
                "Cancel {count} unfinished {operation}? Files already in your drive will be kept.",
                { count: 2, operation: t("transfers") },
            ),
        ).toBe("לבטל 2 העברות לא גמורות? קבצים שכבר בכונן שלך יישמרו.");
    });

    it("renders Hebrew durations with full words", () => {
        setLanguage("he");
        expect(historyDuration(225)).toBe("3 דקות 45 שניות");
        expect(historyDuration(3600)).toBe("1 שעה");
        expect(historyDuration(90000)).toBe("1 יום 1 שעה");
        expect(historyDuration(45)).toBe("45 שניות");
        setLanguage("en");
        expect(historyDuration(225)).toBe("3 min 45 sec");
        expect(historyDuration(3600)).toBe("1 hr");
        expect(historyDuration(90000)).toBe("1 day 1 hr");
    });

    it("falls back to the English key for untranslated strings", () => {
        setLanguage("he");
        expect(t("No such string in the dictionary")).toBe(
            "No such string in the dictionary",
        );
    });
});
