"use client";

import type {
  AdminUser,
  PeopleActivityDaily,
  PeopleActivityHourlyResponse,
  PeopleActivityResponse,
  PeopleActivitySummary,
} from "@outcomes/shared-types";
import { Fragment, useCallback, useEffect, useId, useMemo, useState } from "react";

import { useAuth } from "@/components/auth-provider";
import { PeopleMultiSelect } from "@/components/people-multi-select";
import { exportPeopleActivity, fetchPeopleActivity, fetchPeopleActivityHourly, fetchUsers } from "@/lib/api";

interface ActivityFilters {
  userIds: string[];
  dateFrom: string;
  dateTo: string;
}

function dateInputValue(value: Date): string {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, "0");
  const day = String(value.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function defaultFilters(): ActivityFilters {
  const dateTo = new Date();
  const dateFrom = new Date(dateTo);
  dateFrom.setDate(dateFrom.getDate() - 6);
  return {
    userIds: [],
    dateFrom: dateInputValue(dateFrom),
    dateTo: dateInputValue(dateTo),
  };
}

function formatDuration(seconds: number): string {
  const safeSeconds = Math.max(0, Math.round(seconds));
  const hours = Math.floor(safeSeconds / 3600);
  const minutes = Math.floor((safeSeconds % 3600) / 60);
  const remainder = safeSeconds % 60;
  const secondsLabel = remainder ? ` ${remainder}s` : "";
  if (hours > 0) return `${hours}h ${minutes}m${secondsLabel}`;
  if (minutes > 0) return `${minutes}m${secondsLabel}`;
  return `${safeSeconds}s`;
}

function formatDateTime(value: string | null, timeZone?: string): string {
  if (!value) return "No activity";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "No activity" : parsed.toLocaleString(undefined, { timeZone });
}

function formatDate(value: string): string {
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleDateString(undefined, {
        day: "numeric",
        month: "short",
        timeZone: "UTC",
        year: "numeric",
      });
}

function formatOptional(value: number | null, suffix = ""): string {
  return value === null ? "-" : `${value.toFixed(2)}${suffix}`;
}

function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function MetricCells({ summary, completionScale = 0, timeZone }: {
  summary: PeopleActivitySummary;
  completionScale?: number;
  timeZone?: string;
}) {
  return (
    <>
      <td className="whitespace-nowrap px-3 py-3 font-semibold text-[#241f43]">
        {formatDuration(summary.active_seconds)}
      </td>
      <td className="whitespace-nowrap px-3 py-3 text-[#55506d]">
        {formatDuration(summary.task_active_seconds)}
      </td>
      <td className="whitespace-nowrap px-3 py-3 text-[#55506d]">
        {formatDuration(summary.idle_seconds)}
      </td>
      <td className="whitespace-nowrap px-3 py-3 font-semibold text-[#241f43]">
        {summary.completed_segments}
        {completionScale > 0 ? (
          <div aria-hidden="true" className="mt-1 h-1.5 w-20 overflow-hidden rounded-full bg-[#eee8f5]">
            <div
              className="h-full rounded-full bg-[#7750b1]"
              style={{ width: `${(summary.completed_segments / completionScale) * 100}%` }}
            />
          </div>
        ) : null}
      </td>
      <td className="whitespace-nowrap px-3 py-3 text-[#55506d]">
        {summary.average_active_seconds_per_segment === null
          ? "-"
          : formatDuration(summary.average_active_seconds_per_segment)}
      </td>
      <td className="whitespace-nowrap px-3 py-3 text-[#55506d]">
        {formatOptional(summary.efficiency_segments_per_active_hour, "/hr")}
      </td>
      <td className="whitespace-nowrap px-3 py-3 text-[#55506d]">
        {summary.focus_rate === null ? "-" : `${(summary.focus_rate * 100).toFixed(1)}%`}
      </td>
      <td className="min-w-[170px] px-3 py-3 text-[#706a87]">
        {formatDateTime(summary.last_activity_at, timeZone)}
      </td>
    </>
  );
}

function HourlyActivity({ accessToken, date, people }: {
  accessToken: string;
  date: string;
  people: PeopleActivityResponse["items"];
}) {
  const [activity, setActivity] = useState<PeopleActivityHourlyResponse | null>(null);
  const [personId, setPersonId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const userIds = people.map((person) => person.user_id);
    fetchPeopleActivityHourly(accessToken, date, userIds, controller.signal)
      .then((response) => {
        if (!controller.signal.aborted) setActivity(response);
      })
      .catch((loadError: unknown) => {
        if (controller.signal.aborted) return;
        setError(loadError instanceof Error ? loadError.message : "Could not load hourly activity.");
      });
    return () => controller.abort();
  }, [accessToken, attempt, date, people]);

  if (error) {
    return (
      <div className="oa-alert-error flex items-center gap-3">
        <span role="alert">{error}</span>
        <button
          className="oa-btn-secondary"
          type="button"
          onClick={() => {
            setError(null);
            setAttempt((count) => count + 1);
          }}
        >
          Retry
        </button>
      </div>
    );
  }
  if (!activity) return <p role="status" className="text-[#706a87]">Loading hourly activity...</p>;

  const hours = personId
    ? activity.items.find((person) => person.user_id === personId)?.hourly ?? []
    : activity.hourly;
  const completionScale = Math.max(0, ...hours.map((hour) => hour.completed_segments));
  const hasActivity = hours.some((hour) => hour.total_tracked_seconds > 0 || hour.completed_segments > 0);
  return (
    <div className="rounded-xl border border-[#ece5f4] bg-white">
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div>
          <h4 className="font-semibold text-[#241f43]">Hourly trends · {formatDate(date)}</h4>
          <p className="text-xs text-[#706a87]">
            {activity.timezone} · Tracked time is grouped by when each activity entry starts.
          </p>
        </div>
        <label className="flex items-center gap-2 text-xs font-semibold text-[#5f5878]">
          Show activity for
          <select
            className="oa-input"
            value={personId}
            onChange={(event) => setPersonId(event.target.value)}
          >
            <option value="">Team total</option>
            {people.map((person) => (
              <option key={person.user_id} value={person.user_id}>{person.user_name}</option>
            ))}
          </select>
        </label>
      </div>
      {hasActivity ? (
        <table aria-label="Hourly activity" className="w-full text-left text-sm">
          <thead className="bg-[#faf7fd] text-[11px] uppercase tracking-[0.1em] text-[#746c8d]">
            <tr>
              <th scope="col" className="px-3 py-3">Hour starting</th>
              <th scope="col" className="px-3 py-3">Active</th>
              <th scope="col" className="px-3 py-3">Task time</th>
              <th scope="col" className="px-3 py-3">Idle</th>
              <th scope="col" className="px-3 py-3">Done</th>
              <th scope="col" className="px-3 py-3">Avg / segment</th>
              <th scope="col" className="px-3 py-3">Efficiency</th>
              <th scope="col" className="px-3 py-3">Focus</th>
              <th scope="col" className="px-3 py-3">Last activity</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[#eee8f5]">
            {hours.map((hour) => (
              <tr key={hour.hour}>
                <th scope="row" className="whitespace-nowrap px-3 py-3 font-semibold text-[#241f43]">
                  {String(hour.hour).padStart(2, "0")}:00
                </th>
                <MetricCells summary={hour} completionScale={completionScale} timeZone={activity.timezone} />
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="border-t border-[#ece5f4] px-4 py-5 text-[#706a87]">
          No hourly activity was recorded for this selection.
        </p>
      )}
    </div>
  );
}

function DailyRows({ accessToken, daily, report }: {
  accessToken: string;
  daily: PeopleActivityDaily;
  report: PeopleActivityResponse;
}) {
  const dateLabel = formatDate(daily.date);
  const [expanded, setExpanded] = useState(false);
  const hourlyId = useId();
  return (
    <Fragment>
      <tr className="bg-[#f5effb]">
        <td className="whitespace-nowrap px-3 py-3 font-semibold text-[#241f43]">
          <div>{dateLabel}</div>
          <button
            aria-controls={hourlyId}
            aria-expanded={expanded}
            aria-label={`${expanded ? "Hide" : "Show"} hourly trends for ${dateLabel}`}
            className="mt-1 rounded text-xs text-[#54407c] underline underline-offset-2"
            type="button"
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? "Hide hourly trends" : "Hourly trends"}
          </button>
        </td>
        <td className="min-w-[220px] px-3 py-3 font-semibold text-[#241f43]">Team total</td>
        <MetricCells summary={daily} timeZone={report.timezone} />
      </tr>
      {report.items.map((item) => {
        const userDaily = item.daily.find((entry) => entry.date === daily.date);
        if (!userDaily) return null;
        return (
          <tr className="bg-white" key={`${daily.date}-${item.user_id}`}>
            <td className="whitespace-nowrap px-3 py-3 text-[#706a87]">{dateLabel}</td>
            <td className="min-w-[220px] px-3 py-3">
              <p className="font-semibold text-[#241f43]">{item.user_name}</p>
              <p className="text-xs text-[#706a87]">{item.role}</p>
            </td>
            <MetricCells summary={userDaily} timeZone={report.timezone} />
          </tr>
        );
      })}
      <tr hidden={!expanded} id={hourlyId} className="bg-[#fbf9fd]">
        <td className="px-4 py-4" colSpan={10}>
          {expanded ? <HourlyActivity accessToken={accessToken} date={daily.date} people={report.items} /> : null}
        </td>
      </tr>
    </Fragment>
  );
}

export default function PeopleActivityPage() {
  const { accessToken, user } = useAuth();
  const initialFilters = useMemo(defaultFilters, []);
  const [filters, setFilters] = useState<ActivityFilters>(initialFilters);
  const [appliedFilters, setAppliedFilters] = useState<ActivityFilters>(initialFilters);
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [report, setReport] = useState<PeopleActivityResponse | null>(null);
  const [expandedUsers, setExpandedUsers] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadReport = useCallback(async () => {
    if (!accessToken || user?.role !== "ADMIN") return;
    setLoading(true);
    setError(null);
    try {
      const [userResponse, activityResponse] = await Promise.all([
        fetchUsers(accessToken, { scope: "all" }),
        fetchPeopleActivity(accessToken, {
          userIds: appliedFilters.userIds,
          dateFrom: appliedFilters.dateFrom,
          dateTo: appliedFilters.dateTo,
        }),
      ]);
      setUsers(userResponse.items);
      setReport(activityResponse);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : "Could not load people activity.");
    } finally {
      setLoading(false);
    }
  }, [accessToken, appliedFilters, user?.role]);

  useEffect(() => {
    void loadReport();
  }, [loadReport]);

  function applyFilters(): void {
    if (filters.dateFrom > filters.dateTo) {
      setError("From date must be on or before to date.");
      return;
    }
    setAppliedFilters({ ...filters, userIds: [...filters.userIds] });
  }

  async function handleExport(): Promise<void> {
    if (!accessToken) return;
    setExporting(true);
    setError(null);
    try {
      const result = await exportPeopleActivity(accessToken, {
        userIds: appliedFilters.userIds,
        dateFrom: appliedFilters.dateFrom,
        dateTo: appliedFilters.dateTo,
      });
      downloadBlob(result.blob, result.filename);
    } catch (exportError) {
      setError(exportError instanceof Error ? exportError.message : "Could not export people activity.");
    } finally {
      setExporting(false);
    }
  }

  function toggleUser(userId: string): void {
    setExpandedUsers((current) => {
      const next = new Set(current);
      if (next.has(userId)) next.delete(userId);
      else next.add(userId);
      return next;
    });
  }

  const rangeCards: Array<[string, string]> = report
    ? [
        ["People", report.items.length.toLocaleString()],
        ["Active time", formatDuration(report.overall.active_seconds)],
        ["Task time", formatDuration(report.overall.task_active_seconds)],
        ["Idle time", formatDuration(report.overall.idle_seconds)],
        ["Segments done", report.overall.completed_segments.toLocaleString()],
        [
          "Avg / segment",
          report.overall.average_active_seconds_per_segment === null
            ? "-"
            : formatDuration(report.overall.average_active_seconds_per_segment),
        ],
        ["Efficiency", formatOptional(report.overall.efficiency_segments_per_active_hour, "/hr")],
        ["Focus", report.overall.focus_rate === null ? "-" : `${(report.overall.focus_rate * 100).toFixed(1)}%`],
      ]
    : [];

  return (
    <div className="space-y-4">
      <section className="oa-card px-5 py-5 sm:px-6">
        <div className="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-[0.14em] text-[#7a7193]">Admin report</p>
            <h2 className="oa-title mt-1 text-2xl font-semibold">People Activity</h2>
            <p className="mt-1 text-sm text-[#68627e]">Combined work time across every organization.</p>
          </div>
          <div className="grid gap-3 sm:grid-cols-4 lg:min-w-[760px]">
            <div className="text-xs font-semibold text-[#5f5878]">
              <span>People</span>
              <PeopleMultiSelect
                users={users}
                selectedIds={filters.userIds}
                onChange={(userIds) => setFilters((current) => ({ ...current, userIds }))}
              />
            </div>
            <label className="text-xs font-semibold text-[#5f5878]">
              From
              <input
                aria-label="From"
                className="oa-input mt-1 w-full"
                type="date"
                value={filters.dateFrom}
                onChange={(event) => setFilters((current) => ({ ...current, dateFrom: event.target.value }))}
              />
            </label>
            <label className="text-xs font-semibold text-[#5f5878]">
              To
              <input
                aria-label="To"
                className="oa-input mt-1 w-full"
                type="date"
                value={filters.dateTo}
                onChange={(event) => setFilters((current) => ({ ...current, dateTo: event.target.value }))}
              />
            </label>
            <div className="flex items-end gap-2">
              <button className="oa-btn-primary flex-1" type="button" onClick={applyFilters}>
                Apply
              </button>
              <button
                className="oa-btn-secondary whitespace-nowrap"
                type="button"
                disabled={exporting || loading}
                onClick={() => void handleExport()}
              >
                {exporting ? "Exporting..." : "Export CSV"}
              </button>
            </div>
          </div>
        </div>
      </section>

      {error ? <div className="oa-alert-error">{error}</div> : null}

      <section aria-labelledby="range-total-heading" className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 id="range-total-heading" className="font-semibold text-[#241f43]">
            Selected range total
          </h3>
          <span className="text-xs text-[#706a87]">
            {report ? `${report.date_from} to ${report.date_to}` : "Loading"}
          </span>
        </div>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-8">
          {(loading || !report
            ? [
                ["People", "..."],
                ["Active time", "..."],
                ["Task time", "..."],
                ["Idle time", "..."],
              ]
            : rangeCards
          ).map(([label, value]) => (
            <div className="oa-card min-h-[82px] px-4 py-3" key={label}>
              <p className="text-[11px] font-semibold uppercase tracking-[0.12em] text-[#7a7193]">{label}</p>
              <p className="mt-1 text-xl font-semibold text-[#241f43]">{value}</p>
            </div>
          ))}
        </div>
      </section>

      <section className="oa-card overflow-hidden">
        <div className="flex items-center justify-between border-b border-[#ece5f4] px-5 py-3">
          <div>
            <h3 className="font-semibold text-[#241f43]">Daily activity</h3>
            <p className="text-xs text-[#706a87]">
              {report?.timezone && `${report.timezone} · `}Focus is the share of active time spent on tasks.
            </p>
          </div>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[1260px] text-left text-sm">
            <thead className="bg-[#faf7fd] text-[11px] uppercase tracking-[0.1em] text-[#746c8d]">
              <tr>
                <th className="px-3 py-3">Date</th>
                <th className="px-3 py-3">Person</th>
                <th className="px-3 py-3">Active</th>
                <th className="px-3 py-3">Task time</th>
                <th className="px-3 py-3">Idle</th>
                <th className="px-3 py-3">Done</th>
                <th className="px-3 py-3">Avg / segment</th>
                <th className="px-3 py-3">Efficiency</th>
                <th className="px-3 py-3">Focus</th>
                <th className="px-3 py-3">Last activity</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#eee8f5]">
              {loading ? (
                <tr>
                  <td className="px-4 py-8 text-center text-[#706a87]" colSpan={10}>
                    Loading activity...
                  </td>
                </tr>
              ) : accessToken && report?.daily.length ? (
                report.daily.map((daily) => (
                  <DailyRows accessToken={accessToken} daily={daily} key={daily.date} report={report} />
                ))
              ) : (
                <tr>
                  <td className="px-4 py-8 text-center text-[#706a87]" colSpan={10}>
                    No daily activity was recorded for this period.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="oa-card overflow-hidden">
        <div className="flex items-center justify-between border-b border-[#ece5f4] px-5 py-3">
          <div>
            <h3 className="font-semibold text-[#241f43]">Selected range by person</h3>
            <p className="text-xs text-[#706a87]">Expand a person to see each organization contribution.</p>
          </div>
          <span className="text-xs text-[#706a87]">
            {report ? `${report.date_from} to ${report.date_to}` : "Loading"}
          </span>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[1160px] text-left text-sm">
            <thead className="bg-[#faf7fd] text-[11px] uppercase tracking-[0.1em] text-[#746c8d]">
              <tr>
                <th className="px-3 py-3">Person</th>
                <th className="px-3 py-3">Active</th>
                <th className="px-3 py-3">Task time</th>
                <th className="px-3 py-3">Idle</th>
                <th className="px-3 py-3">Done</th>
                <th className="px-3 py-3">Avg / segment</th>
                <th className="px-3 py-3">Efficiency</th>
                <th className="px-3 py-3">Focus</th>
                <th className="px-3 py-3">Last activity</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#eee8f5]">
              {loading ? (
                <tr>
                  <td className="px-4 py-8 text-center text-[#706a87]" colSpan={9}>Loading activity...</td>
                </tr>
              ) : report?.items.length ? (
                report.items.map((item) => {
                  const expanded = expandedUsers.has(item.user_id);
                  return (
                    <Fragment key={item.user_id}>
                      <tr className="bg-white">
                        <td className="min-w-[230px] px-3 py-3">
                          <div className="flex items-center gap-2">
                            <button
                              aria-expanded={expanded}
                              aria-label={`${expanded ? "Hide" : "Show"} organization breakdown for ${item.user_name}`}
                              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-[#ded3ee] text-[#4f476e]"
                              type="button"
                              onClick={() => toggleUser(item.user_id)}
                            >
                              {expanded ? "−" : "+"}
                            </button>
                            <div>
                              <p className="font-semibold text-[#241f43]">{item.user_name}</p>
                              <p className="text-xs text-[#706a87]">{item.user_email} · {item.role}</p>
                            </div>
                          </div>
                        </td>
                        <MetricCells summary={item.overall} timeZone={report.timezone} />
                      </tr>
                      {expanded
                        ? item.organizations.map((organization) => (
                            <tr className="bg-[#fbf9fd]" key={`${item.user_id}-${organization.organization_id}`}>
                              <td className="px-3 py-3 pl-12">
                                <p className="font-semibold text-[#4f476e]">{organization.organization_name}</p>
                                <p className="text-xs text-[#817a96]">
                                  {formatDuration(organization.task_active_seconds)} task time
                                </p>
                              </td>
                              <MetricCells summary={organization} timeZone={report.timezone} />
                            </tr>
                          ))
                        : null}
                    </Fragment>
                  );
                })
              ) : (
                <tr>
                  <td className="px-4 py-8 text-center text-[#706a87]" colSpan={9}>
                    No activity was recorded for this period.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
