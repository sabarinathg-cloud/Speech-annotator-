"use client";

import type { TaskProgressResponse } from "@outcomes/shared-types";
import { useEffect, useState } from "react";

import { fetchTaskProgress } from "@/lib/api";
import { readTaskSubmission } from "@/lib/task-submission-receipt";

const count = new Intl.NumberFormat();
const percentage = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
const dateLabel = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" });
const blockSize = 25;
const minimumReviews = 10;

export function TaskProgressPanel({
  token,
  viewerId,
  organizationId,
  showTeamProgress,
  batchId,
}: {
  token: string;
  viewerId: string;
  organizationId?: string | null;
  showTeamProgress: boolean;
  batchId?: string;
}) {
  const [report, setReport] = useState<TaskProgressResponse | null>(null);
  const [selectedBatchId, setSelectedBatchId] = useState("");
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [receiptBatchId, setReceiptBatchId] = useState<string | null>(null);

  useEffect(() => {
    const receipt = readTaskSubmission(viewerId, organizationId);
    if (!receipt || (batchId && receipt.batchId !== batchId)) return;
    setReceiptBatchId(receipt.batchId);
    setSelectedBatchId(receipt.batchId);
    const timer = window.setTimeout(() => setReceiptBatchId(null), Math.max(0, receipt.expiresAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [viewerId, organizationId, batchId]);

  useEffect(() => {
    let request: AbortController | null = null;
    let timeout: number | undefined;
    let disposed = false;

    async function refresh() {
      if (document.visibilityState === "hidden" || request) return;
      request = new AbortController();
      timeout = window.setTimeout(() => request?.abort(), 12_000);
      setFailed(false);
      try {
        const data = await fetchTaskProgress(token, organizationId, request.signal, batchId);
        if (!disposed) setReport(data);
      } catch {
        if (!disposed) setFailed(true);
      } finally {
        window.clearTimeout(timeout);
        request = null;
      }
    }

    void refresh();
    const interval = window.setInterval(refresh, 60_000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      disposed = true;
      request?.abort();
      window.clearTimeout(timeout);
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [token, organizationId, batchId, attempt]);

  const batch = report?.batches.find((item) => item.id === selectedBatchId) ?? report?.batches[0];
  if (!batch && report && !failed && !receiptBatchId) return null;
  const personal = batch?.personal;
  const team = showTeamProgress && batch && batch.submitted !== null && batch.total !== null
    ? { submitted: batch.submitted, total: batch.total }
    : null;
  const showReceipt = receiptBatchId !== null && (!batch || receiptBatchId === batch.id);
  const todayCount = personal?.submitted_today ?? 0;
  const block = Math.max(1, Math.ceil(todayCount / blockSize));
  const blockProgress = todayCount - (block - 1) * blockSize;
  const remainingToGoal = (personal?.goal ?? 0) - (personal?.goal_submitted_today ?? 0);

  return (
    <section className="oa-card mt-4 min-w-0 space-y-3 px-4 py-3" aria-labelledby="task-progress-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="task-progress-title" className="oa-title font-semibold">{batchId ? "Your submission progress" : "Batch progress"}</h3>
        {batch && report && (
          report.batches.length === 1 ? <p className="min-w-0 break-all text-xs text-[#625d7f]">{batch.name}</p> : (
            <label className="flex min-w-0 flex-wrap items-center gap-2 text-xs font-medium text-[#625d7f]">
              Batch
              <select className="oa-select max-w-full sm:max-w-96" value={batch.id} onChange={(event) => setSelectedBatchId(event.target.value)}>
                {report.batches.map((item) => <option key={item.id} value={item.id}>{item.name} · {item.id.slice(0, 8)}</option>)}
              </select>
            </label>
          )
        )}
      </div>

      {showReceipt && (
        <p role="status" className="rounded-lg border border-[#dbe8e2] bg-[#f6fbf8] px-3 py-2 text-sm font-medium text-[#236140]">
          ✓ Task submitted{personal && todayCount > 0 ? ` · ${blockProgress} of ${blockSize} in block ${block}` : ""}
        </p>
      )}

      {!batch && !failed && <p role="status" className="text-xs text-[#625d7f]">Loading batch progress…</p>}
      {failed && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-[#991b1b]">
          <p role="status">{batch ? "Could not refresh batch progress." : "Could not load batch progress."}</p>
          <button type="button" className="oa-btn-secondary px-2 py-1" onClick={() => setAttempt((value) => value + 1)}>Retry progress</button>
        </div>
      )}

      {batch && report && (
        <div className={personal && team ? "grid min-w-0 gap-3 md:grid-cols-2" : ""}>
          {personal && (
            <div className="grid gap-3 rounded-lg border border-[#e5dbf2] bg-[#fbf8ff] px-3 py-2 md:grid-cols-2 xl:grid-cols-3">
              <div>
              <h4 className="text-sm font-semibold">Your daily goal <span className="text-xs font-normal text-[#625d7f]">· Private</span></h4>
              {personal.goal !== null ? (
                <>
                  <p className="my-1 text-sm font-medium">
                    {count.format(personal.goal_submitted_today)} of {count.format(personal.goal)} toward today’s goal
                  </p>
                  <progress
                    aria-label="Your daily goal"
                    className="block h-2 w-full accent-[#6d4bb1]"
                    value={Math.min(personal.goal_submitted_today, personal.goal)}
                    max={personal.goal}
                  />
                  <p className="mt-1 text-xs font-medium text-[#236140]">
                    {remainingToGoal > 0 ? `${count.format(remainingToGoal)} to goal` : "Goal reached"}
                    {remainingToGoal < 0 && ` · ${count.format(-remainingToGoal)} extra submitted`}
                  </p>
                </>
              ) : (
                <p className="my-1 text-sm text-[#625d7f]">
                  {personal.pending ? "A recorded deadline is needed to calculate a goal." : "You’re caught up in this batch."}
                </p>
              )}
              <p className="mt-1 text-xs text-[#625d7f]">
                {count.format(todayCount)} first submissions today
              </p>
              </div>

              <div>
                <h4 className="text-sm font-semibold">Work block {count.format(block)}</h4>
                <p className="my-1 text-sm font-medium">{blockProgress} of {blockSize} submitted</p>
                <progress aria-label="Work block progress" className="block h-2 w-full accent-[#6d4bb1]" value={blockProgress} max={blockSize} />
                {blockProgress === blockSize && <p className="mt-1 text-xs font-medium text-[#236140]">Block complete</p>}
              </div>

              <div>
                <h4 className="text-sm font-semibold">Deadline pace</h4>
                <p className="my-1 text-sm font-medium">
                  {count.format(personal.pending)} remaining
                  {personal.deadline_pace != null && ` · ${count.format(personal.deadline_pace)}/day`}
                </p>
                {personal.next_due_date && (
                  <p className="text-xs text-[#625d7f]">
                    {personal.next_due_date < report.date ? "Overdue since" : "Next deadline"} {dateLabel.format(new Date(personal.next_due_date))}
                    {personal.days_to_next_due != null && personal.days_to_next_due > 0 && ` · ${personal.days_to_next_due} calendar ${personal.days_to_next_due === 1 ? "day" : "days"} including today`}
                  </p>
                )}
                {personal.pending_without_deadline > 0 && <p className="text-xs text-[#625d7f]">{count.format(personal.pending_without_deadline)} without a deadline</p>}
              </div>

              {personal.reviewed_tasks >= minimumReviews && (
                <div className="text-xs text-[#625d7f] md:col-span-2 xl:col-span-3">
                  <span className="font-semibold">First-pass approval</span> {percentage.format(personal.first_pass_approved / personal.reviewed_tasks)} · {count.format(personal.first_pass_approved)} of {count.format(personal.reviewed_tasks)} reviewed
                </div>
              )}
            </div>
          )}

          {team && <div className="rounded-lg border border-[#dbe8e2] bg-[#f6fbf8] px-3 py-2">
            <h4 className="text-sm font-semibold">Team progress</h4>
            <p className="my-1 text-sm font-medium">
              {count.format(team.submitted)} of {count.format(team.total)} submitted · {percentage.format(team.submitted / team.total)}
            </p>
            <progress
              aria-label="Team progress"
              className="block h-2 w-full accent-[#267759]"
              value={team.submitted}
              max={team.total}
            />
          </div>}
        </div>
      )}
    </section>
  );
}
