import type { MessageStatus, ThreadMessageLike, ToolCallMessagePart } from "@assistant-ui/react";
import { active, type Decision, type Pending } from "./agent.ts";
import type { Call, Run } from "./runs.ts";

export type ToolDetails = {
  call: Call;
  pending?: Pending;
  decision?: Decision;
};

function toolPart(details: ToolDetails, parentId?: string): ToolCallMessagePart {
  const { call, pending, decision } = details;
  return {
    type: "tool-call",
    toolCallId: call.tool_call_id,
    toolName: call.tool_name,
    args: call.arguments as ToolCallMessagePart["args"] ?? {},
    argsText: JSON.stringify(call.arguments, null, 2) ?? "",
    result: call.result,
    isError: call.outcome === "failed",
    artifact: details,
    parentId,
    providerExecuted: true,
    ...(pending && { approval: { id: pending.run_id } }),
    ...(decision && { approval: { id: call.tool_call_id, approved: decision === "approve" } }),
  };
}

function messageStatus(run: Run): MessageStatus {
  if (active(run.status)) return { type: "running" };
  if (run.status === "awaiting_approval") return { type: "requires-action", reason: "tool-calls" };
  if (run.status === "cancelled") return { type: "incomplete", reason: "cancelled" };
  if (run.status === "failed") {
    return {
      type: "incomplete",
      reason: "error",
      error: "The run failed. You can continue from the last saved turn.",
    };
  }
  return { type: "complete", reason: "stop" };
}

// A decision starts a new DBOS run. Its first call can be the original
// deferred call again, with the same ID. Keep its result on that request.
function assistantMessage(turn: Run[], pending?: Pending): ThreadMessageLike {
  const last = turn[turn.length - 1]!;
  const tools: ToolDetails[] = [];
  const texts: string[] = [];
  for (const run of turn) {
    const reviewed = run.tool_call_id
      ? tools.findLast(({ call }) => call.tool_call_id === run.tool_call_id)
      : undefined;
    if (reviewed && run.decision) reviewed.decision = run.decision;
    for (const call of run.calls) {
      if (reviewed && call.tool_call_id === run.tool_call_id) {
        reviewed.call = { ...reviewed.call, ...call };
      } else {
        tools.push({
          call,
          ...(run.decision && call.tool_call_id === run.tool_call_id && { decision: run.decision }),
          ...(run === last && run.status === "awaiting_approval" && pending?.run_id === run.run_id
            && call.tool_call_id === pending.tool_call_id && { pending }),
        });
      }
    }
    // A recovered step can emit the same words at different offsets. Only
    // the saved output is authoritative once a run succeeds.
    const text = run.output ?? run.streamed;
    if (text) texts.push(text);
  }
  const parts = tools.flatMap((tool) => [
    toolPart(tool),
    ...(tool.call.nested_calls ?? []).map((call) => toolPart({ call }, tool.call.tool_call_id)),
  ]);
  return {
    id: turn[0]!.run_id,
    role: "assistant",
    status: messageStatus(last),
    content: [...parts, ...(texts.length ? [{ type: "text" as const, text: texts.join("\n\n") }] : [])],
    metadata: {
      runId: last.run_id,
      custom: {
        status: last.status,
        partial: last.output === null && Boolean(last.streamed),
      },
    },
  };
}

export function messagesFor(runs: Run[], pending?: Pending) {
  const messages: ThreadMessageLike[] = [];
  let turn: Run[] = [];
  for (const run of runs) {
    if (run.message !== null) {
      if (turn.length) messages.push(assistantMessage(turn));
      messages.push({ id: `user-${run.run_id}`, role: "user", content: run.message });
      turn = [];
    }
    turn.push(run);
  }
  if (turn.length) messages.push(assistantMessage(turn, pending));
  return messages;
}
