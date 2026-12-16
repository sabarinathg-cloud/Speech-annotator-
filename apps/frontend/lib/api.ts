import type {
  AdminUser,
  AdminMetricsResponse,
  DeliveryMetricsResponse,
  TaskProgressResponse,
  ActivityHeartbeatRequest,
  ActivityHeartbeatResponse,
  AudioMaskInterval,
  AudioMaskMode,
  BulkAutoBalanceRequest,
  BulkAutoBalanceResponse,
  BulkCallSplitRequest,
  BulkCallSplitResponse,
  ChangePasswordRequest,
  ChangePasswordResponse,
  ClientSecurityAction,
  ColumnMappingRequest,
  DetectPIIResponse,
  HiringAdminAssignmentReview,
  HiringAudioBucketListResponse,
  HiringAssessmentDeleteResponse,
  HiringAssessmentDetail,
  HiringAssessmentListResponse,
  HiringAssignmentInviteResponse,
  HiringAssignmentListResponse,
  HiringAssignmentSummary,
  HiringAuditEventListResponse,
  HiringCandidateAssignmentDetail,
  HiringDeepgramReferenceResult,
  HiringDecision,
  HiringImportResponse,
  HiringMetadataField,
  HiringPIIEntry,
  HiringRankingResponse,
  HiringRubricField,
  HiringSubmissionValidationStatus,
  JobStatus,
  Organization,
  OrganizationDeleteResponse,
  OrganizationListResponse,
  OrganizationMemberListResponse,
  OrganizationQuestionnaire,
  OrganizationQuestionnaireUpsertRequest,
  OrganizationSettings,
  PeopleActivityHourlyResponse,
  PeopleActivityResponse,
  PIIAnnotation,
  PIILabel,
  PIILabelCreateRequest,
  PIILabelUpdateRequest,
  Role,
  SecurityAuditEventListResponse,
  SecurityAuditEvent,
  QuestionnaireAnswers,
  TaskAudioGroup,
  TaskAudioAlignmentResponse,
  TaskDetail,
  TaskListResponse,
  TaskMaskedAudioResponse,
  TaskStatus,
  TokenResponse,
  User,
  UserStatusFilter,
  UploadValidationResult
} from "@outcomes/shared-types";

import { resolveApiBaseUrl } from "@/lib/api-config";
import { clearSession, readActiveOrganizationId, readSession, writeSession } from "@/lib/session";

function apiUrl(path: string): string {
  return `${resolveApiBaseUrl()}${path}`;
}

export class APIError extends Error {
  status: number;
  payload: unknown;

  constructor(message: string, status: number, payload: unknown) {
    super(message);
    this.name = "APIError";
    this.status = status;
    this.payload = payload;
  }
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  token?: string,
  allowRefresh = true,
  organizationScoped = true
): Promise<T> {
  const { response, payload } = await performRequest(path, init, token, organizationScoped);
  if (!response.ok) {
    if (response.status === 401 && token && allowRefresh && path !== "/auth/refresh") {
      const refreshed = await refreshStoredSession(token);
      if (refreshed) {
        return request<T>(path, init, refreshed.access_token, false, organizationScoped);
      }
    }
    const message = extractErrorMessage(payload, response.statusText || `HTTP ${response.status}`);
    throw new APIError(message, response.status, payload);
  }
  return payload as T;
}

async function performRequest(
  path: string,
  init: RequestInit = {},
  token?: string,
  organizationScoped = true
): Promise<{ response: Response; payload: unknown }> {
  const headers = new Headers(init.headers || {});
  if (!headers.has("Content-Type") && !(init.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
    const organizationId = organizationScoped ? activeOrganizationHeaderValue() : null;
    if (organizationId && !headers.has("X-Organization-ID")) {
      headers.set("X-Organization-ID", organizationId);
    }
  }
  const response = await fetch(apiUrl(path), { ...init, headers });
  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }
  if (!response.ok) {
    return { response, payload };
  }
  return { response, payload };
}

async function requestBlob(
  path: string,
  token: string,
  allowRefresh = true,
  organizationScoped = true
): Promise<{ blob: Blob; filename: string | null }> {
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  const organizationId = organizationScoped ? activeOrganizationHeaderValue() : null;
  if (organizationId) {
    headers["X-Organization-ID"] = organizationId;
  }
  const response = await fetch(apiUrl(path), { headers });
  if (!response.ok) {
    if (response.status === 401 && allowRefresh) {
      const refreshed = await refreshStoredSession(token);
      if (refreshed) {
        return requestBlob(path, refreshed.access_token, false, organizationScoped);
      }
    }
    let payload: unknown = null;
    const text = await response.text();
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch {
        payload = text;
      }
    }
    throw new APIError(
      extractErrorMessage(payload, response.statusText || `HTTP ${response.status}`),
      response.status,
      payload
    );
  }
  return {
    blob: await response.blob(),
    filename: filenameFromContentDisposition(response.headers.get("Content-Disposition")),
  };
}

function filenameFromContentDisposition(value: string | null): string | null {
  if (!value) return null;
  const filenameMatch = value.match(/filename="?([^";]+)"?/i);
  return filenameMatch?.[1] ?? null;
}

function activeOrganizationHeaderValue(): string | null {
  const stored = readActiveOrganizationId();
  if (stored) return stored;
  const session = readSession();
  const activeOrganizations = (session.user?.organizations ?? []).filter((organization) => organization.is_active);
  if (session.user?.default_organization_id && activeOrganizations.some((organization) => organization.id === session.user?.default_organization_id)) {
    return session.user.default_organization_id;
  }
  return activeOrganizations[0]?.id ?? null;
}

// Retain the last successful attempt so a late 401 can reuse its result.
// The result is usable only while its tokens still match the stored session.
let sessionRefresh: { accessToken: string; refreshToken: string; promise: Promise<TokenResponse | null> } | null = null;

