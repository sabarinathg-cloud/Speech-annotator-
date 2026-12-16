import React from "react";
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ActivityTracker } from "@/components/activity-tracker";
import { recordActivityHeartbeat } from "@/lib/api";

const state = vi.hoisted(() => ({
  path: "/tasks/first",
  organization: "org-1",
  token: "token",
}));

vi.mock("next/navigation", () => ({ usePathname: () => state.path }));
vi.mock("@/components/auth-provider", () => ({
  useAuth: () => ({ user: { id: "user" }, activeOrganizationId: state.organization, accessToken: state.token }),
}));
vi.mock("@/lib/api", () => ({ recordActivityHeartbeat: vi.fn() }));

const send = vi.mocked(recordActivityHeartbeat);
const payloads = () => send.mock.calls.map(([, payload]) => payload);

describe("ActivityTracker", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-15T08:00:00Z"));
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    state.path = "/tasks/first";
    state.organization = "org-1";
    state.token = "token";
    send.mockResolvedValue({ recorded: true });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.resetAllMocks();
    vi.useRealTimers();
  });

  it("keeps rapid saves on the original task and organization while a request is pending", () => {
    send.mockReturnValueOnce(new Promise(() => {}));
    const view = render(<ActivityTracker enabled />);
    vi.advanceTimersByTime(5400);
    state.path = "/tasks/second";
    view.rerender(<ActivityTracker enabled />);
    vi.advanceTimersByTime(5600);
    state.organization = "org-2";
    state.path = "/tasks";
    view.rerender(<ActivityTracker enabled />);
    vi.advanceTimersByTime(4000);
    view.unmount();

    expect(send.mock.calls.map(([, p, org]) => [p.task_id, p.active_seconds, org])).toEqual([
      ["first", 5, "org-1"], ["second", 6, "org-1"], [null, 4, "org-2"],
    ]);
    expect(payloads()[0].ended_at).toBe(payloads()[1].started_at);
    expect(payloads()[1].ended_at).toBe(payloads()[2].started_at);
  });

  it("splits the inactivity timeout and never backdates a returning click or token refresh", () => {
    const view = render(<ActivityTracker enabled />);
    vi.advanceTimersByTime(3000);
    fireEvent.keyDown(window);
    vi.advanceTimersByTime(72000);
    state.token = "renewed-token";
    view.rerender(<ActivityTracker enabled />);
    vi.advanceTimersByTime(5000);
    fireEvent.click(window);
    vi.advanceTimersByTime(10000);

    expect(payloads().reduce((total, p) => total + p.active_seconds, 0)).toBe(73);
    expect(payloads().reduce((total, p) => total + p.idle_seconds, 0)).toBe(17);
    expect(payloads().at(-1)).toMatchObject({ active_seconds: 10, event_count: 1 });
  });

  it("flushes once when leaving and excludes background tabs and time before consent", () => {
    const view = render(<ActivityTracker enabled={false} />);
    vi.advanceTimersByTime(40000);
    view.rerender(<ActivityTracker enabled />);
    vi.advanceTimersByTime(6000);
    fireEvent.blur(window);
    vi.mocked(document.hasFocus).mockReturnValue(false);
    fireEvent(document, new Event("visibilitychange"));
    vi.advanceTimersByTime(90000);
    vi.mocked(document.hasFocus).mockReturnValue(true);
    fireEvent.focus(window);
    vi.advanceTimersByTime(8000);
    fireEvent(window, new Event("pagehide"));
    view.unmount();

    expect(payloads().map((p) => [p.active_seconds, p.idle_seconds])).toEqual([[6, 0], [8, 0]]);
  });

  it("counts playback beyond the idle threshold only while audio is playing", () => {
    const audio = document.createElement("audio");
    document.body.appendChild(audio);
    try {
      vi.spyOn(audio, "readyState", "get").mockReturnValue(4);
      const paused = vi.spyOn(audio, "paused", "get").mockReturnValue(true);
      render(<ActivityTracker enabled />);
      vi.advanceTimersByTime(65000);
      paused.mockReturnValue(false);
      fireEvent.playing(audio);
      vi.advanceTimersByTime(17000);
      paused.mockReturnValue(true);
      fireEvent.pause(audio);
      vi.advanceTimersByTime(8000);

      expect(payloads().reduce((total, p) => total + p.active_seconds, 0)).toBe(77);
      expect(payloads().reduce((total, p) => total + p.idle_seconds, 0)).toBe(13);
    } finally {
      audio.remove();
    }
  });
});
