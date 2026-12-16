import React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CandidateHiringAssignmentPage from "@/app/(dashboard)/hiring/[assignmentId]/page";
import { defaultHiringInstructions } from "@/lib/hiring-instructions";

const {
  fetchCandidateHiringAssignment,
  patchCandidateHiringSubmission,
  streamCandidateHiringAudio,
  submitCandidateHiringAssignment,
} = vi.hoisted(() => ({
  fetchCandidateHiringAssignment: vi.fn(),
  patchCandidateHiringSubmission: vi.fn(),
  streamCandidateHiringAudio: vi.fn(),
  submitCandidateHiringAssignment: vi.fn(),
}));

const now = "2026-06-22T12:00:00.000Z";

type CandidateAssignmentFixture = ReturnType<typeof buildAssignment>;
let assignmentFixture: CandidateAssignmentFixture;

function buildAssignment(overrides: Record<string, unknown> = {}) {
  const submission = {
    id: "submission-1",
    item_id: "item-1",
    version: 1,
    final_transcript: "",
    pii_annotations: [],
    pii_text: "",
    pii_entries: [],
    metadata_values: {},
    notes: "",
    pii_reviewed: false,
    validation_status: "PENDING",
    validation_feedback: null,
    last_saved_at: null,
    submitted_at: null,
    reference_metrics: null,
  };

  return {
    id: "assignment-1",
    assessment: {
      id: "assessment-1",
      title: "Hiring QA",
      instructions: "",
      status: "ACTIVE",
      due_date: null,
      due_at: null,
      time_limit_minutes: null,
      blind_review_enabled: true,
      metadata_schema: [],
      pii_label_keys: [],
      rubric_schema: [],
      item_count: 1,
      assignment_count: 1,
      created_at: now,
      updated_at: now,
    },
    status: "IN_PROGRESS",
    decision: "PENDING",
    access_revoked: false,
    started_at: now,
    submitted_at: null,
    time_limit_expires_at: null,
    submission_deadline_at: null,
    seconds_remaining: null,
    items: [
      {
        id: "item-1",
        external_id: "audio-1",
        assignment_id: "assignment-1",
        original_filename: "sample.wav",
        original_source: "/audio/sample.wav",
        sort_order: 0,
        created_at: now,
        reference_transcript: null,
        reference_pii_annotations: [],
        reference_pii_entries: [],
        reference_metadata: {},
      },
    ],
    submissions: [submission],
    ...overrides,
  };
}

function buildTwoItemAssignment() {
  const assignment = buildAssignment();
  assignment.assessment.item_count = 2;
  assignment.items = [
    assignment.items[0],
    {
      ...assignment.items[0],
      id: "item-2",
      external_id: "audio-2",
      original_filename: "next-sample.wav",
      sort_order: 1,
    },
  ];
  assignment.submissions = [
    assignment.submissions[0],
    {
      ...assignment.submissions[0],
      id: "submission-2",
      item_id: "item-2",
    },
  ];
  return assignment;
}

function buildAssignmentWithInstructions() {
  const assignment = buildAssignment();
  assignment.assessment.instructions = "Follow these instructions\nUse Save & Next when each answer is ready.";
  return assignment;
}

function buildTextMetadataAssignment() {
  const assignment = buildAssignment();
  assignment.assessment.metadata_schema = [
    {
      key: "speaker_note",
      label: "Speaker note",
      type: "text",
      required: true,
      options: [],
      sort_order: 0,
    },
  ];
  return assignment;
}

vi.mock("next/navigation", () => ({
  useParams: () => ({ assignmentId: "assignment-1" }),
}));

vi.mock("@/components/auth-provider", () => ({
  useAuth: () => ({
    accessToken: "test-token",
    user: {
      id: "candidate-1",
      email: "candidate@example.com",
      full_name: "Candidate",
      role: "CANDIDATE",
    },
  }),
}));

vi.mock("@/components/audio-waveform-player", () => ({
  AudioWaveformPlayer: ({ audioUrl, allowDownloadControls }: { audioUrl: string | null; allowDownloadControls?: boolean }) => (
    <div data-testid="audio-player" data-download-controls={allowDownloadControls ? "enabled" : "disabled"}>
      {audioUrl ? "Audio ready" : "Audio not available"}
    </div>
  ),
}));

vi.mock("@/lib/api", () => ({
  APIError: class APIError extends Error {
    status: number;
    payload: unknown;
    constructor(message: string, status: number, payload: unknown) {
      super(message);
      this.status = status;
      this.payload = payload;
    }
  },
  fetchCandidateHiringAssignment: (...args: unknown[]) => fetchCandidateHiringAssignment(...args),
  patchCandidateHiringSubmission: (...args: unknown[]) => patchCandidateHiringSubmission(...args),
  streamCandidateHiringAudio: (...args: unknown[]) => streamCandidateHiringAudio(...args),
  submitCandidateHiringAssignment: (...args: unknown[]) => submitCandidateHiringAssignment(...args),
}));

