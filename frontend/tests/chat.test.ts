import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { api, ApiError, type HistoryEntry, type RunRef, type Submission } from "../src/lib/agent.ts";
import { Chat } from "../src/lib/chat.ts";

const previous: HistoryEntry = {
  conversation_id: "chat", run_id: "r1", message: "Inspect",
  status: "succeeded", output: "Saved", decision: null, tool_call_id: null,
};
const next = { conversation_id: "chat", run_id: "r2" };

function setup(t: TestContext, entry = previous, hasReviewer = false) {
  Object.defineProperty(globalThis, "window", { configurable: true, value: { location: { hash: "#chat" } } });
  t.after(() => Reflect.deleteProperty(globalThis, "window"));
  t.mock.method(api, "list", async () => []);
  t.mock.method(api, "config", async () => ({ scripted: false, versions: {}, hasReviewer }));
  t.mock.method(api, "history", async () => [entry]);
  t.mock.method(api, "status", async () => ({ ...next, status: "succeeded", output: "Answer" }));
  t.mock.method(api, "pending", async () => ({
    run_id: "r1", tool_call_id: "call", arguments: { preview_id: "preview", scope: "technical" },
  }));
  return new Chat();
}

function events(body = "") {
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

function until(chat: Chat, ready: (state: ReturnType<Chat["snapshot"]>) => boolean) {
  if (ready(chat.snapshot())) return Promise.resolve();
  return new Promise<void>((resolve) => {
    const unsubscribe = chat.subscribe(() => {
      if (ready(chat.snapshot())) {
        unsubscribe();
        resolve();
      }
    });
  });
}

test("a follow-up preserves history that arrives while the POST is in flight", async (t) => {
  const chat = setup(t);
  const replay = Promise.withResolvers<Response>();
  const accepted = Promise.withResolvers<RunRef>();
  t.mock.method(globalThis, "fetch", async (url: string) => url.includes("/r1/") ? replay.promise : events());
  t.mock.method(api, "submit", () => accepted.promise);
  await chat.reload();
  const sending = chat.send("Next");
  assert.ok(chat.snapshot().sending);
  replay.resolve(events('id: 0\nevent: tool_call\ndata: {"kind":"tool_call","tool_call_id":"t","tool_name":"inspect","arguments":{}}\n\n'));
  await until(chat, (state) => state.runs[0]?.connection === "drained");
  accepted.resolve(next);
  await sending;
  await until(chat, (state) => state.runs[1]?.connection === "drained");
  assert.equal(chat.snapshot().runs[0]?.calls[0]?.tool_name, "inspect");
  assert.equal(chat.snapshot().runs[1]?.output, "Answer");
});

const review: HistoryEntry = { ...previous, status: "awaiting_approval", output: null };

test("a pending preview blocks follow-ups, missing reviewers and stale approvals", async (t) => {
  const chat = setup(t, review);
  t.mock.method(globalThis, "fetch", async () => events());
  const submit = t.mock.method(api, "submit", async () => next);
  await chat.reload();
  await until(chat, (state) => Boolean(state.pending));
  await chat.send("Continue");
  await assert.rejects(chat.review("old", true), /no longer/);
  await assert.rejects(chat.review("r1", true), /Reviewer required/);
  assert.equal(submit.mock.callCount(), 0);
});

test("a rejected HTTP request leaves the evidence pending and reload never resubmits it", async (t) => {
  const chat = setup(t, review, true);
  t.mock.method(globalThis, "fetch", async () => events());
  const submit = t.mock.method(api, "submit", async () => {
    throw new ApiError(409, "Review status unknown. Check the planning backend before retrying.");
  });
  await chat.reload();
  await until(chat, (state) => Boolean(state.pending));
  await assert.rejects(chat.review("r1", false), /not confirmed/);
  assert.match(chat.snapshot().problem!.message, /Review status unknown/);
  assert.equal(chat.snapshot().problem?.retry, undefined);
  assert.equal(chat.snapshot().pending?.tool_call_id, "call");
  await chat.retry();
  assert.equal(submit.mock.callCount(), 1);
});

test("an explicit retry of a lost approval response uses the same ID and no editable evidence", async (t) => {
  const chat = setup(t, review, true);
  t.mock.method(globalThis, "fetch", async () => events());
  const attempts: Submission[] = [];
  t.mock.method(api, "submit", async (_id: string, body: Submission) => {
    attempts.push(body);
    if (attempts.length === 1) throw new Error("Connection lost");
    return next;
  });
  await chat.reload();
  await until(chat, (state) => Boolean(state.pending));
  await assert.rejects(chat.review("r1", true), /not confirmed/);
  assert.equal(attempts.length, 1);
  await chat.retry();
  await until(chat, (state) => state.runs[1]?.connection === "drained");
  assert.ok(attempts[0]?.request_id);
  assert.deepEqual(attempts[0], { request_id: attempts[0].request_id, decision: "approve", tool_call_id: "call" });
  assert.deepEqual(attempts[1], attempts[0]);
  assert.equal(chat.snapshot().pending, undefined);
  assert.equal(chat.snapshot().runs[1]?.decision, "approve");
});
