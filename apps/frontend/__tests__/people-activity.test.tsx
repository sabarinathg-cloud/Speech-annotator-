import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PeopleActivityPage from "@/app/(dashboard)/admin/people-activity/page";

const { exportPeopleActivity, fetchPeopleActivity, fetchPeopleActivityHourly, fetchUsers } = vi.hoisted(() => ({
  exportPeopleActivity: vi.fn(),
  fetchPeopleActivity: vi.fn(),
  fetchPeopleActivityHourly: vi.fn(),
  fetchUsers: vi.fn(),
}));

vi.mock("@/components/auth-provider", () => ({
  useAuth: () => ({
    accessToken: "admin-token",
    user: {
      id: "admin-1",
      email: "admin@test.com",
      full_name: "Admin",
      role: "ADMIN",
    },
  }),
}));

vi.mock("@/lib/api", () => ({
  exportPeopleActivity: (...args: unknown[]) => exportPeopleActivity(...args),
  fetchPeopleActivity: (...args: unknown[]) => fetchPeopleActivity(...args),
  fetchPeopleActivityHourly: (...args: unknown[]) => fetchPeopleActivityHourly(...args),
  fetchUsers: (...args: unknown[]) => fetchUsers(...args),
}));

describe("PeopleActivityPage", () => {
  const summary = {
    active_seconds: 10800,
    task_active_seconds: 9000,
    idle_seconds: 1800,
    total_tracked_seconds: 12600,
    completed_segments: 50,
    average_active_seconds_per_segment: 180,
    efficiency_segments_per_active_hour: 20,
    focus_rate: 0.8333,
    last_activity_at: "2026-08-11T11:30:00Z",
  };
  const backendOverall = {
    active_seconds: 25200,
    task_active_seconds: 21600,
    idle_seconds: 3600,
    total_tracked_seconds: 28800,
    completed_segments: 75,
    average_active_seconds_per_segment: 288,
    efficiency_segments_per_active_hour: 10.71,
    focus_rate: 0.8571,
    last_activity_at: "2026-08-11T11:45:00Z",
  };
  const emptyDaily = {
    active_seconds: 0,
    task_active_seconds: 0,
    idle_seconds: 0,
    total_tracked_seconds: 0,
    completed_segments: 0,
    average_active_seconds_per_segment: null,
    efficiency_segments_per_active_hour: null,
    focus_rate: null,
    last_activity_at: null,
  };

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-08-11T12:00:00Z"));
    fetchUsers.mockResolvedValue({
      items: [
        {
          id: "user-1",
          email: "annotator@test.com",
          full_name: "Annotator One",
          role: "ANNOTATOR",
          is_active: true,
        },
        {
          id: "user-2",
          email: "reviewer@test.com",
          full_name: "Reviewer Two",
          role: "REVIEWER",
          is_active: true,
        },
      ],
    });
    fetchPeopleActivity.mockResolvedValue({
      generated_at: "2026-08-11T12:00:00Z",
      date_from: "2026-08-05",
      date_to: "2026-08-11",
      overall: backendOverall,
      daily: [
        { date: "2026-08-09", ...emptyDaily },
        {
          date: "2026-08-10",
          active_seconds: 14400,
          task_active_seconds: 12600,
          idle_seconds: 1800,
          total_tracked_seconds: 16200,
          completed_segments: 44,
          average_active_seconds_per_segment: 327.2727,
          efficiency_segments_per_active_hour: 11,
          focus_rate: 0.875,
          last_activity_at: "2026-08-10T16:00:00Z",
        },
        { date: "2026-08-11", ...backendOverall },
      ],
      items: [
        {
          user_id: "user-1",
          user_name: "Annotator One",
          user_email: "annotator@test.com",
          role: "ANNOTATOR",
          is_active: true,
          overall: summary,
          daily: [
            { date: "2026-08-09", ...emptyDaily },
            {
              date: "2026-08-10",
              active_seconds: 7200,
              task_active_seconds: 6000,
              idle_seconds: 1200,
              total_tracked_seconds: 8400,
              completed_segments: 30,
              average_active_seconds_per_segment: 240,
              efficiency_segments_per_active_hour: 15,
              focus_rate: 0.8333,
              last_activity_at: "2026-08-10T14:00:00Z",
            },
            { date: "2026-08-11", ...summary },
          ],
          organizations: [
            {
              organization_id: "org-1",
              organization_name: "Iris",
              organization_slug: "iris",
              active_seconds: 7200,
              task_active_seconds: 6000,
              idle_seconds: 1200,
              total_tracked_seconds: 8400,
              completed_segments: 30,
              average_active_seconds_per_segment: 200,
              efficiency_segments_per_active_hour: 18,
              focus_rate: 0.8333,
              last_activity_at: "2026-08-11T11:30:00Z",
            },
            {
              organization_id: "org-2",
              organization_name: "Flora",
              organization_slug: "flora",
              active_seconds: 3600,
              task_active_seconds: 3000,
              idle_seconds: 600,
              total_tracked_seconds: 4200,
              completed_segments: 20,
              average_active_seconds_per_segment: 150,
              efficiency_segments_per_active_hour: 24,
              focus_rate: 0.8333,
              last_activity_at: "2026-08-10T15:00:00Z",
            },
          ],
        },
        {
          user_id: "user-2",
          user_name: "Reviewer Two",
          user_email: "reviewer@test.com",
          role: "REVIEWER",
          is_active: true,
          overall: {
            ...summary,
            active_seconds: 5400,
            task_active_seconds: 4800,
            idle_seconds: 600,
            total_tracked_seconds: 6000,
            completed_segments: 18,
            average_active_seconds_per_segment: 266.6667,
            efficiency_segments_per_active_hour: 12,
            focus_rate: 0.8889,
            last_activity_at: "2026-08-11T10:15:00Z",
          },
          daily: [
            { date: "2026-08-09", ...emptyDaily },
            {
              date: "2026-08-10",
              active_seconds: 7200,
              task_active_seconds: 6600,
              idle_seconds: 600,
              total_tracked_seconds: 7800,
              completed_segments: 14,
              average_active_seconds_per_segment: 514.2857,
              efficiency_segments_per_active_hour: 7,
              focus_rate: 0.9167,
              last_activity_at: "2026-08-10T16:00:00Z",
            },
            {
              date: "2026-08-11",
              active_seconds: 5400,
              task_active_seconds: 4800,
              idle_seconds: 600,
              total_tracked_seconds: 6000,
              completed_segments: 18,
              average_active_seconds_per_segment: 266.6667,
              efficiency_segments_per_active_hour: 12,
              focus_rate: 0.8889,
              last_activity_at: "2026-08-11T10:15:00Z",
            },
          ],
          organizations: [
            {
              organization_id: "org-2",
              organization_name: "Flora",
              organization_slug: "flora",
              active_seconds: 5400,
              task_active_seconds: 4800,
              idle_seconds: 600,
              total_tracked_seconds: 6000,
              completed_segments: 18,
              average_active_seconds_per_segment: 266.6667,
              efficiency_segments_per_active_hour: 12,
              focus_rate: 0.8889,
              last_activity_at: "2026-08-11T10:15:00Z",
            },
          ],
        },
      ],
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it("shows a seven-day cross-organization report with expandable organization totals", async () => {
    render(<PeopleActivityPage />);

    expect(await screen.findByRole("heading", { name: "People Activity" })).toBeInTheDocument();
    await waitFor(() =>
      expect(fetchPeopleActivity).toHaveBeenCalledWith("admin-token", {
        userIds: [],
        dateFrom: "2026-08-05",
        dateTo: "2026-08-11",
      })
    );
    expect(fetchUsers).toHaveBeenCalledWith("admin-token", { scope: "all" });
    expect(screen.getAllByText("Annotator One").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Reviewer Two").length).toBeGreaterThan(0);
    expect(screen.getByText("Selected range total")).toBeInTheDocument();
    expect(screen.getByText("Daily activity")).toBeInTheDocument();

    const rangeTotals = screen.getByRole("region", { name: "Selected range total" });
    expect(within(rangeTotals).getByText("7h 0m")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("6h 0m")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("1h 0m")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("75")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("4m 48s")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("10.71/hr")).toBeInTheDocument();
    expect(within(rangeTotals).getByText("85.7%")).toBeInTheDocument();

    expect(screen.getByRole("row", { name: /Aug 9, 2026 .*Team total 0s 0s 0s 0/ })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /Aug 10, 2026 Annotator One/ })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /Aug 10, 2026 Reviewer Two/ })).toBeInTheDocument();
    expect(screen.getAllByText("No activity").length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "Show organization breakdown for Annotator One" }));
    expect(screen.getByText("Iris")).toBeInTheDocument();
    expect(screen.getByText("Flora")).toBeInTheDocument();
    expect(screen.getByText("1h 40m task time")).toBeInTheDocument();
  });

  it("loads one day's hourly totals on expansion and switches person without refetching", async () => {
    fetchPeopleActivityHourly.mockResolvedValue({
      date: "2026-08-10",
      timezone: "Asia/Kolkata",
      hourly: [
        { ...emptyDaily, hour: 8 },
        { ...summary, completed_segments: 11, hour: 9 },
      ],
      items: [
        { user_id: "user-1", hourly: [{ ...summary, completed_segments: 7, hour: 9 }] },
        { user_id: "user-2", hourly: [{ ...summary, completed_segments: 4, hour: 9 }] },
      ],
    });

    render(<PeopleActivityPage />);
    const expand = await screen.findByRole("button", { name: "Show hourly trends for Aug 10, 2026" });
    expect(fetchPeopleActivityHourly).not.toHaveBeenCalled();
    fireEvent.click(expand);
    const hourly = await screen.findByRole("table", { name: "Hourly activity" });
    expect(fetchPeopleActivityHourly).toHaveBeenCalledWith(
      "admin-token", "2026-08-10", ["user-1", "user-2"], expect.any(AbortSignal),
    );
    expect(screen.getByText(/Asia\/Kolkata/)).toBeInTheDocument();
    expect(within(hourly).getByRole("rowheader", { name: "08:00" })).toBeInTheDocument();
    expect(within(hourly).getByText("11")).toBeInTheDocument();

    fireEvent.change(screen.getByRole("combobox", { name: "Show activity for" }), {
      target: { value: "user-1" },
    });
    expect(within(hourly).getByText("7")).toBeInTheDocument();
    expect(within(hourly).queryByText("11")).not.toBeInTheDocument();
    expect(fetchPeopleActivityHourly).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Hide hourly trends for Aug 10, 2026" }));
    expect(screen.queryByRole("table", { name: "Hourly activity" })).not.toBeInTheDocument();
  });

  it("applies multiple selected people and exports with the applied userIds array", async () => {
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    exportPeopleActivity.mockResolvedValue({ blob: new Blob(["csv"]), filename: "people.csv" });

    render(<PeopleActivityPage />);
    await screen.findByRole("heading", { name: "People Activity" });
    await screen.findByRole("button", { name: "People: All people" });

    const initialLoadCount = fetchPeopleActivity.mock.calls.length;
    const peopleButton = screen.getByRole("button", { name: "People: All people" });
    expect(peopleButton).toHaveAttribute("aria-haspopup", "dialog");
    fireEvent.click(peopleButton);
    expect(screen.getByRole("dialog", { name: "People filter" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "People options" })).toBeInTheDocument();

    const search = screen.getByRole("searchbox", { name: "Search people" });
    fireEvent.change(search, { target: { value: "two" } });
    expect(fetchPeopleActivity).toHaveBeenCalledTimes(initialLoadCount);

    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "Annotator One" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Reviewer Two" }));

    fireEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() =>
      expect(fetchPeopleActivity).toHaveBeenLastCalledWith("admin-token", {
        userIds: ["user-1", "user-2"],
        dateFrom: "2026-08-05",
        dateTo: "2026-08-11",
      })
    );
    expect(screen.getByRole("button", { name: "People: 2 people selected" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));

    await waitFor(() =>
      expect(exportPeopleActivity).toHaveBeenCalledWith("admin-token", {
        userIds: ["user-1", "user-2"],
        dateFrom: "2026-08-05",
        dateTo: "2026-08-11",
      })
    );

    clickSpy.mockRestore();
  });

  it("applies cleared people selections as all people", async () => {
    render(<PeopleActivityPage />);
    await screen.findByRole("button", { name: "People: All people" });

    fireEvent.click(screen.getByRole("button", { name: "People: All people" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Annotator One" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Reviewer Two" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() =>
      expect(fetchPeopleActivity).toHaveBeenLastCalledWith("admin-token", {
        userIds: [],
        dateFrom: "2026-08-05",
        dateTo: "2026-08-11",
      })
    );
  });
});
