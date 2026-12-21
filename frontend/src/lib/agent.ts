import { EventSourceParserStream } from "eventsource-parser/stream";

export type DemoConfig = {
  versions: Record<string, string>;
  scripted: boolean;
  hasReviewer: boolean;
};

export type Status = "queued" | "running" | "awaiting_approval" | "succeeded" | "failed" | "cancelled";
export type RunRef = { conversation_id: string; run_id: string };
export type Summary = RunRef & { title: string; status: Status };
export type RunStatus = RunRef & { status: Status; output: string | null };
export type Decision = "approve" | "reject";
export type HistoryEntry = RunStatus & {
  message: string | null;
  tool_call_id: string | null;
  decision: Decision | null;
};
export type Pending = {
  run_id: string;
  tool_call_id: string;
  arguments: Record<string, unknown>;
};

export type Submission = { request_id: string } & (
  | { message: string }
  | { tool_call_id: string; decision: Decision }
);

export type ToolCall = {
  tool_call_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  args_valid?: boolean | null;
};
export type ToolResult = {
  tool_call_id: string;
  tool_name: string;
  result: unknown;
  outcome?: "success" | "failed" | "denied" | "interrupted" | "retried" | "skipped";
  nested_calls?: (ToolCall & Partial<ToolResult>)[];
};
export type AgentEvent =
  | { kind: "text_delta"; text: string }
  | ({ kind: "tool_call" } & ToolCall)
  | ({ kind: "tool_result" } & ToolResult);

export const active = (status?: Status) => status === "queued" || status === "running";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function checked(response: Response) {
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, typeof body?.detail === "string"
      ? body.detail
      : `The Agent API returned HTTP ${response.status}.`);
  }
  return response;
}

async function request<T>(path: string, signal: AbortSignal, body?: Submission | object): Promise<T> {
  const response = await fetch(path, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
    cache: "no-store",
    ...(body && {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  });
  return (await checked(response)).json();
}

const conversations = "/v1/conversations";
const conversation = (id: string) => `${conversations}/${encodeURIComponent(id)}`;
const run = (id: string) => `/v1/runs/${encodeURIComponent(id)}`;

export const api = {
  config: (signal: AbortSignal) => request<DemoConfig>("/demo-config", signal),
  list: (signal: AbortSignal) => request<Summary[]>(conversations, signal),
  create: (signal: AbortSignal) => request<{ conversation_id: string }>(conversations, signal, {}),
  history: (id: string, signal: AbortSignal) =>
    request<HistoryEntry[]>(`${conversation(id)}/runs`, signal),
  pending: (id: string, signal: AbortSignal) =>
    request<Pending>(`${conversation(id)}/pending-approval`, signal),
  submit: (id: string, body: Submission, signal: AbortSignal) =>
    request<RunRef>(`${conversation(id)}/${"message" in body ? "runs" : "decisions"}`, signal, body),
  status: (id: string, signal: AbortSignal) => request<RunStatus>(run(id), signal),
  cancel: (id: string, signal: AbortSignal) => request<RunRef>(`${run(id)}/cancel`, signal, {}),
};

// A normal EOF drains a DBOS stream. A native EventSource would reopen it forever.
export async function readEvents(
  id: string,
  after: number,
  signal: AbortSignal,
  receive: (offset: number, event: AgentEvent) => void,
  heartbeat: () => void,
) {
  const response = await checked(await fetch(`${run(id)}/events?after_offset=${after}`, {
    signal,
    cache: "no-store",
    headers: { Accept: "text/event-stream" },
  }));
  if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
    throw new Error("The Agent API did not return an event stream.");
  }

  heartbeat();
  const frames = response.body.pipeThrough(new TextDecoderStream())
    .pipeThrough(new EventSourceParserStream({ onError: "terminate", onComment: heartbeat }));
  for await (const frame of frames) {
    if (signal.aborted) return;
    heartbeat();
    if (!frame.id || !/^\d+$/.test(frame.id)) throw new Error("Invalid event offset.");
    const offset = Number(frame.id);
    if (offset <= after) continue;
    if (offset !== after + 1) throw new Error("Missing event in the run stream.");
    const event: AgentEvent = JSON.parse(frame.data);
    if (frame.event !== event.kind || !["text_delta", "tool_call", "tool_result"].includes(event.kind)) {
      throw new Error("Unexpected event type.");
    }
    receive(offset, event);
    after = offset;
  }
}
