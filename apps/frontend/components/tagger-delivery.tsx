"use client";

import type { DeliveryDay, DeliveryMetricsResponse } from "@outcomes/shared-types";
import Link from "next/link";
import { type FormEvent, useEffect, useMemo, useState } from "react";

import { fetchDeliveryMetrics } from "@/lib/api";

const formatCount = new Intl.NumberFormat("en-US");
const number = (value: number) => formatCount.format(value);
const personKey = (id: string | null) => id ?? "unassigned";

function emptyDay(date: string): DeliveryDay {
  return { date, submitted: 0, on_time: 0, late: 0, without_deadline: 0 };
}

function combineDays(target: DeliveryDay, source: DeliveryDay) {
  target.submitted += source.submitted;
  target.on_time += source.on_time;
  target.late += source.late;
  target.without_deadline += source.without_deadline;
}

function calendarDays(start: string, end: string): string[] {
  const days: string[] = [];
  const cursor = new Date(`${start}T00:00:00Z`);
  const last = new Date(`${end}T00:00:00Z`);
  while (cursor <= last) {
    days.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  return days;
}

export function TaggerDelivery({ token, organizationId }: { token: string; organizationId?: string | null }) {
  const [report, setReport] = useState<DeliveryMetricsResponse | null>(null);
  const [person, setPerson] = useState("all");
  const [batch, setBatch] = useState("all");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [range, setRange] = useState({ from: "", to: "" });
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    let current = true;
    setBusy(true);
    setError("");
    setReport(null);
    const timer = setTimeout(() => {
      controller.abort();
      if (current) {
        setError("Delivery metrics took too long to load.");
        setBusy(false);
      }
    }, 25_000);

    void fetchDeliveryMetrics(token, organizationId, range.from, range.to, controller.signal)
      .then((data) => {
        if (!current || controller.signal.aborted) return;
        setReport(data);
        setDateFrom(data.date_from);
        setDateTo(data.date_to);
        setPerson((selected) => data.groups.some((group) => personKey(group.user_id) === selected) ? selected : "all");
        setBatch((selected) => data.batches.some((item) => item.id === selected) ? selected : "all");
      })
      .catch((reason: unknown) => {
        if (current && !controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : "Delivery metrics could not be loaded.");
        }
      })
      .finally(() => {
        clearTimeout(timer);
        if (current) setBusy(false);
      });
    return () => {
      current = false;
      clearTimeout(timer);
      controller.abort();
    };
  }, [token, organizationId, range, reload]);

  const { people, batchNames, rows, daily, deadlines } = useMemo(() => {
    const people = new Map<string, string>();
    const batchNames = new Map(report?.batches.map((item) => [item.id, item.name]));
    const dates = report ? calendarDays(report.date_from, report.date_to) : [];
    const byDay = new Map(dates.map((day) => [day, emptyDay(day)]));
    const pendingByDate = new Map<string, number>();

    const rows = (report?.groups ?? []).flatMap((item) => {
      const key = personKey(item.user_id);
      people.set(key, item.user_name);
      if ((person !== "all" && person !== key) || (batch !== "all" && batch !== item.batch_id)) return [];

      const totals = emptyDay("");
      for (const day of item.daily) {
        const combined = byDay.get(day.date);
        if (combined) combineDays(combined, day);
        combineDays(totals, day);
      }
      for (const due of item.deadlines) {
        pendingByDate.set(due.date, (pendingByDate.get(due.date) ?? 0) + due.pending);
      }
      return [{ ...item, totals }];
    });
    return {
      people, batchNames, rows,
      daily: Array.from(byDay.values()).reverse(),
      deadlines: Array.from(pendingByDate).sort(([left], [right]) => left.localeCompare(right)),
    };
  }, [report, person, batch]);

  const peak = Math.max(1, ...daily.map((day) => day.submitted));
  const applyRange = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setRange({ from: dateFrom, to: dateTo });
  };

  return (
    <section className="oa-card min-w-0 space-y-4 p-4" aria-labelledby="delivery-heading">
      <div>
        <h3 id="delivery-heading" className="oa-title text-base font-semibold">Tagger Delivery</h3>
        <p className="mt-1 text-sm text-[#6b7280]">
          Daily first submissions, pending assignment age, and task deadlines by person and upload batch.
        </p>
      </div>
      <form onSubmit={applyRange} className="flex flex-wrap items-end gap-3">
        <label className="min-w-36 text-xs font-medium text-[#4b5563]">
          Person
          <select className="oa-select mt-1 block w-full" value={person} onChange={(event) => setPerson(event.target.value)}>
            <option value="all">All people</option>
            {[...people].map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>
        </label>
        <label className="min-w-44 max-w-full text-xs font-medium text-[#4b5563]">
          Batch
          <select className="oa-select mt-1 block w-full max-w-72" value={batch} onChange={(event) => setBatch(event.target.value)}>
            <option value="all">All batches</option>
            {report?.batches.map((item) => (
              <option key={item.id} value={item.id}>{item.name} · {item.id.slice(0, 8)}</option>
            ))}
          </select>
        </label>
        <label className="text-xs font-medium text-[#4b5563]">
          Submissions from
          <input className="oa-input mt-1 block" type="date" required value={dateFrom} max={dateTo || report?.as_of} onChange={(event) => setDateFrom(event.target.value)} />
        </label>
        <label className="text-xs font-medium text-[#4b5563]">
          Submissions through
          <input className="oa-input mt-1 block" type="date" required value={dateTo} min={dateFrom || undefined} max={report?.as_of} onChange={(event) => setDateTo(event.target.value)} />
        </label>
        <button type="submit" className="oa-btn-primary px-3 py-2 text-xs" disabled={busy}>Apply dates</button>
      </form>

      {busy && <p role="status" className="text-sm text-[#6b7280]">Loading delivery metrics…</p>}
      {error && (
        <div className="flex flex-wrap items-center gap-3 text-sm text-[#991b1b]">
          <p role="alert">{error}</p>
          <button type="button" className="oa-btn-secondary px-3 py-1" onClick={() => setReload((value) => value + 1)}>Retry delivery metrics</button>
        </div>
      )}
      {report && (
        <>
          <p className="text-xs text-[#6b7280]">
            Backlog as of {report.as_of} ({report.timezone}). Age is measured from the latest recorded assignment.
            Deadline results use current task due dates. Each person receives credit for their first submission of a task.
          </p>
          <div className="max-h-96 overflow-auto">
            <table className="min-w-full text-left text-sm">
              <caption className="sr-only">Delivery by person and batch</caption>
              <thead className="sticky top-0 bg-[#f8fafc] text-xs text-[#4b5563]">
                <tr>
                  {["Person", "Batch", "Submitted in range", "Pending", "Pending age", "Pending deadlines", "Submission timeliness"].map((label) => (
                    <th key={label} scope="col" className="px-3 py-2">{label}</th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-[#eef2f7]">
                {rows.map((item) => {
                  const backlog = item.backlog;
                  return (
                    <tr key={`${personKey(item.user_id)}-${item.batch_id}`}>
                      <th scope="row" className="whitespace-nowrap px-3 py-2 font-medium">{item.user_name}</th>
                      <td className="min-w-32 px-3 py-2 [overflow-wrap:anywhere]">
                        <button type="button" className="text-left font-medium text-[#2563eb] hover:underline" onClick={() => { setPerson(personKey(item.user_id)); setBatch(item.batch_id); }}>
                          {batchNames.get(item.batch_id) ?? item.batch_id}
                        </button>
                        <div className="text-xs text-[#6b7280]">{item.batch_id.slice(0, 8)}</div>
                      </td>
                      <td className="px-3 py-2 tabular-nums">{number(item.totals.submitted)}</td>
                      <td className="px-3 py-2 tabular-nums">{number(backlog.total)}</td>
                      <td className="min-w-36 px-3 py-2 text-xs tabular-nums">
                        {backlog.total ? (
                          <>
                            <div>0–6d {number(backlog.days_0_to_6)} · 7–29d {number(backlog.days_7_to_29)}</div>
                            <div>30+d {number(backlog.days_30_plus)} · Unknown {number(backlog.age_unknown)}</div>
                            {backlog.oldest_days !== null && <div>Oldest {backlog.oldest_days}d</div>}
                          </>
                        ) : "—"}
                      </td>
                      <td className="min-w-36 px-3 py-2 text-xs tabular-nums">
                        <div className={backlog.overdue ? "font-medium text-[#991b1b]" : ""}>{number(backlog.overdue)} overdue · {number(backlog.due_today)} due today</div>
                        <div>{number(backlog.without_deadline)} without date</div>
                      </td>
                      <td className="min-w-36 px-3 py-2 text-xs tabular-nums">
                        <div>{number(item.totals.on_time)} on time · {number(item.totals.late)} late</div>
                        <div>{number(item.totals.without_deadline)} without date</div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {!rows.length && <p className="p-3 text-sm text-[#6b7280]">No matching delivery groups.</p>}
          </div>
          <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-2">
            <div className="min-w-0">
              <h4 className="mb-2 text-sm font-semibold">Daily completions</h4>
              <div className="max-h-72 overflow-auto rounded-lg border border-[#e5e7eb]">
                <table className="min-w-full text-left text-xs">
                  <thead className="sticky top-0 bg-[#f8fafc] text-[#4b5563]">
                    <tr><th scope="col" className="px-3 py-2">Date</th><th scope="col" className="px-3 py-2">Submitted</th><th scope="col" className="px-3 py-2">On time</th><th scope="col" className="px-3 py-2">Late</th><th scope="col" className="px-3 py-2">Without date</th></tr>
                  </thead>
                  <tbody className="divide-y divide-[#eef2f7]">
                    {daily.map((day) => (
                      <tr key={day.date}>
                        <th scope="row" className="whitespace-nowrap px-3 py-2 font-medium">{day.date}</th>
                        <td className="min-w-20 px-3 py-2 tabular-nums">
                          {number(day.submitted)}
                          <div aria-hidden="true" className="mt-1 h-1 rounded bg-[#7668bb]" style={{ width: `${100 * day.submitted / peak}%` }} />
                        </td>
                        <td className="px-3 py-2 tabular-nums">{number(day.on_time)}</td>
                        <td className="px-3 py-2 tabular-nums">{number(day.late)}</td>
                        <td className="px-3 py-2 tabular-nums">{number(day.without_deadline)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            <div className="min-w-0">
              <h4 className="mb-2 text-sm font-semibold">Pending by due date</h4>
              {deadlines.length ? (
                <div className="max-h-72 overflow-auto rounded-lg border border-[#e5e7eb]">
                  <table className="min-w-full text-left text-xs">
                    <thead className="sticky top-0 bg-[#f8fafc] text-[#4b5563]">
                      <tr><th scope="col" className="px-3 py-2">Due date</th><th scope="col" className="px-3 py-2">Pending</th><th scope="col" className="px-3 py-2">Status</th></tr>
                    </thead>
                    <tbody className="divide-y divide-[#eef2f7]">
                      {deadlines.map(([date, count]) => (
                        <tr key={date}>
                          <th scope="row" className="px-3 py-2 font-medium">{date}</th>
                          <td className="px-3 py-2 tabular-nums">{number(count)}</td>
                          <td className={date < report.as_of ? "px-3 py-2 font-medium text-[#991b1b]" : "px-3 py-2"}>
                            {date < report.as_of ? "Overdue" : date === report.as_of ? "Due today" : "Upcoming"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : <p className="text-sm text-[#6b7280]">No pending tasks with a due date in this selection.</p>}
              <Link className="mt-2 inline-block text-xs font-medium text-[#2563eb] hover:underline" href="/tasks">Manage due dates in Tasks</Link>
            </div>
          </div>
        </>
      )}
    </section>
  );
}
