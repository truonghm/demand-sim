import { useState } from "react";
import { ThreadListItemPrimitive, ThreadListPrimitive, useAuiState } from "@assistant-ui/react";
import { PlusIcon, SearchIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

// The Agent API has no rename, archive, or delete operation.
export function ThreadList({ disabled }: { disabled: boolean }) {
  const [search, setSearch] = useState("");
  const hasThreads = useAuiState((s) => s.threads.threadIds.length > 0);
  const query = search.trim().toLowerCase();
  return (
    <ThreadListPrimitive.Root className="flex min-h-0 flex-col gap-0.5">
      <ThreadListPrimitive.New asChild>
        <Button disabled={disabled} variant="ghost" className="h-8 justify-start gap-2 px-2.5 font-normal">
          <PlusIcon /> New chat
        </Button>
      </ThreadListPrimitive.New>
      {hasThreads && (
        <div className="relative px-0.5 py-1">
          <SearchIcon className="text-muted-foreground pointer-events-none absolute start-3 top-1/2 size-4 -translate-y-1/2" />
          <Input
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            aria-label="Search chats"
            placeholder="Search chats"
            className="h-8 ps-8 text-sm"
          />
        </div>
      )}
      <div className="flex flex-col gap-0.5 overflow-y-auto">
        <ThreadListPrimitive.Items>
          {({ threadListItem: item }) => {
            if (query && !item.title?.toLowerCase().includes(query)) return null;
            const status = item.custom?.status;
            return (
              <ThreadListItemPrimitive.Root
                data-slot="aui_thread-list-item"
                className="hover:bg-muted data-active:bg-muted relative flex min-h-8 items-center rounded-md"
              >
                <ThreadListItemPrimitive.Trigger
                  disabled={disabled}
                  title={item.title}
                  className="focus-visible:ring-ring/50 flex h-full min-w-0 flex-1 items-center gap-1 rounded-md px-2.5 text-start text-sm outline-none focus-visible:ring-1"
                >
                  <span className="min-w-0 flex-1 truncate">
                    <ThreadListItemPrimitive.Title fallback="New chat" />
                  </span>
                  {status === "awaiting_approval" && <span className="text-xs">Review</span>}
                  {(status === "queued" || status === "running") && (
                    <span className="text-muted-foreground text-xs capitalize">{status}</span>
                  )}
                </ThreadListItemPrimitive.Trigger>
              </ThreadListItemPrimitive.Root>
            );
          }}
        </ThreadListPrimitive.Items>
      </div>
    </ThreadListPrimitive.Root>
  );
}
