import { afterEach, describe, expect, it, vi } from "vitest";

import {
  APIError,
  acknowledgeConfidentiality,
  bulkAutoBalanceTasks,
  bulkCallSplitTasks,
  bulkUpdateTaskDueDates,
  bulkUpdateTaskStatuses,
  changeOwnPassword,
  detectTaskPII,
  downloadTaskExport,
  fetchAdminMetrics,
  fetchCurrentUser,
  fetchPeopleActivity,
  fetchSecurityAuditEvents,
  logClientSecurityEvent,
  maskTaskPIIAudio,
  fetchTasks,
  fetchUsers,
  exportPeopleActivity,
  login,
  recordActivityHeartbeat,
  resetUserPassword,
  startTask,
  updateUser,
} from "@/lib/api";
import { clearSession, readSession, writeSession } from "@/lib/session";

const refreshUser = { id: "refresh-user", email: "refresh@test.com", full_name: "Annotator", role: "ANNOTATOR" as const };
const refreshedSession = { access_token: "renewed-access", refresh_token: "renewed-refresh", token_type: "bearer", user: refreshUser };

function deferredResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("activity heartbeat delivery", () => {
  const payload = {
    task_id: "first",
    active_seconds: 8,
    idle_seconds: 0,
    event_count: 2,
    started_at: "2026-12-12T04:00:00Z",
    ended_at: "2026-12-12T04:00:08Z",
  };

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("retries a transient failure once with the original organization and interval", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response("busy", { status: 503 }))
      .mockResolvedValueOnce(Response.json({ recorded: true }));
    const request = recordActivityHeartbeat("token", payload, "original-org");
    await vi.advanceTimersByTimeAsync(1000);
    await expect(request).resolves.toEqual({ recorded: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const [, init] of fetchMock.mock.calls) {
      expect(init?.keepalive).toBe(true);
      expect(init?.body).toEqual(JSON.stringify(payload));
      expect(new Headers(init?.headers).get("X-Organization-ID")).toBe("original-org");
    }
  });

  it("does not retry an authorization failure", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("denied", { status: 403 }));
    await expect(recordActivityHeartbeat("token", payload, "org")).rejects.toMatchObject({ status: 403 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("shared session refresh", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("shares refresh across JSON and download requests, including a late 401", async () => {
    writeSession("expired-access", "refresh-secret", refreshUser);
    const refresh = deferredResponse();
    const late = deferredResponse();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      const path = new URL(String(url)).pathname;
      if (path.endsWith("/auth/refresh")) return refresh.promise;
      if (new Headers(init?.headers).get("Authorization") === "Bearer expired-access") {
        if (path.endsWith("/auth/me")) return late.promise;
        return new Response("expired", { status: 401 });
      }
      return new Response(JSON.stringify({ total: 0 }));
    });
    const queue = fetchTasks("expired-access", { page: 1 });
    const download = downloadTaskExport("expired-access", { format: "csv" });
    const user = fetchCurrentUser("expired-access");
    await vi.waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/auth/refresh"))).toBe(true));
    refresh.resolve(new Response(JSON.stringify(refreshedSession)));
    await Promise.all([queue, download]);
    late.resolve(new Response("expired", { status: 401 }));
    await user;
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/auth/refresh"))).toHaveLength(1);
    expect(readSession().accessToken).toBe("renewed-access");
  });

  it.each(["logout", "new login", "failed old refresh"])("does not revive or overwrite a session after %s", async (action) => {
    writeSession(`expired-${action}`, "refresh-secret", refreshUser);
    const refresh = deferredResponse();
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response("expired", { status: 401 }))
      .mockImplementationOnce(() => refresh.promise);
    const request = fetchCurrentUser(`expired-${action}`);
    const rejected = expect(request).rejects.toMatchObject({ status: 401 });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    if (action === "logout") clearSession();
    else writeSession("other-access", "other-refresh", { ...refreshUser, id: "other-user" });
    refresh.resolve(action === "failed old refresh"
      ? new Response("invalid refresh", { status: 401 })
      : new Response(JSON.stringify(refreshedSession)));
    await rejected;
    expect(readSession().accessToken).toBe(action === "logout" ? null : "other-access");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("preserves login on a temporary refresh failure and allows another attempt", async () => {
    writeSession("busy-access", "refresh-secret", refreshUser);
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response("expired", { status: 401 }))
      .mockResolvedValueOnce(new Response("busy", { status: 503 }))
      .mockResolvedValueOnce(new Response("expired", { status: 401 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(refreshedSession)))
      .mockResolvedValueOnce(new Response(JSON.stringify(refreshUser)));
    await expect(fetchCurrentUser("busy-access")).rejects.toMatchObject({ status: 503 });
    expect(readSession().accessToken).toBe("busy-access");
    await expect(fetchCurrentUser("busy-access")).resolves.toMatchObject({ id: refreshUser.id });
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it("bounds a stalled refresh and releases it for a later retry", async () => {
    vi.useFakeTimers();
    writeSession("stalled-access", "refresh-secret", refreshUser);
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response("expired", { status: 401 }))
      .mockImplementationOnce(() => new Promise(() => {}));
    const request = fetchCurrentUser("stalled-access");
    const rejected = expect(request).rejects.toMatchObject({ status: 504 });
    await vi.advanceTimersByTimeAsync(10_000);
    await rejected;
    expect(readSession().accessToken).toBe("stalled-access");
    expect(vi.getTimerCount()).toBe(0);
    fetchMock.mockResolvedValueOnce(new Response("expired", { status: 401 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(refreshedSession)))
      .mockResolvedValueOnce(new Response(JSON.stringify(refreshUser)));
    await expect(fetchCurrentUser("stalled-access")).resolves.toMatchObject({ id: refreshUser.id });
  });
});

describe("API client error handling", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("times out a stalled queue request without retrying it", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
      })
    );
    const result = fetchTasks("test-token", { page: 1 });
    const rejected = expect(result).rejects.toMatchObject({ status: 504, message: expect.stringContaining("timed out") });
    await vi.advanceTimersByTimeAsync(30_000);
    await rejected;
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("cancels an obsolete queue request and clears its timeout", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
      })
    );
    const controller = new AbortController();
    const result = fetchTasks("test-token", { page: 1, signal: controller.signal });
    const rejected = expect(result).rejects.toMatchObject({ name: "AbortError" });
    controller.abort();
    await rejected;
    expect(vi.getTimerCount()).toBe(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("times out a stalled metrics request even when fetch ignores cancellation", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    const result = fetchAdminMetrics("test-token", { organizationId: "org-1" });
    const rejected = expect(result).rejects.toMatchObject({ status: 504, message: expect.stringContaining("metrics timed out") });
    await vi.advanceTimersByTimeAsync(30_000);
    await rejected;
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("cancels obsolete metrics requests without retrying or leaving timers", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    const controller = new AbortController();
    const result = fetchAdminMetrics("test-token", { signal: controller.signal });
    const rejected = expect(result).rejects.toMatchObject({ name: "AbortError" });
    controller.abort();
    await rejected;
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("enforces the queue deadline even if session refresh stalls", async () => {
    vi.useFakeTimers();
    writeSession("old-access", "old-refresh", {
      id: "user-1", email: "annotator@test.com", full_name: "Annotator", role: "ANNOTATOR",
    });
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "expired" }), { status: 401 }))
      .mockImplementationOnce(() => new Promise(() => {}));
    const result = fetchTasks("old-access", { page: 1 });
    const rejected = expect(result).rejects.toMatchObject({ status: 504 });
    await vi.advanceTimersByTimeAsync(30_000);
    await rejected;
  });

  it("wraps non-JSON error responses in APIError", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response("upstream unavailable", {
        status: 502,
        statusText: "Bad Gateway",
      })
    );

    await expect(login("admin@test.com", "password")).rejects.toMatchObject({
      name: "APIError",
      status: 502,
      message: "upstream unavailable",
    });

    fetchMock.mockRestore();
  });

  it("refreshes tokens and retries one authenticated request", async () => {
    writeSession("old-access", "old-refresh", {
      id: "user-1",
      email: "annotator@test.com",
      full_name: "Annotator",
      role: "ANNOTATOR",
    });

    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "expired" }), { status: 401 }))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            access_token: "new-access",
            refresh_token: "new-refresh",
            token_type: "bearer",
            user: {
              id: "user-1",
              email: "annotator@test.com",
              full_name: "Annotator",
              role: "ANNOTATOR",
            },
          }),
          { status: 200 }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ items: [], page: 1, page_size: 25, total: 0, status_counts: {} }),
          { status: 200 }
        )
      );

    await expect(fetchTasks("old-access", { page: 1 })).resolves.toMatchObject({ total: 0 });
    expect(readSession().accessToken).toBe("new-access");
    expect((fetchMock.mock.calls[2]?.[1]?.headers as Headers).get("Authorization")).toBe("Bearer new-access");

    fetchMock.mockRestore();
  });

  it("sends bulk task action payloads and selected export IDs", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify({ updated: [], errors: [] }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ updated: [], errors: [] }), { status: 200 }))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            matched_count: 10,
            updated_count: 10,
            skipped_count: 0,
            assignee_count: 2,
            protected_call_count: 0,
            protected_task_count: 0,
          }),
          { status: 200 }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            matched_count: 20,
            matched_call_count: 10,
            updated_count: 20,
            skipped_count: 0,
            assignee_count: 2,
            calls_per_assignee: 5,
            call_id_column: "call_id",
            protected_call_count: 0,
            protected_task_count: 0,
            assignments: [],
          }),
          { status: 200 }
        )
      )
      .mockResolvedValueOnce(
        new Response("task_id\n", {
          status: 200,
          headers: { "Content-Disposition": 'attachment; filename="selected.csv"' },
        })
      );

    await bulkUpdateTaskDueDates("admin-token", [
      { task_id: "task-1", version: 4, due_date: "2026-05-20" },
    ]);
    expect(new URL(String(fetchMock.mock.calls[0]?.[0])).pathname).toBe("/api/v1/tasks/bulk-due-date");
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({
      updates: [{ task_id: "task-1", version: 4, due_date: "2026-05-20" }],
    });

    await bulkUpdateTaskStatuses("admin-token", {
      status: "In Progress",
      comment: "Batch move",
      updates: [{ task_id: "task-1", version: 5 }],
    });
    expect(new URL(String(fetchMock.mock.calls[1]?.[0])).pathname).toBe("/api/v1/tasks/bulk-status");
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({
      status: "In Progress",
      comment: "Batch move",
      updates: [{ task_id: "task-1", version: 5 }],
    });

    await bulkAutoBalanceTasks("admin-token", {
      filters: { status: "Not Started", assignee_id: "unassigned" },
      assignee_ids: ["user-1", "user-2"],
      max_tasks: 50000,
    });
    expect(new URL(String(fetchMock.mock.calls[2]?.[0])).pathname).toBe("/api/v1/tasks/bulk-auto-balance");
    expect(JSON.parse(String(fetchMock.mock.calls[2]?.[1]?.body))).toEqual({
      filters: { status: "Not Started", assignee_id: "unassigned" },
      assignee_ids: ["user-1", "user-2"],
      max_tasks: 50000,
    });

    await bulkCallSplitTasks("admin-token", {
      filters: { status: "Not Started", assignee_id: "unassigned" },
      assignee_ids: ["user-1", "user-2"],
      calls_per_assignee: 5,
      call_id_column: "call_id",
      max_tasks: 50000,
    });
    expect(new URL(String(fetchMock.mock.calls[3]?.[0])).pathname).toBe("/api/v1/tasks/bulk-call-split");
    expect(JSON.parse(String(fetchMock.mock.calls[3]?.[1]?.body))).toEqual({
      filters: { status: "Not Started", assignee_id: "unassigned" },
      assignee_ids: ["user-1", "user-2"],
      calls_per_assignee: 5,
      call_id_column: "call_id",
      max_tasks: 50000,
    });

    await expect(
      downloadTaskExport("admin-token", { format: "csv", taskIds: ["task-1", "task-2"] })
    ).resolves.toMatchObject({ filename: "selected.csv" });
    const exportUrl = new URL(String(fetchMock.mock.calls[4]?.[0]));
    expect(exportUrl.pathname).toBe("/api/v1/exports/tasks");
    expect(exportUrl.searchParams.getAll("task_ids")).toEqual(["task-1", "task-2"]);

    fetchMock.mockRestore();
  });

  it("clears the session when refresh fails", async () => {
    writeSession("old-access", "bad-refresh", {
      id: "user-1",
      email: "annotator@test.com",
      full_name: "Annotator",
      role: "ANNOTATOR",
    });

    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "expired" }), { status: 401 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "invalid refresh" }), { status: 401 }));

    await expect(fetchTasks("old-access", { page: 1 })).rejects.toMatchObject({ status: 401 });
    expect(readSession().accessToken).toBeNull();
    expect(readSession().refreshToken).toBeNull();

    fetchMock.mockRestore();
  });

  it("sends admin metrics filters using backend query names", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          generated_at: new Date().toISOString(),
          filters: {},
          overview: {},
          status_counts: {},
          model_metrics: [],
          model_benchmarks: {
            best_model_source_key: null,
            best_model_source_label: null,
            best_model_average_wer: null,
            ranking: [],
            by_language: [],
            by_duration_bucket: [],
          },
          pii_metrics: {},
          masking_metrics: {
            masked_tasks: 0,
            scored_masked_tasks: 0,
            scored_intervals: 0,
            average_onset_error_ms: null,
            average_offset_error_ms: null,
            leaked_audio_duration_ms: 0,
            over_masked_duration_ms: 0,
            unscored_masked_tasks: 0,
            alignment_adjusted_tasks: 0,
            alignment_adjusted_intervals: 0,
            average_alignment_onset_adjustment_ms: null,
            average_alignment_offset_adjustment_ms: null,
            alignment_trimmed_duration_ms: 0,
            alignment_expanded_duration_ms: 0,
          },
          tagger_metrics: [],
          user_metrics: [],
          worst_tasks: [],
          worst_masking_tasks: [],
          masking_interval_drilldowns: [],
        }),
        { status: 200 }
      )
    );

    await fetchAdminMetrics("admin-token", {
      status: "Approved",
      assigneeId: "unassigned",
      jobId: "upload-1",
      language: "en",
      dateFrom: "2026-04-01",
      dateTo: "2026-04-24",
      organizationId: "org-iris2",
    });

    const url = new URL(String(fetchMock.mock.calls[0]?.[0]));
    const headers = new Headers(fetchMock.mock.calls[0]?.[1]?.headers);
    expect(url.pathname).toBe("/api/v1/metrics/admin");
    expect(url.searchParams.get("status")).toBe("Approved");
    expect(url.searchParams.get("assignee_id")).toBe("unassigned");
    expect(url.searchParams.get("job_id")).toBe("upload-1");
    expect(url.searchParams.get("language")).toBe("en");
    expect(url.searchParams.get("date_from")).toBe("2026-04-01");
    expect(url.searchParams.get("date_to")).toBe("2026-04-24");
    expect(headers.get("X-Organization-ID")).toBe("org-iris2");

    fetchMock.mockRestore();
  });

  it("loads and exports people activity without an organization header", async () => {
    writeSession("admin-token", "refresh-token", {
      id: "admin-1",
      email: "admin@test.com",
      full_name: "Admin",
      role: "ADMIN",
      default_organization_id: "org-1",
      organizations: [
        {
          id: "org-1",
          name: "Organization One",
          slug: "organization-one",
          is_active: true,
          settings: {
            metadata_enabled: false,
            pii_enabled: false,
            transcript_redaction_enabled: false,
            audio_masking_enabled: false,
            hiring_enabled: false,
            instructions: null,
          },
        },
      ],
    });
    const report = {
      generated_at: "2026-08-11T12:00:00Z",
      date_from: "2026-08-05",
      date_to: "2026-08-11",
      overall: {},
      daily: [],
      items: [],
    };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify(report), { status: 200 }))
      .mockResolvedValueOnce(
        new Response("user_email,active_seconds\n", {
          status: 200,
          headers: { "Content-Disposition": 'attachment; filename="people.csv"' },
        })
      );

    await fetchPeopleActivity("admin-token", {
      userIds: ["user-1", "user-2"],
      dateFrom: "2026-08-05",
      dateTo: "2026-08-11",
    });
    await expect(
      exportPeopleActivity("admin-token", {
        userIds: ["user-1", "user-2"],
        dateFrom: "2026-08-05",
        dateTo: "2026-08-11",
      })
    ).resolves.toMatchObject({ filename: "people.csv" });

    for (const call of fetchMock.mock.calls) {
      const url = new URL(String(call[0]));
      const headers = new Headers(call[1]?.headers);
      expect(url.searchParams.getAll("user_id")).toEqual(["user-1", "user-2"]);
      expect(url.searchParams.get("date_from")).toBe("2026-08-05");
      expect(url.searchParams.get("date_to")).toBe("2026-08-11");
      expect(headers.has("X-Organization-ID")).toBe(false);
    }
    expect(new URL(String(fetchMock.mock.calls[0]?.[0])).pathname).toBe(
      "/api/v1/metrics/people-activity"
    );
    expect(new URL(String(fetchMock.mock.calls[1]?.[0])).pathname).toBe(
      "/api/v1/metrics/people-activity/export"
    );

    fetchMock.mockRestore();
  });

  it("omits people activity user filters for an empty user selection", async () => {
    const report = {
      generated_at: "2026-08-11T12:00:00Z",
      date_from: "2026-08-05",
      date_to: "2026-08-11",
      overall: {},
      daily: [],
      items: [],
    };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify(report), { status: 200 }))
      .mockResolvedValueOnce(new Response("user_email,active_seconds\n", { status: 200 }));

    await fetchPeopleActivity("admin-token", { userIds: [] });
    await exportPeopleActivity("admin-token", { userIds: [] });

    for (const call of fetchMock.mock.calls) {
      const url = new URL(String(call[0]));
      expect(url.searchParams.has("user_id")).toBe(false);
      expect(url.searchParams.getAll("user_id")).toEqual([]);
    }

    fetchMock.mockRestore();
  });

  it("sends user management filters and update requests", async () => {
    const userPayload = {
      id: "user-1",
      email: "annotator@test.com",
      full_name: "Annotator",
      role: "ANNOTATOR",
      is_active: true,
      last_login_at: null,
      last_activity_at: null,
      assigned_task_count: 0,
      open_assigned_task_count: 0,
      completed_task_count: 0,
      approved_task_count: 0,
      assigned_duration_seconds: 0,
      open_assigned_duration_seconds: 0,
      completed_duration_seconds: 0,
      approved_duration_seconds: 0,
      assignment_load: "none",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify({ items: [userPayload] }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ...userPayload, role: "REVIEWER" }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(userPayload), { status: 200 }));

    await fetchUsers("admin-token", {
      search: "annotator",
      role: "ANNOTATOR",
      status: "active",
    });
    await updateUser("admin-token", "user-1", { role: "REVIEWER", is_active: false });
    await resetUserPassword("admin-token", "user-1", "NewPass@123");

    const listUrl = new URL(String(fetchMock.mock.calls[0]?.[0]));
    expect(listUrl.pathname).toBe("/api/v1/users");
    expect(listUrl.searchParams.get("search")).toBe("annotator");
    expect(listUrl.searchParams.get("role")).toBe("ANNOTATOR");
    expect(listUrl.searchParams.get("status")).toBe("active");
    expect(fetchMock.mock.calls[1]?.[1]?.method).toBe("PATCH");
    expect(fetchMock.mock.calls[1]?.[0]).toContain("/api/v1/users/user-1");
    expect(fetchMock.mock.calls[2]?.[1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[2]?.[0]).toContain("/api/v1/users/user-1/reset-password");

    fetchMock.mockRestore();
  });

  it("starts a task through the backend workflow endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ task: { id: "task-1", status: "In Progress" } }), { status: 200 })
    );

    await expect(startTask("annotator-token", "task-1")).resolves.toMatchObject({
      task: { id: "task-1", status: "In Progress" },
    });

    expect(fetchMock.mock.calls[0]?.[0]).toContain("/api/v1/tasks/task-1/start");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    fetchMock.mockRestore();
  });

  it("acknowledges the confidentiality notice through the auth endpoint", async () => {
    const acknowledgedAt = new Date().toISOString();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          access_token: "access-token",
          refresh_token: "refresh-token",
          token_type: "bearer",
          user: {
            id: "user-1",
            email: "annotator@test.com",
            full_name: "Annotator",
            role: "ANNOTATOR",
            confidentiality_acknowledged_at: acknowledgedAt,
            confidentiality_acknowledged_version: "2026-05-sensitive-data-v1",
          },
        }),
        { status: 200 }
      )
    );

    await expect(acknowledgeConfidentiality("access-token")).resolves.toMatchObject({
      user: {
        confidentiality_acknowledged_at: acknowledgedAt,
        confidentiality_acknowledged_version: "2026-05-sensitive-data-v1",
      },
    });

    expect(fetchMock.mock.calls[0]?.[0]).toContain("/api/v1/auth/confidentiality-acknowledgement");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    expect((fetchMock.mock.calls[0]?.[1]?.headers as Headers).get("Authorization")).toBe(
      "Bearer access-token"
    );
    fetchMock.mockRestore();
  });

  it("changes the signed-in user's password through the auth endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ message: "Password changed. Sign in with your new password." }), { status: 200 })
    );

    await expect(
      changeOwnPassword("access-token", {
        current_password: "OldPass@123",
        new_password: "NewPass@123",
      })
    ).resolves.toEqual({ message: "Password changed. Sign in with your new password." });

    expect(fetchMock.mock.calls[0]?.[0]).toContain("/api/v1/auth/change-password");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    expect((fetchMock.mock.calls[0]?.[1]?.headers as Headers).get("Authorization")).toBe("Bearer access-token");
    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(
      JSON.stringify({ current_password: "OldPass@123", new_password: "NewPass@123" })
    );
    fetchMock.mockRestore();
  });

  it("fetches the current session user through the auth endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: "user-1",
          email: "annotator@test.com",
          full_name: "Annotator",
          role: "ANNOTATOR",
          confidentiality_acknowledged_at: new Date().toISOString(),
          confidentiality_acknowledged_version: "2026-05-sensitive-data-v1",
        }),
        { status: 200 }
      )
    );

    await expect(fetchCurrentUser("access-token")).resolves.toMatchObject({
      email: "annotator@test.com",
      role: "ANNOTATOR",
    });

    expect(fetchMock.mock.calls[0]?.[0]).toContain("/api/v1/auth/me");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("GET");
    expect((fetchMock.mock.calls[0]?.[1]?.headers as Headers).get("Authorization")).toBe("Bearer access-token");
    fetchMock.mockRestore();
  });

  it("fetches admin security audit events with filters", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          items: [
            {
              id: "event-1",
              action: "EXPORT_TASKS",
              risk_level: "high",
              actor_email: "admin@test.com",
              actor_role: "ADMIN",
              resource_type: "export",
              resource_id: null,
              task_id: null,
              ip_address: "127.0.0.1",
              user_agent: "vitest",
              metadata: { format: "csv" },
              created_at: new Date().toISOString(),
            },
          ],
          page: 1,
          page_size: 25,
          total: 1,
        }),
        { status: 200 }
      )
    );

    await fetchSecurityAuditEvents("admin-token", {
      action: "EXPORT_TASKS",
      riskLevel: "high",
      page: 2,
      pageSize: 10,
    });

    const url = new URL(String(fetchMock.mock.calls[0]?.[0]));
    expect(url.pathname).toBe("/api/v1/security/audit-events");
    expect(url.searchParams.get("action")).toBe("EXPORT_TASKS");
    expect(url.searchParams.get("risk_level")).toBe("high");
    expect(url.searchParams.get("page")).toBe("2");
    expect(url.searchParams.get("page_size")).toBe("10");
    fetchMock.mockRestore();
  });

  it("logs client-side security events", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: "event-1",
          action: "ATTEMPT_PRINT",
          risk_level: "high",
          actor_email: "annotator@test.com",
          actor_role: "ANNOTATOR",
          resource_type: "client_security",
          resource_id: "user-1",
          task_id: null,
          ip_address: "127.0.0.1",
          user_agent: "vitest",
          metadata: { route: "/tasks/task-1" },
          created_at: new Date().toISOString(),
        }),
        { status: 200 }
      )
    );

    await expect(
      logClientSecurityEvent("access-token", {
        action: "ATTEMPT_PRINT",
        metadata: { route: "/tasks/task-1" },
      })
    ).resolves.toMatchObject({ action: "ATTEMPT_PRINT" });

    expect(fetchMock.mock.calls[0]?.[0]).toContain("/api/v1/security/client-events");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    expect((fetchMock.mock.calls[0]?.[1]?.headers as Headers).get("Authorization")).toBe("Bearer access-token");
    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(
      JSON.stringify({ action: "ATTEMPT_PRINT", metadata: { route: "/tasks/task-1" } })
    );
    fetchMock.mockRestore();
  });

  it("sends the selected PII audio mask mode", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          task_id: "task-1",
          masked_audio_url: "/api/v1/media/audio/token",
          mask_mode: "beep",
          expires_in_seconds: 300,
          masked_intervals: [],
          accepted_intervals: [],
          alignment_intervals: [],
          words: [],
          generated_at: new Date().toISOString(),
        }),
        { status: 200 }
      )
    );

    await maskTaskPIIAudio("annotator-token", "task-1", false, "beep");

    const url = new URL(String(fetchMock.mock.calls[0]?.[0]));
    expect(url.pathname).toBe("/api/v1/tasks/task-1/mask-pii-audio");
    expect(url.searchParams.get("mask_mode")).toBe("beep");
    expect(url.searchParams.get("force")).toBeNull();
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    fetchMock.mockRestore();
  });

  it("sends adjusted PII mask intervals when regenerating masked audio", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          task_id: "task-1",
          masked_audio_url: "/api/v1/media/audio/token",
          mask_mode: "silence",
          expires_in_seconds: 300,
          masked_intervals: [{ start_seconds: 0.1, end_seconds: 0.6, labels: ["PHONE"], text: "1234567890" }],
          accepted_intervals: [{ start_seconds: 0.1, end_seconds: 0.6, labels: ["PHONE"], text: "1234567890" }],
          alignment_intervals: [{ start_seconds: 0.08, end_seconds: 0.62, labels: ["PHONE"], text: "1234567890" }],
          words: [],
          generated_at: new Date().toISOString(),
        }),
        { status: 200 }
      )
    );

    await maskTaskPIIAudio("annotator-token", "task-1", false, "silence", [
      { start_seconds: 0.1, end_seconds: 0.6, labels: ["PHONE"], text: "1234567890" },
    ]);

    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(
      JSON.stringify({
        mask_intervals: [{ start_seconds: 0.1, end_seconds: 0.6, labels: ["PHONE"], text: "1234567890" }],
      })
    );
    fetchMock.mockRestore();
  });

  it("requests backend hybrid PII detection for the final transcript", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          pii_annotations: [
            {
              id: "auto-account",
              label: "ACCOUNT_NUMBER",
              start: 8,
              end: 12,
              value: "4829",
              source: "regex",
              confidence: 0.9,
            },
          ],
        }),
        { status: 200 }
      )
    );

    await expect(detectTaskPII("annotator-token", "Account 4829", true)).resolves.toMatchObject({
      pii_annotations: [{ label: "ACCOUNT_NUMBER", value: "4829" }],
    });

    const url = new URL(String(fetchMock.mock.calls[0]?.[0]));
    expect(url.pathname).toBe("/api/v1/tasks/detect-pii");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(JSON.stringify({ transcript: "Account 4829", include_ml: true }));
    fetchMock.mockRestore();
  });

  it("keeps all-model PII detection alive long enough for cold ML warmup", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementationOnce((_url, init) => {
      return new Promise<Response>((resolve, reject) => {
        const signal = init?.signal as AbortSignal | undefined;
        signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        window.setTimeout(() => {
          resolve(
            new Response(
              JSON.stringify({
                pii_annotations: [
                  {
                    id: "ml-person",
                    label: "PERSON",
                    start: 0,
                    end: 5,
                    value: "Maria",
                    source: "gliner",
                    confidence: 0.91,
                  },
                ],
              }),
              { status: 200 }
            )
          );
        }, 150_000);
      });
    });

    const detection = detectTaskPII("annotator-token", "Maria lives near Madrid", true);
    await vi.advanceTimersByTimeAsync(150_000);

    await expect(detection).resolves.toMatchObject({
      pii_annotations: [{ label: "PERSON", value: "Maria" }],
    });
    fetchMock.mockRestore();
    vi.useRealTimers();
  });
});
