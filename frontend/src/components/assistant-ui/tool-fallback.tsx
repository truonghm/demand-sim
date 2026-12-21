import { useRef, useState, type ReactNode } from "react";
import { useAuiState, useScrollLock, type ToolCallMessagePartProps } from "@assistant-ui/react";
import { Collapsible } from "radix-ui";
import { ChevronRightIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { ToolDetails } from "@/lib/messages";
import type { DemoConfig, Pending } from "@/lib/agent";

// The registry's ghost tool group, with an always-visible pending review.
export function ToolGroup({ count, reviewing, children }: {
  count: number;
  reviewing: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const lockScroll = useScrollLock(ref, 0);
  return (
    <Collapsible.Root
      ref={ref}
      className="aui-tool-group-root w-full text-sm"
      open={open || reviewing}
      onOpenChange={(next) => { lockScroll(); setOpen(next); }}
    >
      <Collapsible.Trigger
        className="aui-tool-group-trigger group text-muted-foreground hover:text-foreground flex items-center gap-2 py-1.5 text-xs"
        disabled={reviewing}
      >
        {count} tool {count === 1 ? "call" : "calls"}
        <ChevronRightIcon className="size-3 group-data-[state=open]:rotate-90" />
      </Collapsible.Trigger>
      <Collapsible.Content className="aui-tool-group-content mb-2 flex flex-col gap-1">
        {children}
      </Collapsible.Content>
    </Collapsible.Root>
  );
}

function Value({ label, value }: { label: string; value: unknown }) {
  const content = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return (
    <div>
      <p className="text-muted-foreground mb-1 text-xs font-medium">{label}</p>
      <pre className="bg-muted/50 max-h-72 overflow-auto rounded-md p-2.5 text-xs wrap-anywhere whitespace-pre-wrap">
        {content === "" ? '""' : content}
      </pre>
    </div>
  );
}

function Review({ pending, respond }: {
  pending: Pending;
  respond: ToolCallMessagePartProps["respondToApproval"];
}) {
  const { hasReviewer } = useAuiState((s) => s.thread.extras as DemoConfig);
  const blocked = useAuiState((s) => s.thread.isDisabled);
  const [busy, setBusy] = useState(false);
  const evidence = pending.arguments;
  const requiresReviewer = "preview_id" in evidence;
  const canReview = !requiresReviewer || hasReviewer;
  const scope = evidence.scope === "technical" ? "Technical"
    : evidence.scope === "meaning" ? "Business meaning" : undefined;

  async function decide(approved: boolean) {
    setBusy(true);
    try {
      await respond({ approved });
    } catch {
      // The thread notice shows the API error and the safe retry action.
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-label="Pending approval" className="my-2 flex flex-col gap-3 rounded-lg border p-3">
      <h3 className="font-medium">
        {scope ? `${scope} approval required` : "Approval required"}
      </h3>
      <Value label="Pending tool call" value={pending.tool_call_id} />
      {requiresReviewer ? (
        <>
          <Value label="Preview ID" value={evidence.preview_id} />
          <Value label="Preview hash" value={evidence.preview_hash} />
          <Value label="Scope" value={evidence.scope} />
          <Value label="Parameters" value={evidence.parameters} />
          <Value label="Impact" value={evidence.impact} />
        </>
      ) : <Value label="Arguments" value={evidence} />}
      {canReview ? (
        <div className="flex flex-wrap items-center justify-end gap-2">
          {scope && <span className="text-muted-foreground me-auto text-xs">{scope} review</span>}
          <Button type="button" size="sm" variant="outline" disabled={blocked || busy} onClick={() => decide(false)}>
            Reject
          </Button>
          <Button type="button" size="sm" disabled={blocked || busy} onClick={() => decide(true)}>
            Approve
          </Button>
        </div>
      ) : (
        <p role="status">A reviewer must open this conversation on a server configured for this scope.</p>
      )}
    </section>
  );
}

export function ToolFallback({ artifact, parentId, respondToApproval }: ToolCallMessagePartProps) {
  const { call, pending, decision } = artifact as ToolDetails;
  const [showDetails, setShowDetails] = useState(false);
  const returned = "result" in call;
  const label = pending ? "Awaiting approval" : call.outcome ?? (returned ? "Result" : "Requested");
  const code = call.tool_name === "run_code" && call.arguments?.code;
  return (
    <div className={cn("aui-tool-fallback-root min-w-0", parentId && "ms-4 border-s ps-3")}>
      <details className="group/call" onToggle={(event) => setShowDetails(event.currentTarget.open)}>
        <summary className="aui-tool-fallback-trigger text-muted-foreground hover:text-foreground flex cursor-pointer list-none items-center gap-2 py-1.5 text-sm">
          <ChevronRightIcon className="size-3.5 shrink-0 group-open/call:rotate-90" />
          <span className="min-w-0 font-medium wrap-anywhere">{call.tool_name}</span>
          {decision && <span className="text-xs">{decision === "approve" ? "Approved" : "Rejected"}</span>}
          <span className={cn("ms-auto shrink-0 text-xs capitalize", call.outcome === "failed" && "text-destructive")}>
            {label}
          </span>
        </summary>
        {showDetails && <div className="mb-2 flex flex-col gap-2">
          <Value label="Call ID" value={call.tool_call_id} />
          {call.arguments !== undefined && (
            typeof code === "string" && Object.keys(call.arguments).length === 1
              ? <Value label="Code" value={code} />
              : <Value label="Arguments" value={call.arguments} />
          )}
          {call.args_valid === false && <p>The tool arguments failed validation.</p>}
          {returned ? <Value label="Result" value={call.result} />
            : <p className="text-muted-foreground text-xs">No result recorded.</p>}
        </div>}
      </details>
      {pending && <Review pending={pending} respond={respondToApproval} />}
    </div>
  );
}
