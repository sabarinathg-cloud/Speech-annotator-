"use client";

import { usePathname } from "next/navigation";
import { useEffect, useRef } from "react";

import { useAuth } from "@/components/auth-provider";
import { recordActivityHeartbeat } from "@/lib/api";

const HEARTBEAT_INTERVAL_MS = 15_000;
const IDLE_THRESHOLD_SECONDS = 60;
const MAX_CLIENT_HEARTBEAT_SECONDS = 60;

// Quantize shared boundaries once so short, consecutive tasks don't gain or lose seconds.
function currentSecond() {
  return Math.floor(Date.now() / 1000);
}

export function ActivityTracker({ enabled }: { enabled: boolean }) {
  const { accessToken, activeOrganizationId, user } = useAuth();
  const pathname = usePathname();
  const activeUntil = useRef(0);

  useEffect(() => {
    activeUntil.current = currentSecond() + IDLE_THRESHOLD_SECONDS;
  }, [enabled, user?.id]);

  useEffect(() => {
    if (!enabled || !accessToken || !activeOrganizationId) return;

    const taskId = taskIdFromPathname(pathname);
    const foreground = () => document.visibilityState === "visible" && document.hasFocus();
    let tracking = foreground();
    let cursor = currentSecond();
    let playing = isAnyMediaPlaying();
    let eventCount = 0;

    // Close the old interval before changing the task, organization or activity state.
    // Network latency must not delay measuring the next interval.
    const flush = (end = currentSecond()) => {
      if (!tracking || end <= cursor) return;
      const start = Math.max(cursor, end - MAX_CLIENT_HEARTBEAT_SECONDS);
      cursor = end;
      const activeEnd = playing ? end : Math.max(start, Math.min(end, activeUntil.current));
      for (const [from, to, active] of [[start, activeEnd, true], [activeEnd, end, false]] as const) {
        if (from === to) continue;
        const payload = {
          task_id: taskId,
          route: pathname,
          active_seconds: active ? to - from : 0,
          idle_seconds: active ? 0 : to - from,
          event_count: eventCount,
          started_at: new Date(from * 1000).toISOString(),
          ended_at: new Date(to * 1000).toISOString(),
        };
        eventCount = 0;
        void recordActivityHeartbeat(accessToken, payload, activeOrganizationId).catch(() => {
          // A tracking failure must never interrupt annotation or a save.
        });
      }
    };

    function markActive() {
      if (!tracking) return;
      const now = currentSecond();
      if (!playing && now > activeUntil.current) flush(now);
      activeUntil.current = now + IDLE_THRESHOLD_SECONDS;
      eventCount = Math.min(eventCount + 1, 10000);
    }

    function updatePlayback() {
      const next = isAnyMediaPlaying();
      if (playing === next) return;
      const now = currentSecond();
      if (now > activeUntil.current) flush(now);
      playing = next;
    }

    function pauseTracking() {
      flush();
      tracking = false;
    }

    function syncForeground() {
      if (!foreground()) {
        pauseTracking();
      } else if (!tracking) {
        cursor = currentSecond();
        tracking = true;
        playing = isAnyMediaPlaying();
        markActive();
      }
    }

    const activityEvents = ["click", "keydown", "pointerdown", "mousemove", "scroll", "touchstart", "input"];
    const mediaEvents = ["playing", "pause", "ended", "waiting", "emptied"];
    activityEvents.forEach((name) => window.addEventListener(name, markActive, { passive: true }));
    mediaEvents.forEach((name) => document.addEventListener(name, updatePlayback, true));
    document.addEventListener("visibilitychange", syncForeground);
    window.addEventListener("focus", syncForeground);
    window.addEventListener("blur", pauseTracking);
    window.addEventListener("pagehide", pauseTracking);
    window.addEventListener("pageshow", syncForeground);
    const intervalId = window.setInterval(() => {
      if (!tracking) return;
      flush();
      playing = isAnyMediaPlaying();
    }, HEARTBEAT_INTERVAL_MS);

    return () => {
      window.clearInterval(intervalId);
      activityEvents.forEach((name) => window.removeEventListener(name, markActive));
      mediaEvents.forEach((name) => document.removeEventListener(name, updatePlayback, true));
      document.removeEventListener("visibilitychange", syncForeground);
      window.removeEventListener("focus", syncForeground);
      window.removeEventListener("blur", pauseTracking);
      window.removeEventListener("pagehide", pauseTracking);
      window.removeEventListener("pageshow", syncForeground);
      pauseTracking();
    };
  }, [activeOrganizationId, accessToken, enabled, pathname, user?.id]);

  return null;
}

function taskIdFromPathname(pathname: string): string | null {
  const match = pathname.match(/^\/tasks\/([^/?#]+)/);
  return match ? decodeURIComponent(match[1]) : null;
}

function isAnyMediaPlaying(): boolean {
  return Array.from(document.querySelectorAll("audio, video")).some((element) => {
    const mediaElement = element as HTMLMediaElement;
    return !mediaElement.paused && !mediaElement.ended && mediaElement.readyState > 2;
  });
}