describe("CandidateHiringAssignmentPage", () => {
  beforeEach(() => {
    vi.useRealTimers();
    assignmentFixture = buildAssignment();
    fetchCandidateHiringAssignment.mockImplementation(() => Promise.resolve(assignmentFixture));
    streamCandidateHiringAudio.mockResolvedValue({
      blob: new Blob(["audio"], { type: "audio/wav" }),
      filename: "sample.wav",
    });
    submitCandidateHiringAssignment.mockResolvedValue(buildAssignment({ status: "SUBMITTED" }));
    patchCandidateHiringSubmission.mockImplementation((_token, _submissionId, payload) => {
      assignmentFixture = {
        ...assignmentFixture,
        submissions: assignmentFixture.submissions.map((submission) =>
          submission.id === _submissionId
            ? {
                ...submission,
                ...payload,
                version: submission.version + 1,
                last_saved_at: now,
              }
            : submission
        ),
      };
      return Promise.resolve(assignmentFixture);
    });
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      value: vi.fn(() => "blob:audio"),
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      value: vi.fn(),
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it("shows candidate instructions on load and lets the candidate reopen them", async () => {
    assignmentFixture = buildAssignmentWithInstructions();

    render(<CandidateHiringAssignmentPage />);

    const dialog = await screen.findByRole("dialog", { name: "Instructions" });
    expect(within(dialog).getByText(/Follow these instructions/)).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog", { name: "Instructions" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Instructions" }));
    expect(await screen.findByRole("dialog", { name: "Instructions" })).toBeInTheDocument();
  });

  it("shows default instructions when an older assessment has none saved", async () => {
    render(<CandidateHiringAssignmentPage />);

    const dialog = await screen.findByRole("dialog", { name: "Instructions" });
    expect(within(dialog).getByText(/Please complete this transcription assessment carefully/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Instructions" })).toBeInTheDocument();
  });

  it("streams audio in-app without candidate download controls", async () => {
    render(<CandidateHiringAssignmentPage />);

    await screen.findByText("Audio ready");
    const player = screen.getByTestId("audio-player");
    expect(player).toHaveTextContent("Audio ready");
    expect(player).toHaveAttribute("data-download-controls", "disabled");
    expect(streamCandidateHiringAudio).toHaveBeenCalledWith("test-token", "assignment-1", "item-1");
    expect(screen.queryByRole("button", { name: "Download All" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Download" })).not.toBeInTheDocument();
  });

  it("makes PII review obvious and auto-saves the reviewed flag", async () => {
    render(<CandidateHiringAssignmentPage />);

    expect(await screen.findByText("PII review required")).toBeInTheDocument();
    const reviewButton = screen.getByRole("button", { name: "Mark PII reviewed" });

    vi.useFakeTimers();
    fireEvent.click(reviewButton);

    expect(screen.getByText("PII review complete")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reviewed" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Changes will auto-save shortly")).toBeInTheDocument();

    await act(async () => {
      vi.advanceTimersByTime(1900);
      await Promise.resolve();
    });

    expect(patchCandidateHiringSubmission).toHaveBeenCalledWith(
      "test-token",
      "submission-1",
      expect.objectContaining({
        version: 1,
        pii_reviewed: true,
      })
    );
  });

  it("returns PII review to required when the candidate edits PII details", async () => {
    render(<CandidateHiringAssignmentPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Mark PII reviewed" }));
    expect(screen.getByText("PII review complete")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Additional PII notes"), {
      target: { value: "Phone number mentioned near the end" },
    });

    expect(screen.getByText("PII review required")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Mark PII reviewed" })).toHaveAttribute("aria-pressed", "false");
  });

  it("saves candidate transcript and metadata with commas and special characters", async () => {
    assignmentFixture = buildTextMetadataAssignment();
    const transcript = 'Hello, "John"! Account #42 costs $5.00 (USD) / today; okay?';
    const metadata = "Male, senior speaker / noisy (line #2)";

    render(<CandidateHiringAssignmentPage />);

    const dialog = await screen.findByRole("dialog", { name: "Instructions" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Start test" }));
    fireEvent.change(screen.getByLabelText("Final Transcript"), {
      target: { value: transcript },
    });
    fireEvent.change(screen.getByLabelText(/Speaker note/), {
      target: { value: metadata },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save now" }));
      await Promise.resolve();
    });

    expect(patchCandidateHiringSubmission).toHaveBeenCalledWith(
      "test-token",
      "submission-1",
      expect.objectContaining({
        final_transcript: transcript,
        metadata_values: { speaker_note: metadata },
      })
    );
  });

  it("moves to the next audio file after a manual save", async () => {
    assignmentFixture = buildTwoItemAssignment();

    render(<CandidateHiringAssignmentPage />);

    const dialog = await screen.findByRole("dialog", { name: "Instructions" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Start test" }));
    expect((await screen.findAllByText("sample.wav")).length).toBeGreaterThan(0);
    fireEvent.change(screen.getByLabelText("Final Transcript"), {
      target: { value: "first file transcript" },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save & Next" }));
      await Promise.resolve();
    });

    expect(patchCandidateHiringSubmission).toHaveBeenCalledWith(
      "test-token",
      "submission-1",
      expect.objectContaining({
        final_transcript: "first file transcript",
      })
    );
    expect((await screen.findAllByText("next-sample.wav")).length).toBeGreaterThan(0);
  });
});
