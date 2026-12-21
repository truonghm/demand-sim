import { StrictMode, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import {
  AssistantRuntimeProvider, useExternalStoreRuntime, type ThreadMessageLike,
} from "@assistant-ui/react";
import { Dialog } from "radix-ui";
import { PanelLeftIcon, XIcon } from "lucide-react";
import { Thread } from "@/components/assistant-ui/thread";
import { ThreadList } from "@/components/assistant-ui/thread-list";
import { Button } from "@/components/ui/button";
import { Chat } from "@/lib/chat";
import { active, type DemoConfig } from "@/lib/agent";
import { messagesFor } from "@/lib/messages";
import "./styles.css";

function suggestions(demo: DemoConfig | undefined, lastMessage?: string | null, succeeded?: boolean) {
  if (!demo) return [];
  const product = demo.versions.dim_product;
  const allocation = demo.versions.map_distributor_allocation;
  const items: { title: string; prompt: string }[] = [];
  if (demo.scripted) {
    const command = (scenario: string, fields = {}) =>
      JSON.stringify({ scenario, token: crypto.randomUUID().replaceAll("-", ""), ...fields });
    let scenario: string | undefined;
    if (lastMessage && succeeded) {
      try {
        scenario = JSON.parse(lastMessage)?.scenario;
      } catch {
        // The conversation can contain messages from a live worker.
      }
    }
    if (scenario === "inspect") {
      items.push({ title: "Recall the inspected product", prompt: command("recall_inspection") });
    } else if (scenario === "remember" || scenario === "approval") {
      items.push({ title: "Request approval for a demo action", prompt: command("approval") });
    } else if (product) {
      items.push({
        title: "Inspect SKU-001 in the product table",
        prompt: command("inspect", { version_id: product, product_id: "SKU-001" }),
      });
    }
    if (scenario !== "remember") {
      items.push({ title: "Remember a value for an approval", prompt: command("remember", { value: "SKU-001" }) });
    }
  } else if (!lastMessage) {
    if (product) items.push({
      title: "Which products are in the product table?",
      prompt: `Which products are in this table?\ndim_product: ${product}`,
    });
    if (allocation) items.push({
      title: "Check the distributor shares for LOC-001 and SKU-002",
      prompt: `Check the distributor shares for LOC-001 and SKU-002.\nmap_distributor_allocation: ${allocation}`,
    });
  }
  return items;
}

function chatTitle(title: string, scripted?: boolean) {
  if (!scripted) return title;
  // The sidebar receives a truncated excerpt of the first message.
  const match = title.match(/^\{"scenario":"(\w+)","token":"([a-f0-9]{6})/);
  return match ? `${match[1].replaceAll("_", " ")} · ${match[2]}` : title;
}

type Snapshot = ReturnType<Chat["snapshot"]>;

function Notice({ state, chat }: { state: Snapshot; chat: Chat }) {
  const { problem, sending, loading, cancelling, runs, pending } = state;
  const last = runs.at(-1);
  const disconnected = runs.some((run) => run.connection === "disconnected");
  const missingCall = pending && last?.connection === "drained"
    && !last.calls.some((call) => call.tool_call_id === pending.tool_call_id);
  if (problem || disconnected || missingCall) {
    return (
      <div role="alert" className="flex items-center justify-between gap-3 rounded-md border p-3 text-sm">
        <p>{problem?.message ?? (missingCall ? "The pending call is missing from the stream."
          : "The event stream disconnected. Some events may be missing.")}</p>
        <Button type="button" size="sm" variant="outline" onClick={() => chat.retry()}>
          {problem?.retry ? "Retry submission" : problem ? "Reload chat" : "Reconnect"}
        </Button>
      </div>
    );
  }
  const status = loading ? "Loading conversation..."
    : sending ? ("message" in sending ? "Sending..." : "Submitting decision...")
    : cancelling ? "Cancelling..."
    : last?.connection === "reconnecting" ? "Reconnecting..."
    : last?.status === "queued" ? "Queued"
    : last?.status === "running" ? "Running"
    : last?.status === "awaiting_approval" ? "Awaiting approval"
    : undefined;
  return status && <p role="status" className="text-muted-foreground px-2 text-sm">{status}</p>;
}

const convertMessage = (message: ThreadMessageLike) => message;

function App() {
  const [chat] = useState(() => new Chat());
  const state = useSyncExternalStore(chat.subscribe, chat.snapshot);
  const [showChats, setShowChats] = useState(false);
  useEffect(chat.start, [chat]);
  const { id, runs, pending, threads, sending, problem, loading, config } = state;
  const last = runs.at(-1);
  const running = active(last?.status);
  const lastMessage = runs.findLast((run) => run.message !== null)?.message;
  const messages = useMemo(() => messagesFor(runs, pending), [runs, pending]);
  const options = useMemo(() => suggestions(config, lastMessage, last?.status === "succeeded"),
    [config, lastMessage, last?.run_id, last?.status]);
  const items = useMemo(() => threads.map((thread) => ({
    id: thread.conversation_id,
    remoteId: thread.conversation_id,
    title: chatTitle(thread.title, config?.scripted),
    status: "regular" as const,
    custom: { status: thread.conversation_id === id && last ? last.status : thread.status },
  })), [threads, id, last?.status, config?.scripted]);

  const switchThread = (next?: string) => {
    setShowChats(false);
    return chat.navigate(next);
  };
  const runtime = useExternalStoreRuntime({
    messages,
    convertMessage,
    isLoading: loading,
    isDisabled: loading || Boolean(sending || problem),
    isSendDisabled: last?.status === "awaiting_approval" || running,
    isRunning: running,
    activeRunId: running ? last?.run_id : undefined,
    extras: config,
    suggestions: options,
    onNew: async ({ content }) => {
      const part = content[0];
      if (part?.type === "text") await chat.send(part.text);
    },
    onCancel: chat.cancel,
    onRefetchThread: chat.reload,
    onRespondToToolApproval: ({ approvalId, approved }) => chat.review(approvalId, approved),
    adapters: {
      threadList: {
        threadId: id || "new",
        threads: items,
        onSwitchToThread: switchThread,
        onSwitchToNewThread: () => switchThread(),
      },
    },
  });

  const chats = (
    <>
      <h2 className="px-2.5 py-3 text-sm font-medium">Demand planning</h2>
      <ThreadList disabled={Boolean(sending)} />
      {state.listError && (
        <div role="alert" className="p-2 text-sm">
          <p>{state.listError}</p>
          <Button size="sm" variant="outline" onClick={chat.refresh}>Reload chats</Button>
        </div>
      )}
    </>
  );
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <div className="flex h-dvh">
        <aside aria-label="Chats" className="bg-sidebar hidden w-64 shrink-0 flex-col border-e p-2 md:flex">
          {chats}
        </aside>
        <main className="flex min-w-0 flex-1 flex-col">
          <Dialog.Root open={showChats} onOpenChange={setShowChats}>
            <Dialog.Trigger asChild>
              <Button variant="ghost" className="m-2 self-start md:hidden"><PanelLeftIcon /> Chats</Button>
            </Dialog.Trigger>
            <Dialog.Portal>
              <Dialog.Overlay className="fixed inset-0 z-20 bg-black/40" />
              <Dialog.Content aria-describedby={undefined} className="bg-sidebar fixed inset-y-0 start-0 z-30 flex w-72 max-w-full flex-col p-2">
                <Dialog.Title className="sr-only">Chats</Dialog.Title>
                <Dialog.Close asChild>
                  <Button variant="ghost" size="icon-sm" aria-label="Close chats" className="absolute end-2 top-3"><XIcon /></Button>
                </Dialog.Close>
                {chats}
              </Dialog.Content>
            </Dialog.Portal>
          </Dialog.Root>
          <div className="min-h-0 flex-1">
            <Thread cancelling={state.cancelling} notice={<Notice state={state} chat={chat} />} />
          </div>
        </main>
      </div>
    </AssistantRuntimeProvider>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><App /></StrictMode>);
