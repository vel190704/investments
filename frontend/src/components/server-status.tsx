"use client";

import { useSyncExternalStore } from "react";
import { Button } from "@/components/ui/button";
import { bannerText, connection } from "@/lib/wake";

/** "Still waiting" while a request is slow, "waking up" only while it is really retrying (cold start), "not
 * responding" after giving up; with a retry button. Never raw errors. */
export function ServerStatus() {
  const state = useSyncExternalStore(connection.subscribe, connection.get, () => "ok" as const);
  if (state === "ok") return null;
  const down = state === "down";
  return (
    <div role="status" aria-live="polite"
         className="fixed inset-x-0 top-0 z-50 flex flex-wrap items-center justify-center gap-3 border-b border-border bg-background px-4 py-2 text-sm">
      <span>{bannerText(state)}</span>
      {state !== "slow" && (  // while a request is merely slow, a reload would abort it (e.g. a Confirm import)
        <Button size="sm" variant="outline"
                onClick={() => { if (!connection.retryNow()) window.location.reload(); }}>
          {down ? "Retry" : "Retry now"}
        </Button>
      )}
    </div>
  );
}
