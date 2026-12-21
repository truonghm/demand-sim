import {
  active, api, ApiError, readEvents,
  type AgentEvent, type HistoryEntry, type ToolCall, type ToolResult,
} from "./agent.ts";

export type Call = Pick<ToolCall, "tool_name" | "tool_call_id"> &
  Partial<ToolCall & ToolResult>;

export type Run = HistoryEntry & {
  offset: number;
  streamed: string;
  calls: Call[];
  connection: "reading" | "reconnecting" | "disconnected" | "drained";
};

export function initialRun(entry: HistoryEntry): Run {
  return { ...entry, offset: -1, streamed: "", calls: [], connection: "reading" };
}

export function appendEvent(run: Run, offset: number, event: AgentEvent): Run {
  // Only the running worker emits events. An earlier queued status read can
  // still be in flight when its first event arrives.
  if (run.status === "queued") run = { ...run, status: "running" };
  if (event.kind === "text_delta") {
    return { ...run, offset, streamed: run.streamed + event.text };
  }

  // Keep call order when tools finish out of order. A result with no observed
  // call still carries useful evidence, but its arguments are unknown.
  const calls = run.calls.slice();
  const index = calls.findLastIndex((call) =>
    call.tool_call_id === event.tool_call_id && !("result" in call));
  if (index < 0) calls.push(event);
  else calls[index] = { ...calls[index], ...event };
  return { ...run, offset, calls };
}

function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done, { once: true });
  });
}

// Reading, reconnecting, and leaving a thread never enqueue or cancel a run.
// Poll independently so a stalled reader cannot hide a committed outcome.
export async function followRun(
  initial: Run,
  signal: AbortSignal,
  publish: (run: Run) => void,
) {
  let run = initial;
  let failures = 0;
  const update = (next: Run) => {
    run = next;
    if (!signal.aborted) publish(run);
  };

  while (!signal.aborted) {
    const reader = new AbortController();
    const current = AbortSignal.any([signal, reader.signal]);

    const poll = async () => {
      while (active(run.status) && !current.aborted) {
        try {
          const status = await api.status(run.run_id, current);
          if (current.aborted) return;
          if (status.status !== "queued" && status.status !== run.status) update({ ...run, ...status });
        } catch {
          if (current.aborted) return;
          // The independent stream can still deliver the remaining events.
        }
        await pause(active(run.status) ? 2_000 : 5_000, current);
      }
      // A completed workflow should drain promptly. Reopen a stuck stream
      // after the last complete offset, even if the socket still looks open.
      if (!current.aborted) reader.abort();
    };

    // FastAPI sends keepalive comments even when the model is quiet.
    let timeout = setTimeout(() => reader.abort(), 45_000);
    const heartbeat = () => {
      clearTimeout(timeout);
      timeout = setTimeout(() => reader.abort(), 45_000);
      if (run.connection === "reconnecting") update({ ...run, connection: "reading" });
    };
    try {
      if (active(run.status)) void poll();
      await readEvents(run.run_id, run.offset, current, (offset, event) => {
        failures = 0;
        update({ ...appendEvent(run, offset, event), connection: "reading" });
      }, heartbeat);
      current.throwIfAborted();
      reader.abort();
      if (signal.aborted) return;
      if (active(run.status)) {
        const status = await api.status(run.run_id, signal);
        update({ ...run, ...status });
        if (active(status.status)) throw new Error("Stream closed before the run ended.");
      }
      update({ ...run, connection: "drained" });
      return;
    } catch (error) {
      reader.abort();
      if (signal.aborted) return;
      if (++failures > 4 || (error instanceof ApiError && error.status < 500)) {
        update({ ...run, connection: "disconnected" });
        return;
      }
      update({ ...run, connection: "reconnecting" });
      await pause(500 * 2 ** (failures - 1), signal);
    } finally {
      clearTimeout(timeout);
    }
  }
}
