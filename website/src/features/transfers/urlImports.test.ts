import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../../shared/api";
import { fileHostErrorMessage, fromJob, TransferManager } from "./transfers";
import type { Job } from "../../shared/types";
import { setLanguage } from "../../shared/i18n";

setLanguage("en");

const job: Job = {
    id: "remote-job",
    kind: "remote",
    name: "movie.mov",
    status: "running",
    phase: "checking_source",
    current: 0,
    total: 0,
};
const requestId = "url-import-request-0001";
function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((done) => {
        resolve = done;
    });
    return { promise, resolve };
}
beforeEach(() => {
    const data = new Map<string, string>();
    vi.stubGlobal("localStorage", {
        get length() {
            return data.size;
        },
        key: (index: number) => [...data.keys()][index] ?? null,
        removeItem: (key: string) => data.delete(key),
        getItem: (key: string) => data.get(key) || null,
        setItem: (key: string, value: string) => data.set(key, value),
    });
    vi.stubGlobal("window", new EventTarget());
});
afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
});

it("publishes an immediate source-check row while the start request is pending", async () => {
    const response = deferred<{ status: string; id: string }>();
    vi.spyOn(api, "remote").mockReturnValue(response.promise);
    const manager = new TransferManager();
    manager.startRemote(
        "https://files.example/movie.mov?token=private",
        "/",
        false,
        requestId,
    );
    expect(manager.snapshot()).toEqual([
        expect.objectContaining({
            phase: "Starting URL import…",
            stage: "checking_source",
            remoteRequestId: requestId,
        }),
    ]);
    expect(
        localStorage.getItem("tgdrive.uploads.v2:" + manager.snapshot()[0].key),
    ).not.toContain("token=private");
    response.resolve({ status: "ok", id: job.id });
    await vi.waitFor(() => expect(manager.snapshot()[0].jobId).toBe(job.id));
});

it("cancels by request identity before the job ID arrives and ignores a late start", async () => {
    const response = deferred<{ status: string; id: string }>();
    vi.spyOn(api, "remote").mockReturnValue(response.promise);
    const cancel = vi.spyOn(api, "cancelRemoteRequest").mockResolvedValue({
        id: job.id,
        data: { ...job, status: "cancelled" },
    });
    const manager = new TransferManager();
    const key = manager.startRemote(
        "https://files.example/movie.mov",
        "/",
        false,
        requestId,
    );
    await manager.cancel(key);
    expect(cancel).toHaveBeenCalledWith(requestId);
    response.resolve({ status: "ok", id: job.id });
    await Promise.resolve();
    await Promise.resolve();
    expect(manager.snapshot()[0].state).toBe("cancelled");
});

it("recovers a lost start response without posting a second import", async () => {
    const post = vi
        .spyOn(api, "remote")
        .mockRejectedValue(new Error("response lost"));
    vi.spyOn(api, "remoteRequest").mockResolvedValue({ id: job.id, data: job });
    const manager = new TransferManager();
    manager.startRemote(
        "https://files.example/movie.mov",
        "/",
        false,
        requestId,
    );
    await vi.waitFor(() => expect(manager.snapshot()[0].jobId).toBe(job.id));
    expect(post).toHaveBeenCalledTimes(1);
    expect(manager.snapshot()[0].state).toBe("uploading");
});

it("merges a job found by polling before the start response", async () => {
    const response = deferred<{ status: string; id: string }>();
    vi.spyOn(api, "remote").mockReturnValue(response.promise);
    const manager = new TransferManager();
    manager.startRemote(
        "https://files.example/movie.mov",
        "/",
        false,
        requestId,
    );
    manager.addJob(job.id, "movie.mov", "/", "remote");
    response.resolve({ status: "ok", id: job.id });
    await vi.waitFor(() => expect(manager.snapshot()).toHaveLength(1));
    expect(manager.snapshot()[0].remoteRequestId).toBe(requestId);
});