async function refreshStoredSession(failedAccessToken: string): Promise<TokenResponse | null> {
  const session = readSession();
  let attempt = sessionRefresh;
  if (!attempt || attempt.accessToken !== failedAccessToken ||
      (session.accessToken === failedAccessToken && session.refreshToken !== attempt.refreshToken)) {
    if (session.accessToken !== failedAccessToken || !session.refreshToken) return null;
    attempt = {
      accessToken: failedAccessToken,
      refreshToken: session.refreshToken,
      promise: performSessionRefresh(failedAccessToken, session.refreshToken),
    };
    sessionRefresh = attempt;
  }
  try {
    const refreshed = await attempt.promise;
    const current = readSession();
    if (!refreshed && sessionRefresh === attempt) sessionRefresh = null;
    return refreshed && current.accessToken === refreshed.access_token && current.refreshToken === refreshed.refresh_token
      ? refreshed
      : null;
  } catch (error) {
    if (sessionRefresh === attempt) sessionRefresh = null;
    throw error;
  }
}

async function performSessionRefresh(accessToken: string, refreshToken: string): Promise<TokenResponse | null> {
  const controller = new AbortController();
  let timeout: ReturnType<typeof setTimeout>;
  const deadline = new Promise<never>((_resolve, reject) => {
    timeout = setTimeout(() => {
      const error = new APIError("Session refresh timed out. Please retry.", 504, null);
      reject(error);
      controller.abort(error);
    }, 10_000);
  });
  const sessionUnchanged = () => {
    const current = readSession();
    return current.accessToken === accessToken && current.refreshToken === refreshToken;
  };
  try {
    const data = await Promise.race([deadline, request<TokenResponse>(
      "/auth/refresh",
      {
        method: "POST",
        body: JSON.stringify({ refresh_token: refreshToken }),
        signal: controller.signal,
      },
      undefined,
      false
    )]);
    if (!sessionUnchanged()) return null;
    writeSession(data.access_token, data.refresh_token, data.user);
    return data;
  } catch (error) {
    if (error instanceof APIError && (error.status === 401 || error.status === 403)) {
      if (sessionUnchanged()) clearSession();
      return null;
    }
    // A busy server or network failure is not an invalid login.
    throw error;
  } finally {
    clearTimeout(timeout!);
  }
}

function extractErrorMessage(payload: unknown, fallback: string): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const detail = (payload as { detail?: unknown }).detail;
    if (detail && typeof detail === "object" && "message" in detail) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message.trim()) return message;
    }
    if (typeof detail === "string" && detail.trim()) return detail;
    if (Array.isArray(detail) && detail.length > 0) {
      const messages = detail
        .map((item) => {
          if (!item || typeof item !== "object") return "";
          const validation = item as { loc?: unknown; msg?: unknown };
          const location = Array.isArray(validation.loc)
            ? validation.loc
                .filter((part) => part !== "body" && part !== "query" && part !== "path")
                .map(String)
                .join(".")
            : "";
          const message = typeof validation.msg === "string" ? validation.msg : "";
          if (!message) return "";
          return location ? `${location}: ${message}` : message;
        })
        .filter(Boolean)
        .slice(0, 3);
      return messages.length ? messages.join("; ") : "Request validation failed";
    }
  }
  if (typeof payload === "string" && payload.trim()) {
    const cleaned = payload
      .replace(/<script[\s\S]*?<\/script>/gi, "")
      .replace(/<style[\s\S]*?<\/style>/gi, "")
      .replace(/<[^>]+>/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    return (cleaned || payload.trim()).slice(0, 240);
  }
  return fallback || "Request failed";
}

export async function login(email: string, password: string): Promise<TokenResponse> {
  return request<TokenResponse>("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password })
  });
}

export async function refreshSession(refreshToken: string): Promise<TokenResponse> {
  return request<TokenResponse>(
    "/auth/refresh",
    { method: "POST", body: JSON.stringify({ refresh_token: refreshToken }) },
    undefined,
    false
  );
}

export async function fetchCurrentUser(token: string, options?: { sessionCheck: boolean }): Promise<User> {
  return request<User>(options?.sessionCheck ? "/auth/me?session_check=true" : "/auth/me", { method: "GET" }, token);
}

export async function acknowledgeConfidentiality(token: string): Promise<TokenResponse> {
  return request<TokenResponse>(
    "/auth/confidentiality-acknowledgement",
    { method: "POST" },
    token,
    false
  );
}

export async function changeOwnPassword(
  token: string,
  payload: ChangePasswordRequest
): Promise<ChangePasswordResponse> {
  return request<ChangePasswordResponse>(
    "/auth/change-password",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function fetchTasks(
  token: string,
  params: {
    status?: TaskStatus;
    search?: string;
    assigneeId?: string;
    jobId?: string;
    language?: string;
    dateFrom?: string;
    dateTo?: string;
    page?: number;
    pageSize?: number;
    signal?: AbortSignal;
  }
): Promise<TaskListResponse> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.search) query.set("search", params.search);
  if (params.assigneeId) query.set("assignee_id", params.assigneeId);
  if (params.jobId) query.set("job_id", params.jobId);
  if (params.language) query.set("language", params.language);
  if (params.dateFrom) query.set("date_from", params.dateFrom);
  if (params.dateTo) query.set("date_to", params.dateTo);
  if (params.page) query.set("page", String(params.page));
  if (params.pageSize) query.set("page_size", String(params.pageSize));
  const controller = new AbortController();
  const cancel = () => controller.abort(params.signal?.reason);
  if (params.signal?.aborted) cancel();
  else params.signal?.addEventListener("abort", cancel, { once: true });
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, 30_000);
  let onAbort: () => void = () => {};
  const aborted = new Promise<never>((_resolve, reject) => {
    onAbort = () => reject(controller.signal.reason);
    controller.signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    if (controller.signal.aborted) throw controller.signal.reason;
    return await Promise.race([
      request<TaskListResponse>(`/tasks?${query.toString()}`, { method: "GET", signal: controller.signal }, token),
      aborted,
    ]);
  } catch (error) {
    if (timedOut) throw new APIError("Loading tasks timed out. Please retry or narrow your filters.", 504, null);
    throw error;
  } finally {
    clearTimeout(timer);
    controller.signal.removeEventListener("abort", onAbort);
    params.signal?.removeEventListener("abort", cancel);
  }
}

