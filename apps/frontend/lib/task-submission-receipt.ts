const storageKey = "outcomes-task-submission-receipt";
const receiptDurationMs = 30_000;

interface SubmissionReceipt {
  batchId: string;
  viewerId: string;
  organizationId: string | null;
  expiresAt: number;
}

export function rememberTaskSubmission(batchId: string, viewerId: string, organizationId?: string | null) {
  const receipt: SubmissionReceipt = {
    batchId, viewerId, organizationId: organizationId ?? null, expiresAt: Date.now() + receiptDurationMs,
  };
  try {
    sessionStorage.setItem(storageKey, JSON.stringify(receipt));
  } catch {
    // A successful server write does not depend on browser storage.
  }
}

export function readTaskSubmission(viewerId: string, organizationId?: string | null): SubmissionReceipt | null {
  try {
    const raw = sessionStorage.getItem(storageKey);
    if (!raw) return null;
    const receipt = JSON.parse(raw) as SubmissionReceipt;
    if (receipt.expiresAt <= Date.now()) {
      sessionStorage.removeItem(storageKey);
      return null;
    }
    if (receipt.viewerId === viewerId && receipt.organizationId === (organizationId ?? null)) {
      return receipt;
    }
  } catch {
    return null;
  }
  return null;
}
