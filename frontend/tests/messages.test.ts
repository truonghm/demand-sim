import assert from "node:assert/strict";
import test from "node:test";
import type { ToolCallMessagePart } from "@assistant-ui/react";
import { messagesFor, type ToolDetails } from "../src/lib/messages.ts";
import { appendEvent, initialRun, type Run } from "../src/lib/runs.ts";

const start = initialRun({
  conversation_id: "chat", run_id: "r1", status: "running", output: null,
  message: "Inspect the data", tool_call_id: null, decision: null,
});

function tools(runs: Run[], pending?: ToolDetails["pending"]) {
  const content = messagesFor(runs, pending).at(-1)!.content;
  assert.ok(Array.isArray(content));
  return content.filter((part): part is ToolCallMessagePart => part.type === "tool-call");
}

const review = (id: string) => ({ tool_name: "request_review", tool_call_id: id, arguments: {} });

test("tools keep invocation order, nested calls and missing results", () => {
  const parent = { tool_name: "run_code", tool_call_id: "code" };
  const other = { tool_name: "other", tool_call_id: "other" };
  let run = appendEvent(start, 0, { kind: "tool_call", ...parent, arguments: { code: "inspect()" } });
  run = appendEvent(run, 1, { kind: "tool_call", ...other, arguments: {} });
  run = appendEvent(run, 2, { kind: "tool_result", ...other, result: "done" });
  run = appendEvent(run, 3, {
    kind: "tool_result", ...parent, outcome: "success", result: "summary",
    nested_calls: [
      { tool_name: "inspect", tool_call_id: "m1", arguments: {}, result: { rows: [1] } },
      { tool_name: "inspect", tool_call_id: "m2", arguments: {} },
    ],
  });
  const parts = tools([run]);
  assert.deepEqual(parts.map((part) => part.toolCallId), ["code", "m1", "m2", "other"]);
  assert.equal(parts[1]?.parentId, "code");
  assert.deepEqual(parts[1]?.result, { rows: [1] });
  assert.equal(parts[2]?.result, undefined);
  assert.equal(parts[3]?.result, "done");
});

test("only the latest pending review is actionable and resumption keeps one call per ID", () => {
  const technical = review("technical");
  const meaning = review("meaning");
  const request: Run = { ...start, status: "awaiting_approval", calls: [technical] };
  const approved: Run = {
    ...request, run_id: "r2", message: null, tool_call_id: "technical", decision: "approve",
    calls: [{ ...technical, result: "accepted", outcome: "success" }, meaning],
  };
  const pending = { run_id: "r2", tool_call_id: "meaning", arguments: { scope: "meaning" } };
  const parts = tools([request, approved], pending);
  assert.equal(parts.length, 2);
  assert.equal(parts[0]?.approval?.approved, true);
  assert.equal(parts[0]?.result, "accepted");
  assert.equal(parts[1]?.approval?.id, "r2");
  const rejected: Run = {
    ...approved, run_id: "r3", tool_call_id: "meaning", decision: "reject",
    calls: [{ ...meaning, result: "denied", outcome: "denied" }], status: "succeeded", output: "Stopped",
  };
  const history = [request, approved, rejected];
  assert.deepEqual(messagesFor(history).map((message) => message.role), ["user", "assistant"]);
  assert.equal(tools(history)[1]?.approval?.approved, false);
  assert.equal(tools(history)[1]?.result, "denied");
  assert.equal((tools(history, pending)[1]?.artifact as ToolDetails).pending, undefined);
});

test("a completed reply uses the saved output after recovery", () => {
  const recovered: Run = { ...start, streamed: "abcabc", output: "abc", status: "succeeded" };
  const messages = messagesFor([recovered]);
  assert.deepEqual(messages[1]?.content, [{ type: "text", text: "abc" }]);
});

test("an interrupted reply stays visible as incomplete when the user continues", () => {
  for (const status of ["cancelled", "failed"] as const) {
    const partial: Run = { ...start, status, streamed: "part" };
    const messages = messagesFor([partial, { ...start, run_id: "r2", message: "Continue" }]);
    assert.equal(messages.length, 4);
    assert.equal(messages[1]?.status?.type, "incomplete");
    assert.equal(messages[1]?.metadata?.custom?.partial, true);
    assert.equal(messages[2]?.content, "Continue");
  }
});