export async function fetchTask(token: string, taskId: string, signal?: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/tasks/${taskId}`, { method: "GET", signal }, token);
}

export async function fetchNextTask(token: string): Promise<{ task_id: string | null }> {
  return request<{ task_id: string | null }>("/tasks/next", { method: "GET" }, token);
}

export async function claimTask(token: string, taskId: string): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(`/tasks/${taskId}/claim`, { method: "POST" }, token);
}

export async function startTask(token: string, taskId: string): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(`/tasks/${taskId}/start`, { method: "POST" }, token);
}

export async function claimNextTask(token: string): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>("/tasks/next/claim", { method: "POST" }, token);
}

export async function fetchTaskActivity(token: string, taskId: string): Promise<{ items: TaskActivityItem[] }> {
  return request<{ items: TaskActivityItem[] }>(`/tasks/${taskId}/activity`, { method: "GET" }, token);
}

export async function generateTaskAlignment(
  token: string,
  taskId: string,
  force = false
): Promise<TaskAudioAlignmentResponse> {
  const suffix = force ? "?force=true" : "";
  return request<TaskAudioAlignmentResponse>(`/tasks/${taskId}/alignment${suffix}`, { method: "POST" }, token);
}

export async function maskTaskPIIAudio(
  token: string,
  taskId: string,
  force = false,
  maskMode: AudioMaskMode = "silence",
  maskIntervals?: AudioMaskInterval[]
): Promise<TaskMaskedAudioResponse> {
  const params = new URLSearchParams({ mask_mode: maskMode });
  if (force) params.set("force", "true");
  const suffix = `?${params.toString()}`;
  return request<TaskMaskedAudioResponse>(
    `/tasks/${taskId}/mask-pii-audio${suffix}`,
    {
      method: "POST",
      body: maskIntervals ? JSON.stringify({ mask_intervals: maskIntervals }) : undefined,
    },
    token
  );
}

export async function fetchAudioURL(
  token: string,
  taskId: string,
  signal?: AbortSignal
): Promise<{ url: string; expires_in_seconds: number }> {
  return request<{ url: string; expires_in_seconds: number }>(
    `/tasks/${taskId}/audio-url`,
    { method: "GET", signal },
    token
  );
}

export async function fetchComparisonAudioURL(
  token: string,
  taskId: string,
  kind: "original" | "masked"
): Promise<{ url: string; expires_in_seconds: number }> {
  return request<{ url: string; expires_in_seconds: number }>(
    `/tasks/${taskId}/comparison-audio-url?kind=${kind}`,
    { method: "GET" },
    token
  );
}

export async function fetchTaskAudioGroup(token: string, taskId: string, signal?: AbortSignal): Promise<TaskAudioGroup> {
  return request<TaskAudioGroup>(`/tasks/${taskId}/audio-group`, { method: "GET", signal }, token);
}

export async function saveTaskAudioGroupFullTranscript(
  token: string,
  taskId: string,
  payload: { transcript: string; review_version: number | null }
): Promise<TaskAudioGroup> {
  return request<TaskAudioGroup>(
    `/tasks/${taskId}/audio-group/full-transcript`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchTranscript(
  token: string,
  taskId: string,
  payload: { version: number; final_transcript: string }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/transcript`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchTaskCombined(
  token: string,
  taskId: string,
  payload: {
    version: number;
    final_transcript?: string | null;
    notes?: string | null;
    status?: TaskStatus | null;
    comment?: string | null;
    speaker_gender?: string | null;
    speaker_role?: string | null;
    language?: string | null;
    channel?: string | null;
    duration_seconds?: number | null;
    due_date?: string | null;
    custom_metadata?: Record<string, unknown> | null;
    pii_annotations?: PIIAnnotation[] | null;
  }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchMetadata(
  token: string,
  taskId: string,
  payload: {
    version: number;
    speaker_gender?: string | null;
    speaker_role?: string | null;
    language?: string | null;
    channel?: string | null;
    duration_seconds?: number | null;
    custom_metadata?: Record<string, unknown>;
  }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/metadata`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchNotes(
  token: string,
  taskId: string,
  payload: { version: number; notes: string | null }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/notes`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchStatus(
  token: string,
  taskId: string,
  payload: { version: number; status: TaskStatus; comment?: string }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/status`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchPII(
  token: string,
  taskId: string,
  payload: { version: number; pii_annotations: PIIAnnotation[] }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/pii`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function patchQuestionnaireAnswers(
  token: string,
  taskId: string,
  payload: {
    version: number;
    questionnaire_answers: QuestionnaireAnswers;
    status?: TaskStatus | null;
    comment?: string | null;
  }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/questionnaire-answers`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function detectTaskPII(
  token: string,
  transcript: string,
  includeMl = false,
  timeoutMs = includeMl ? 180_000 : 45_000
): Promise<DetectPIIResponse> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await request<DetectPIIResponse>(
      "/tasks/detect-pii",
      {
        method: "POST",
        body: JSON.stringify({ transcript, include_ml: includeMl }),
        signal: controller.signal,
      },
      token
    );
  } finally {
    window.clearTimeout(timeout);
  }
}

export async function patchTaskAssignee(
  token: string,
  taskId: string,
  payload: { version: number; assignee_id: string | null }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/assignee`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function createTaskAssignmentCopy(
  token: string,
  taskId: string,
  payload: { version: number; assignee_id: string }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}/assignment-copy`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function patchTaskDueDate(
  token: string,
  taskId: string,
  payload: { version: number; due_date: string | null }
): Promise<{ task: TaskDetail }> {
  return request<{ task: TaskDetail }>(
    `/tasks/${taskId}`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function bulkAssignTasks(
  token: string,
  assignments: Array<{ task_id: string; version: number; assignee_id: string | null }>
): Promise<{ updated: Array<{ task: TaskDetail }>; errors: Array<{ task_id: string; status_code: number; message: string }> }> {
  return request(
    "/tasks/bulk-assignee",
    { method: "POST", body: JSON.stringify({ assignments }) },
    token
  );
}

export async function bulkAutoBalanceTasks(
  token: string,
  payload: BulkAutoBalanceRequest
): Promise<BulkAutoBalanceResponse> {
  return request(
    "/tasks/bulk-auto-balance",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function bulkCallSplitTasks(
  token: string,
  payload: BulkCallSplitRequest
): Promise<BulkCallSplitResponse> {
  return request(
    "/tasks/bulk-call-split",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function bulkCreateTaskAssignmentCopies(
  token: string,
  assignments: Array<{ task_id: string; version: number; assignee_id: string }>
): Promise<{ created: Array<{ task: TaskDetail }>; errors: Array<{ task_id: string; status_code: number; message: string }> }> {
  return request(
    "/tasks/bulk-assignment-copies",
    { method: "POST", body: JSON.stringify({ assignments }) },
    token
  );
}

export async function bulkUpdateTaskDueDates(
  token: string,
  updates: Array<{ task_id: string; version: number; due_date: string | null }>
): Promise<{ updated: Array<{ task: TaskDetail }>; errors: Array<{ task_id: string; status_code: number; message: string }> }> {
  return request(
    "/tasks/bulk-due-date",
    { method: "POST", body: JSON.stringify({ updates }) },
    token
  );
}

export async function bulkUpdateTaskStatuses(
  token: string,
  payload: {
    status: TaskStatus;
    updates: Array<{ task_id: string; version: number }>;
    comment?: string | null;
  }
): Promise<{ updated: Array<{ task: TaskDetail }>; errors: Array<{ task_id: string; status_code: number; message: string }> }> {
  return request(
    "/tasks/bulk-status",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function downloadTaskExport(
  token: string,
  params: { format: "csv" | "xlsx"; taskIds?: string[] }
): Promise<{ blob: Blob; filename: string }> {
  const query = new URLSearchParams();
  query.set("format", params.format);
  params.taskIds?.forEach((taskId) => query.append("task_ids", taskId));
  const response = await requestBlob(`/exports/tasks?${query.toString()}`, token);
  return {
    blob: response.blob,
    filename: response.filename ?? `outcomes_ai_annotations_export.${params.format}`,
  };
}

export async function fetchUsers(
  token: string,
  params: {
    search?: string | null;
    role?: Role | "all" | null;
    status?: UserStatusFilter | null;
    scope?: "organization" | "all";
  } = {}
): Promise<{ items: AdminUser[] }> {
  const query = new URLSearchParams();
  if (params.search) query.set("search", params.search);
  if (params.role && params.role !== "all") query.set("role", params.role);
  if (params.status && params.status !== "all") query.set("status", params.status);
  if (params.scope) query.set("scope", params.scope);
  const suffix = query.toString();
  return request<{ items: AdminUser[] }>(`/users${suffix ? `?${suffix}` : ""}`, { method: "GET" }, token);
}

export async function fetchOrganizations(token: string): Promise<OrganizationListResponse> {
  return request<OrganizationListResponse>("/organizations", { method: "GET" }, token);
}

export async function createOrganization(
  token: string,
  payload: Partial<OrganizationSettings> & { name: string; slug?: string | null; is_active?: boolean }
): Promise<Organization> {
  return request<Organization>("/organizations", { method: "POST", body: JSON.stringify(payload) }, token);
}

export async function updateOrganization(
  token: string,
  organizationId: string,
  payload: Partial<OrganizationSettings> & { name?: string; slug?: string | null; is_active?: boolean }
): Promise<Organization> {
  return request<Organization>(
    `/organizations/${organizationId}`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function deleteOrganization(
  token: string,
  organizationId: string,
  confirmSlug: string
): Promise<OrganizationDeleteResponse> {
  const query = new URLSearchParams({ confirm_slug: confirmSlug });
  return request<OrganizationDeleteResponse>(
    `/organizations/${organizationId}?${query.toString()}`,
    { method: "DELETE" },
    token
  );
}

export async function fetchOrganizationMembers(
  token: string,
  organizationId: string
): Promise<OrganizationMemberListResponse> {
  return request<OrganizationMemberListResponse>(`/organizations/${organizationId}/members`, { method: "GET" }, token);
}

export async function addOrganizationMember(
  token: string,
  organizationId: string,
  userId: string
): Promise<OrganizationMemberListResponse> {
  return request<OrganizationMemberListResponse>(
    `/organizations/${organizationId}/members`,
    { method: "POST", body: JSON.stringify({ user_id: userId }) },
    token
  );
}

export async function removeOrganizationMember(
  token: string,
  organizationId: string,
  userId: string
): Promise<OrganizationMemberListResponse> {
  return request<OrganizationMemberListResponse>(
    `/organizations/${organizationId}/members/${userId}`,
    { method: "DELETE" },
    token
  );
}

export async function fetchOrganizationQuestionnaire(
  token: string,
  organizationId: string
): Promise<OrganizationQuestionnaire> {
  return request<OrganizationQuestionnaire>(
    `/organizations/${organizationId}/questionnaire`,
    { method: "GET" },
    token
  );
}

export async function saveOrganizationQuestionnaire(
  token: string,
  organizationId: string,
  payload: OrganizationQuestionnaireUpsertRequest
): Promise<OrganizationQuestionnaire> {
  return request<OrganizationQuestionnaire>(
    `/organizations/${organizationId}/questionnaire`,
    { method: "PUT", body: JSON.stringify(payload) },
    token
  );
}

export async function fetchPIILabels(token: string, signal?: AbortSignal): Promise<{ items: PIILabel[] }> {
  return request<{ items: PIILabel[] }>("/pii-labels", { method: "GET", signal }, token);
}

export async function fetchAdminPIILabels(token: string): Promise<{ items: PIILabel[] }> {
  return request<{ items: PIILabel[] }>("/pii-labels/admin", { method: "GET" }, token);
}

export async function createPIILabel(token: string, payload: PIILabelCreateRequest): Promise<PIILabel> {
  return request<PIILabel>("/pii-labels", { method: "POST", body: JSON.stringify(payload) }, token);
}

export async function updatePIILabel(
  token: string,
  labelId: string,
  payload: PIILabelUpdateRequest
): Promise<PIILabel> {
  return request<PIILabel>(`/pii-labels/${labelId}`, { method: "PATCH", body: JSON.stringify(payload) }, token);
}

export async function fetchAdminMetrics(
  token: string,
  params: {
    status?: TaskStatus | "All" | null;
    assigneeId?: string | null;
    jobId?: string | null;
    language?: string | null;
    dateFrom?: string | null;
    dateTo?: string | null;
    organizationId?: string | null;
    signal?: AbortSignal;
  } = {}
): Promise<AdminMetricsResponse> {
  const query = new URLSearchParams();
  if (params.status && params.status !== "All") query.set("status", params.status);
  if (params.assigneeId) query.set("assignee_id", params.assigneeId);
  if (params.jobId) query.set("job_id", params.jobId);
  if (params.language) query.set("language", params.language);
  if (params.dateFrom) query.set("date_from", params.dateFrom);
  if (params.dateTo) query.set("date_to", params.dateTo);
  const suffix = query.toString();
  const headers = params.organizationId ? { "X-Organization-ID": params.organizationId } : undefined;
  const controller = new AbortController();
  const cancel = () => controller.abort(params.signal?.reason);
  if (params.signal?.aborted) cancel();
  else params.signal?.addEventListener("abort", cancel, { once: true });
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, 30_000);
  let onAbort: () => void = () => {};
  const aborted = new Promise<never>((_resolve, reject) => {
    onAbort = () => reject(controller.signal.reason);
    controller.signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    if (controller.signal.aborted) throw controller.signal.reason;
    return await Promise.race([
      request<AdminMetricsResponse>(
        `/metrics/admin${suffix ? `?${suffix}` : ""}`,
        { method: "GET", headers, signal: controller.signal },
        token
      ),
      aborted,
    ]);
  } catch (error) {
    if (timedOut) throw new APIError("Loading metrics timed out. Please retry or narrow your filters.", 504, null);
    throw error;
  } finally {
    clearTimeout(timer);
    controller.signal.removeEventListener("abort", onAbort);
    params.signal?.removeEventListener("abort", cancel);
  }
}

export function fetchDeliveryMetrics(
  token: string,
  organizationId: string | null | undefined,
  dateFrom: string,
  dateTo: string,
  signal: AbortSignal
): Promise<DeliveryMetricsResponse> {
  const query = new URLSearchParams();
  if (dateFrom) query.set("date_from", dateFrom);
  if (dateTo) query.set("date_to", dateTo);
  return request<DeliveryMetricsResponse>(
    `/metrics/admin/delivery?${query}`,
    { method: "GET", headers: organizationId ? { "X-Organization-ID": organizationId } : undefined, signal },
    token
  );
}

export function fetchTaskProgress(
  token: string, organizationId: string | null | undefined, signal: AbortSignal, batchId?: string,
) {
  const query = batchId ? `?${new URLSearchParams({ batch_id: batchId })}` : "";
  return request<TaskProgressResponse>(`/metrics/task-progress${query}`, {
    method: "GET",
    headers: organizationId ? { "X-Organization-ID": organizationId } : undefined,
    signal,
  }, token);
}

export async function fetchPeopleActivity(
  token: string,
  params: { userIds?: string[] | null; dateFrom?: string | null; dateTo?: string | null } = {}
): Promise<PeopleActivityResponse> {
  const query = peopleActivityQuery(params);
  const suffix = query.toString();
  return request<PeopleActivityResponse>(
    `/metrics/people-activity${suffix ? `?${suffix}` : ""}`,
    { method: "GET" },
    token,
    true,
    false
  );
}

export function fetchPeopleActivityHourly(
  token: string,
  reportDate: string,
  userIds: string[],
  signal: AbortSignal
): Promise<PeopleActivityHourlyResponse> {
  const query = peopleActivityQuery({ userIds });
  query.set("report_date", reportDate);
  return request<PeopleActivityHourlyResponse>(
    `/metrics/people-activity/hourly?${query}`,
    { method: "GET", signal },
    token,
    true,
    false
  );
}

export async function exportPeopleActivity(
  token: string,
  params: { userIds?: string[] | null; dateFrom?: string | null; dateTo?: string | null } = {}
): Promise<{ blob: Blob; filename: string }> {
  const query = peopleActivityQuery(params);
  const suffix = query.toString();
  const response = await requestBlob(
    `/metrics/people-activity/export${suffix ? `?${suffix}` : ""}`,
    token,
    true,
    false
  );
  return {
    blob: response.blob,
    filename: response.filename ?? "people_activity.csv",
  };
}

function peopleActivityQuery(params: {
  userIds?: string[] | null;
  dateFrom?: string | null;
  dateTo?: string | null;
}): URLSearchParams {
  const query = new URLSearchParams();
  for (const userId of params.userIds ?? []) {
    query.append("user_id", userId);
  }
  if (params.dateFrom) query.set("date_from", params.dateFrom);
  if (params.dateTo) query.set("date_to", params.dateTo);
  return query;
}

export async function recordActivityHeartbeat(
  token: string,
  payload: ActivityHeartbeatRequest,
  organizationId: string
): Promise<ActivityHeartbeatResponse> {
  const send = async () => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 10_000);
    try {
      return await request<ActivityHeartbeatResponse>(
        "/metrics/activity",
        {
          method: "POST",
          headers: { "X-Organization-ID": organizationId },
          body: JSON.stringify(payload),
          keepalive: true,
          signal: controller.signal,
        },
        token
      );
    } finally {
      window.clearTimeout(timeout);
    }
  };
  try {
    return await send();
  } catch (error) {
    if (error instanceof APIError && error.status < 500) throw error;
    await new Promise((resolve) => window.setTimeout(resolve, 1000));
    return send();
  }
}

export async function fetchSecurityAuditEvents(
  token: string,
  params: {
    action?: string | null;
    riskLevel?: string | null;
    actorUserId?: string | null;
    taskId?: string | null;
    page?: number;
    pageSize?: number;
  } = {}
): Promise<SecurityAuditEventListResponse> {
  const query = new URLSearchParams();
  if (params.action) query.set("action", params.action);
  if (params.riskLevel) query.set("risk_level", params.riskLevel);
  if (params.actorUserId) query.set("actor_user_id", params.actorUserId);
  if (params.taskId) query.set("task_id", params.taskId);
  if (params.page) query.set("page", String(params.page));
  if (params.pageSize) query.set("page_size", String(params.pageSize));
  const suffix = query.toString();
  return request<SecurityAuditEventListResponse>(
    `/security/audit-events${suffix ? `?${suffix}` : ""}`,
    { method: "GET" },
    token
  );
}

export async function logClientSecurityEvent(
  token: string,
  payload: { action: ClientSecurityAction; metadata?: Record<string, unknown> }
): Promise<SecurityAuditEvent> {
  return request<SecurityAuditEvent>(
    "/security/client-events",
    { method: "POST", body: JSON.stringify({ action: payload.action, metadata: payload.metadata ?? {} }) },
    token,
    false
  );
}

export async function fetchHiringAssessments(token: string): Promise<HiringAssessmentListResponse> {
  return request<HiringAssessmentListResponse>("/hiring/assessments", { method: "GET" }, token);
}

export async function createHiringAssessment(
  token: string,
  payload: {
    title: string;
    instructions?: string;
    due_date?: string | null;
    due_at?: string | null;
    time_limit_minutes?: number | null;
    blind_review_enabled?: boolean;
    metadata_schema?: HiringMetadataField[];
    pii_label_keys?: string[];
    rubric_schema?: HiringRubricField[];
  }
): Promise<HiringAssessmentDetail> {
  return request<HiringAssessmentDetail>(
    "/hiring/assessments",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function updateHiringAssessment(
  token: string,
  assessmentId: string,
  payload: {
    title?: string;
    instructions?: string;
    status?: "DRAFT" | "ACTIVE" | "CLOSED";
    due_date?: string | null;
    due_at?: string | null;
    time_limit_minutes?: number | null;
    blind_review_enabled?: boolean;
    metadata_schema?: HiringMetadataField[];
    pii_label_keys?: string[];
    rubric_schema?: HiringRubricField[];
  }
): Promise<HiringAssessmentDetail> {
  return request<HiringAssessmentDetail>(
    `/hiring/assessments/${assessmentId}`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function fetchHiringAssessment(token: string, assessmentId: string): Promise<HiringAssessmentDetail> {
  return request<HiringAssessmentDetail>(`/hiring/assessments/${assessmentId}`, { method: "GET" }, token);
}

export async function deleteHiringAssessment(
  token: string,
  assessmentId: string
): Promise<HiringAssessmentDeleteResponse> {
  return request<HiringAssessmentDeleteResponse>(
    `/hiring/assessments/${assessmentId}`,
    { method: "DELETE" },
    token
  );
}

export async function updateHiringItemReference(
  token: string,
  assessmentId: string,
  itemId: string,
  payload: {
    reference_transcript?: string | null;
    reference_pii_entries?: HiringPIIEntry[];
    reference_metadata?: Record<string, unknown> | null;
  }
): Promise<HiringAssessmentDetail> {
  return request<HiringAssessmentDetail>(
    `/hiring/assessments/${assessmentId}/items/${itemId}/reference`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function uploadHiringAudio(
  token: string,
  assessmentId: string,
  files: File[]
): Promise<HiringImportResponse> {
  const formData = new FormData();
  files.forEach((file) => formData.append("files", file));
  return request<HiringImportResponse>(
    `/hiring/assessments/${assessmentId}/items/upload`,
    { method: "POST", body: formData },
    token
  );
}

export async function importHiringFolder(
  token: string,
  assessmentId: string,
  payload: { folder_path: string; recursive: boolean }
): Promise<HiringImportResponse> {
  return request<HiringImportResponse>(
    `/hiring/assessments/${assessmentId}/items/folder`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function fetchHiringAudioBuckets(
  token: string,
  payload: { root_path: string; recursive: boolean }
): Promise<HiringAudioBucketListResponse> {
  return request<HiringAudioBucketListResponse>(
    "/hiring/audio-buckets",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function importHiringAssignmentFolder(
  token: string,
  assignmentId: string,
  payload: { folder_path: string; recursive: boolean }
): Promise<HiringImportResponse> {
  return request<HiringImportResponse>(
    `/hiring/assignments/${assignmentId}/items/folder`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function importHiringManifest(
  token: string,
  assessmentId: string,
  file: File
): Promise<HiringImportResponse> {
  const formData = new FormData();
  formData.append("file", file);
  return request<HiringImportResponse>(
    `/hiring/assessments/${assessmentId}/items/manifest`,
    { method: "POST", body: formData },
    token
  );
}

export async function enqueueHiringDeepgramReferences(
  token: string,
  assessmentId: string,
  payload: { overwrite_existing: boolean }
): Promise<{ job_id: string; status: string }> {
  return request(
    `/hiring/assessments/${assessmentId}/reference-transcripts/deepgram/jobs`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export function parseHiringDeepgramReferenceResult(result: unknown): HiringDeepgramReferenceResult | null {
  if (!result || typeof result !== "object") return null;
  const candidate = result as Partial<HiringDeepgramReferenceResult>;
  if (typeof candidate.assessment_id !== "string") return null;
  return {
    assessment_id: candidate.assessment_id,
    processed_items: Number(candidate.processed_items ?? 0),
    transcribed_items: Number(candidate.transcribed_items ?? 0),
    skipped_items: Number(candidate.skipped_items ?? 0),
    errors: Array.isArray(candidate.errors) ? candidate.errors.map(String) : [],
  };
}

export async function assignHiringCandidates(
  token: string,
  assessmentId: string,
  candidateIds: string[]
): Promise<HiringAssignmentListResponse> {
  return request<HiringAssignmentListResponse>(
    `/hiring/assessments/${assessmentId}/assignments`,
    { method: "POST", body: JSON.stringify({ candidate_ids: candidateIds }) },
    token
  );
}

export async function fetchHiringAssessmentAssignments(
  token: string,
  assessmentId: string
): Promise<HiringAssignmentListResponse> {
  return request<HiringAssignmentListResponse>(
    `/hiring/assessments/${assessmentId}/assignments`,
    { method: "GET" },
    token
  );
}

export async function fetchHiringAssessmentRanking(
  token: string,
  assessmentId: string
): Promise<HiringRankingResponse> {
  return request<HiringRankingResponse>(
    `/hiring/assessments/${assessmentId}/ranking`,
    { method: "GET" },
    token
  );
}

export async function createHiringAssignmentInvite(
  token: string,
  assignmentId: string
): Promise<HiringAssignmentInviteResponse> {
  return request<HiringAssignmentInviteResponse>(
    `/hiring/assignments/${assignmentId}/invite`,
    { method: "POST" },
    token
  );
}

export async function fetchHiringAssignmentReview(
  token: string,
  assignmentId: string
): Promise<HiringAdminAssignmentReview> {
  return request<HiringAdminAssignmentReview>(
    `/hiring/assignments/${assignmentId}/review`,
    { method: "GET" },
    token
  );
}

export async function streamAdminHiringAudio(
  token: string,
  assignmentId: string,
  itemId: string
): Promise<{ blob: Blob; filename: string }> {
  const response = await requestBlob(
    `/hiring/assignments/${assignmentId}/items/${itemId}/stream`,
    token
  );
  return { blob: response.blob, filename: response.filename ?? "hiring-audio.wav" };
}

export async function updateHiringAssignmentAccess(
  token: string,
  assignmentId: string,
  payload: { access_revoked: boolean }
): Promise<HiringAssignmentSummary> {
  return request<HiringAssignmentSummary>(
    `/hiring/assignments/${assignmentId}/access`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function clearHiringAssignmentAudio(
  token: string,
  assignmentId: string
): Promise<HiringAssignmentSummary> {
  return request<HiringAssignmentSummary>(
    `/hiring/assignments/${assignmentId}/items`,
    { method: "DELETE" },
    token
  );
}

export async function deleteHiringAssignment(
  token: string,
  assignmentId: string
): Promise<{ deleted_assignment_id: string }> {
  return request<{ deleted_assignment_id: string }>(
    `/hiring/assignments/${assignmentId}`,
    { method: "DELETE" },
    token
  );
}

export async function fetchHiringAssignmentAuditEvents(
  token: string,
  assignmentId: string
): Promise<HiringAuditEventListResponse> {
  return request<HiringAuditEventListResponse>(
    `/hiring/assignments/${assignmentId}/audit-events`,
    { method: "GET" },
    token
  );
}

export async function updateHiringSubmissionValidation(
  token: string,
  submissionId: string,
  payload: { validation_status: HiringSubmissionValidationStatus; validation_feedback?: string | null }
): Promise<unknown> {
  return request(
    `/hiring/submissions/${submissionId}/validation`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function updateHiringScorecard(
  token: string,
  assignmentId: string,
  payload: {
    transcript_score?: number | null;
    pii_score?: number | null;
    metadata_score?: number | null;
    total_score?: number | null;
    rubric_scores?: Record<string, number | null>;
    decision: HiringDecision;
    evaluator_notes?: string | null;
  }
): Promise<HiringAdminAssignmentReview> {
  return request<HiringAdminAssignmentReview>(
    `/hiring/assignments/${assignmentId}/scorecard`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function fetchCandidateHiringAssignments(token: string): Promise<HiringAssignmentListResponse> {
  return request<HiringAssignmentListResponse>("/hiring/candidate/assignments", { method: "GET" }, token);
}

export async function fetchCandidateHiringAssignment(
  token: string,
  assignmentId: string
): Promise<HiringCandidateAssignmentDetail> {
  return request<HiringCandidateAssignmentDetail>(
    `/hiring/candidate/assignments/${assignmentId}`,
    { method: "GET" },
    token
  );
}

export async function patchCandidateHiringSubmission(
  token: string,
  submissionId: string,
  payload: {
    version: number;
    final_transcript?: string;
    pii_annotations?: PIIAnnotation[];
    pii_text?: string;
    pii_entries?: HiringPIIEntry[];
    metadata_values?: Record<string, unknown>;
    notes?: string;
    pii_reviewed?: boolean;
  }
): Promise<HiringCandidateAssignmentDetail> {
  return request<HiringCandidateAssignmentDetail>(
    `/hiring/candidate/submissions/${submissionId}`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function submitCandidateHiringAssignment(
  token: string,
  assignmentId: string
): Promise<HiringCandidateAssignmentDetail> {
  return request<HiringCandidateAssignmentDetail>(
    `/hiring/candidate/assignments/${assignmentId}/submit`,
    { method: "POST" },
    token
  );
}

export async function detectCandidatePII(
  token: string,
  transcript: string,
  includeMl = false
): Promise<DetectPIIResponse> {
  return request<DetectPIIResponse>(
    "/hiring/candidate/detect-pii",
    { method: "POST", body: JSON.stringify({ transcript, include_ml: includeMl }) },
    token
  );
}

export async function streamCandidateHiringAudio(
  token: string,
  assignmentId: string,
  itemId: string
): Promise<{ blob: Blob; filename: string }> {
  const response = await requestBlob(
    `/hiring/candidate/assignments/${assignmentId}/items/${itemId}/stream`,
    token
  );
  return { blob: response.blob, filename: response.filename ?? "hiring-audio.wav" };
}

export async function createUser(
  token: string,
  payload: {
    email: string;
    full_name: string;
    role: Role;
    password: string;
    is_active?: boolean;
    organization_ids?: string[];
  }
): Promise<AdminUser> {
  return request<AdminUser>("/users", { method: "POST", body: JSON.stringify(payload) }, token);
}

export async function updateUser(
  token: string,
  userId: string,
  payload: {
    full_name?: string;
    role?: Role;
    password?: string;
    is_active?: boolean;
    organization_ids?: string[];
  }
): Promise<AdminUser> {
  return request<AdminUser>(`/users/${userId}`, { method: "PATCH", body: JSON.stringify(payload) }, token);
}

export async function deleteUser(token: string, userId: string): Promise<AdminUser> {
  return request<AdminUser>(`/users/${userId}`, { method: "DELETE" }, token);
}

export async function resetUserPassword(token: string, userId: string, password: string): Promise<AdminUser> {
  return request<AdminUser>(
    `/users/${userId}/reset-password`,
    { method: "POST", body: JSON.stringify({ password }) },
    token
  );
}

export async function uploadExcel(
  token: string,
  file: File
): Promise<{ id: string; upload_job_id: string; filename: string; status: string }> {
  const formData = new FormData();
  formData.append("file", file);
  return request<{ id: string; upload_job_id: string; filename: string; status: string }>(
    "/uploads",
    { method: "POST", body: formData },
    token
  );
}

export async function uploadSourceFromPath(
  token: string,
  path: string,
  options?: {
    call_id_limit?: number | null;
    call_id_offset?: number | null;
    call_id_column?: string | null;
    start_after_call_id?: string | null;
    skip_existing_call_ids?: boolean | null;
    row_limit?: number | null;
    row_offset?: number | null;
  }
): Promise<{ id: string; upload_job_id: string; filename: string; status: string }> {
  const payload: {
    path: string;
    call_id_limit?: number;
    call_id_offset?: number;
    call_id_column?: string;
    start_after_call_id?: string;
    skip_existing_call_ids?: boolean;
    row_limit?: number;
    row_offset?: number;
  } = { path };
  if (options?.call_id_limit) {
    payload.call_id_limit = options.call_id_limit;
    payload.call_id_column = options.call_id_column?.trim() || "call_id";
    if (options.call_id_offset && options.call_id_offset > 0) {
      payload.call_id_offset = options.call_id_offset;
    }
    if (options.start_after_call_id?.trim()) {
      payload.start_after_call_id = options.start_after_call_id.trim();
    }
    if (options.skip_existing_call_ids) {
      payload.skip_existing_call_ids = true;
    }
  }
  if (options?.row_limit) {
    payload.row_limit = options.row_limit;
    if (options.row_offset && options.row_offset > 0) {
      payload.row_offset = options.row_offset;
    }
  }
  return request<{ id: string; upload_job_id: string; filename: string; status: string }>(
    "/uploads/from-path",
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function previewUpload(
  token: string,
  uploadJobId: string
): Promise<{ upload_job_id: string; columns: string[]; sample_rows: Record<string, unknown>[]; row_count: number }> {
  return request(`/uploads/${uploadJobId}/preview`, { method: "GET" }, token);
}

export async function validateUpload(
  token: string,
  uploadJobId: string,
  mapping: ColumnMappingRequest
): Promise<UploadValidationResult> {
  return request<UploadValidationResult>(
    `/uploads/${uploadJobId}/validate`,
    { method: "POST", body: JSON.stringify(mapping) },
    token
  );
}

export async function importUpload(
  token: string,
  uploadJobId: string,
  mapping: ColumnMappingRequest
): Promise<{ upload_job_id: string; imported_tasks: number; skipped_rows: number; status: string }> {
  return request(`/uploads/${uploadJobId}/import`, { method: "POST", body: JSON.stringify(mapping) }, token);
}

export async function enqueueImportJob(
  token: string,
  uploadJobId: string,
  mapping: ColumnMappingRequest
): Promise<{ job_id: string; status: string }> {
  return request(`/uploads/${uploadJobId}/import/jobs`, { method: "POST", body: JSON.stringify(mapping) }, token);
}

export async function enqueueExportJob(
  token: string,
  payload: {
    format: "csv" | "xlsx";
    status?: TaskStatus | null;
    assignee_id?: string | null;
    job_id?: string | null;
    language?: string | null;
    date_from?: string | null;
    date_to?: string | null;
  }
): Promise<{ job_id: string; status: string }> {
  return request("/exports/tasks/jobs", { method: "POST", body: JSON.stringify(payload) }, token);
}

export async function fetchJob(token: string, jobId: string): Promise<JobStatus> {
  return request<JobStatus>(`/jobs/${jobId}`, { method: "GET" }, token);
}

export function jobDownloadUrl(jobId: string): string {
  return apiUrl(`/jobs/${jobId}/download`);
}

export async function downloadJobOutput(token: string, jobId: string): Promise<Blob> {
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  const organizationId = activeOrganizationHeaderValue();
  if (organizationId) {
    headers["X-Organization-ID"] = organizationId;
  }
  const response = await fetch(jobDownloadUrl(jobId), {
    headers,
  });
  if (!response.ok) {
    const text = await response.text();
    throw new APIError(response.statusText || "Download failed", response.status, text);
  }
  return response.blob();
}

export interface TaskActivityItem {
  id: string;
  type: "audit" | "status" | string;
  action: string;
  actor_user_id: string | null;
  actor_email: string | null;
  actor_name: string | null;
  changed_at: string;
  changed_fields: Record<string, unknown>;
  previous_values: Record<string, unknown>;
  new_values: Record<string, unknown>;
  old_status: TaskStatus | null;
  new_status: TaskStatus | null;
  comment: string | null;
}