it("names queue and storage states without a made-up preflight percentage", () => {
    expect(fromJob(job, "remote").phase).toBe("Checking source…");
    expect(fromJob({ ...job, download_mode: "queued" }, "remote").phase).toBe(
        "Waiting for a source connection",
    );
    expect(
        fromJob(
            { ...job, phase: "downloading", download_mode: "warm" },
            "remote",
        ).phase,
    ).toBe("Queued · receiving slowly");
    expect(
        fromJob({ ...job, download_mode: "waiting_storage" }, "remote").phase,
    ).toBe("Waiting for temporary storage");
});

it("shows a source retry countdown and its bounded attempt count", () => {
    vi.spyOn(Date, "now").mockReturnValue(100_000);
    const state = fromJob(
        {
            ...job,
            phase: "source_retry_wait",
            retry_at: 104,
            source_attempt: 2,
            source_max_attempts: 4,
        },
        "remote",
    );
    expect(state.state).toBe("uploading");
    expect(state.phase).toBe(
        "Source interrupted · retrying automatically in 4s · attempt 2 of 4",
    );
    expect(state.phase).not.toContain("Telegram");
});

it("shows file-host source, counts and translated errors without raw detail", () => {
    const state = fromJob(
        {
            ...job,
            kind: "file_host",
            source: "mega",
            name: "Root",
            phase: "downloading",
            current: 10,
            total: 20,
            file_host_files: {
                total: 3,
                completed: 1,
                skipped: 0,
                failed: 0,
                errors: [],
            },
        },
        "remote",
    );
    expect(state.phase).toBe("Importing from MEGA · 1/3 files");
    expect(state.name).toBe("Root");
    const failed = fromJob(
        {
            ...job,
            kind: "file_host",
            source: "mediafire",
            status: "error",
            phase: "error",
            error: "raw provider detail",
            error_code: "quota",
        },
        "remote",
    );
    expect(failed.error).toBe(
        "The provider download quota is exhausted. Wait and retry later.",
    );
    expect(failed.error).not.toContain("raw");
    expect(fileHostErrorMessage("missing_key")).toContain("decryption key");
});

it("shows a quota wait with the next attempt time, keeping progress and no error", () => {
    vi.spyOn(Date, "now").mockReturnValue(100_000);
    const waiting = fromJob(
        {
            ...job,
            kind: "file_host",
            source: "mega",
            phase: "quota_wait",
            current: 10,
            total: 20,
            retry_at: 100 + 30 * 60,
            error: "raw provider detail",
            error_code: "quota",
        },
        "remote",
    );
    expect(waiting.state).toBe("uploading");
    expect(waiting.stage).toBe("quota_wait");
    expect(waiting.phase).toBe(
        "Waiting for MEGA quota · resuming automatically · next attempt in about 30 min",
    );
    expect(waiting.error).toBeUndefined();
    expect(waiting.current).toBe(10);
    expect(waiting.total).toBe(20);
    const hours = fromJob(
        {
            ...job,
            kind: "file_host",
            source: "mediafire",
            phase: "quota_wait",
            current: 10,
            total: 20,
            retry_at: 100 + 2 * 3600,
        },
        "remote",
    );
    expect(hours.phase).toBe(
        "Waiting for MediaFire quota · resuming automatically · next attempt in about 2 h",
    );
    const due = fromJob(
        {
            ...job,
            kind: "file_host",
            source: "mega",
            phase: "quota_wait",
            current: 10,
            total: 20,
            retry_at: 90,
        },
        "remote",
    );
    expect(due.phase).toBe(
        "Waiting for MEGA quota · resuming automatically",
    );
    setLanguage("he");
    try {
        expect(
            fromJob(
                {
                    ...job,
                    kind: "file_host",
                    source: "mega",
                    phase: "quota_wait",
                    current: 10,
                    total: 20,
                    retry_at: 100 + 30 * 60,
                },
                "remote",
            ).phase,
        ).toBe(
            "ממתין למכסת MEGA · ימשיך אוטומטית · ניסיון הבא בעוד כ־30 דקות",
        );
    } finally {
        setLanguage("en");
    }
});
