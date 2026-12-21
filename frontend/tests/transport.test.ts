import assert from "node:assert/strict";
import test from "node:test";
import { readEvents, type AgentEvent } from "../src/lib/agent.ts";
import { followRun, initialRun, type Run } from "../src/lib/runs.ts";

function stream(data: string) {
  const bytes = new TextEncoder().encode(data);
  return new Response(new ReadableStream({
    start(controller) {
      // Split frames, CRLF sequences and multibyte text across reads.
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
      controller.close();
    },
  }), { headers: { "Content-Type": "text/event-stream; charset=utf-8" } });
}

const frame = (id: number, event: AgentEvent) =>
  `id: ${id}\r\nevent: ${event.kind}\r\ndata: ${JSON.stringify(event)}\r\n\r\n`;

const saved = initialRun({
  conversation_id: "chat", run_id: "r1", status: "succeeded", output: "Tea",
  message: "Inspect", tool_call_id: null, decision: null,
});

test("a gap reopens the stream at the last complete frame and ignores duplicates", async (t) => {
  const paths: string[] = [];
  const first = frame(0, { kind: "text_delta", text: "Thé" });
  const second = frame(1, { kind: "text_delta", text: " vert" });
  const third = frame(2, { kind: "text_delta", text: "." });
  t.mock.method(globalThis, "fetch", async (path: string) => {
    paths.push(path);
    return stream(": heartbeat\r\n\r\n" + first + (paths.length === 1 ? "" : second) + third);
  });
  const updates: Run[] = [];
  await followRun(saved, new AbortController().signal, (run) => updates.push(run));
  assert.deepEqual(paths, ["/v1/runs/r1/events?after_offset=-1", "/v1/runs/r1/events?after_offset=0"]);
  assert.ok(updates.some((run) => run.connection === "reconnecting"));
  assert.equal(updates.at(-1)?.streamed, "Thé vert.");
  assert.equal(updates.at(-1)?.connection, "drained");
  assert.equal(updates.at(-1)?.offset, 2);
});

test("an unknown event cannot become a tool call", async (t) => {
  t.mock.method(globalThis, "fetch", async () => stream('id: 0\nevent: other\ndata: {"kind":"other"}\n\n'));
  const receive = t.mock.fn();
  await assert.rejects(readEvents("r", -1, new AbortController().signal, receive, () => {}), /Unexpected/);
  assert.equal(receive.mock.callCount(), 0);
});

test("leaving the thread detaches both readers without a cancellation request", async (t) => {
  const session = new AbortController();
  const requests: string[] = [];
  t.mock.method(globalThis, "fetch", async (path: string, options: RequestInit) => {
    requests.push(`${options.method ?? "GET"} ${path}`);
    if (path.includes("/events")) return stream(frame(0, { kind: "text_delta", text: "Hi" }));
    return Response.json({ ...saved, output: null, status: "queued" });
  });
  const updates: Run[] = [];
  await followRun({ ...saved, output: null, status: "queued" }, session.signal, (run) => {
    updates.push(run);
    session.abort();
  });
  assert.equal(updates.at(-1)?.status, "running");
  assert.deepEqual(requests.sort(), ["GET /v1/runs/r1", "GET /v1/runs/r1/events?after_offset=-1"]);
});

test("a forbidden stream stops without replaying the submission", async (t) => {
  const fetcher = t.mock.method(globalThis, "fetch", async () => new Response("", { status: 403 }));
  const updates: Run[] = [];
  await followRun(saved, new AbortController().signal, (run) => updates.push(run));
  assert.equal(fetcher.mock.callCount(), 1);
  assert.equal(updates.at(-1)?.connection, "disconnected");
  assert.equal(updates.at(-1)?.output, saved.output);
});
