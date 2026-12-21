import { useAui, useAuiState } from "@assistant-ui/react";
import { Popover } from "radix-ui";
import { Button } from "@/components/ui/button";
import type { DemoConfig } from "@/lib/agent";

// The agent binds name: UUID pairs from the user's message. Insert references
// visibly so the planner can inspect, edit, or remove them before sending.
export function DataVersions() {
  const aui = useAui();
  const config = useAuiState((s) => s.thread.extras as DemoConfig | undefined);
  const disabled = useAuiState((s) => s.thread.isDisabled);
  if (!config || config.scripted || !Object.keys(config.versions).length) return null;
  const entries = Object.entries(config.versions);
  const add = (values: [string, string][]) => {
    const draft = aui.composer().getState().text;
    const references = values.map(([name, id]) => `${name}: ${id}`).join("\n");
    aui.composer().setText(draft ? `${draft}\n${references}` : references);
  };

  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <Button type="button" size="sm" variant="ghost" disabled={disabled} className="text-muted-foreground text-xs">
          Data versions
        </Button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          side="top"
          align="start"
          sideOffset={8}
          collisionPadding={12}
          className="bg-popover text-popover-foreground z-20 max-h-[min(24rem,65dvh)] w-80 max-w-[90vw] overflow-auto rounded-lg border p-2 text-sm shadow-md"
        >
          <p className="px-2 py-1 font-medium">Add a version to your message</p>
          {entries.map(([name, id]) => (
            <Popover.Close key={name} asChild>
              <Button type="button" variant="ghost" onClick={() => add([[name, id]])}
                className="h-auto w-full flex-col items-start gap-0 px-2 font-normal">
                {name}
                <span className="text-muted-foreground text-xs">{id}</span>
              </Button>
            </Popover.Close>
          ))}
          <Popover.Close asChild>
            <Button type="button" variant="outline" className="mt-1 w-full" onClick={() => add(entries)}>
              Add all versions
            </Button>
          </Popover.Close>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
