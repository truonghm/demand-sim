// Text-only selection of the assistant-ui registry Thread and Composer.
import {
  ActionBarPrimitive, AuiIf, ComposerPrimitive, ErrorPrimitive, groupPartByType,
  MessagePrimitive, SuggestionPrimitive, ThreadPrimitive, useAuiState,
} from "@assistant-ui/react";
import { ArrowDownIcon, ArrowUpIcon, CheckIcon, CopyIcon, SquareIcon } from "lucide-react";
import type { ReactNode } from "react";
import { DataVersions } from "@/components/data-versions";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { DemoConfig } from "@/lib/agent";
import { MarkdownText } from "./markdown-text";
import { ToolFallback, ToolGroup } from "./tool-fallback";
import { TooltipIconButton } from "./tooltip-icon-button";

const groupBy = groupPartByType({ "tool-call": ["group-tool"] });

function UserMessage() {
  return (
    <MessagePrimitive.Root data-role="user" className="grid grid-cols-[minmax(36px,1fr)_auto] px-2">
      <div className="aui-user-message-content bg-muted text-foreground col-start-2 min-w-0 rounded-(--composer-radius) px-4 py-2 wrap-anywhere">
        <MessagePrimitive.Parts />
      </div>
    </MessagePrimitive.Root>
  );
}

function AssistantMessage() {
  const { status, partial } = useAuiState((s) => s.message.metadata.custom);
  const hasText = useAuiState((s) => s.message.content.some((part) => part.type === "text"));
  return (
    <MessagePrimitive.Root data-role="assistant" className="relative min-w-0 px-2">
      <div className="text-foreground leading-relaxed wrap-anywhere">
        <MessagePrimitive.GroupedParts groupBy={groupBy}>
          {({ part, children }) => {
            switch (part.type) {
              case "group-tool":
                return (
                  <ToolGroup count={part.indices.length} reviewing={part.counts.requiresAction > 0}>
                    {children}
                  </ToolGroup>
                );
              case "tool-call":
                return part.toolUI ?? <ToolFallback {...part} />;
              case "text":
                return <MarkdownText />;
              default:
                return null;
            }
          }}
        </MessagePrimitive.GroupedParts>
        <MessagePrimitive.Error>
          <ErrorPrimitive.Root className="text-destructive mt-2 rounded-md border p-3 text-sm">
            <ErrorPrimitive.Message />
          </ErrorPrimitive.Root>
        </MessagePrimitive.Error>
      </div>
      <div className="text-muted-foreground flex min-h-7 items-center gap-2 text-xs">
        {status === "succeeded" && <span>Completed</span>}
        {status === "cancelled" && <span>Cancelled</span>}
        {Boolean(partial) && (status === "cancelled" || status === "failed") && (
          <span>This partial reply was not saved in the agent's history.</span>
        )}
        {hasText && (
          <ActionBarPrimitive.Root hideWhenRunning autohide="not-last" className="aui-assistant-action-bar-root -ms-1 flex gap-1">
            <ActionBarPrimitive.Copy asChild>
              <TooltipIconButton tooltip="Copy" aria-label="Copy reply">
                <AuiIf condition={(s) => s.message.isCopied}><CheckIcon /></AuiIf>
                <AuiIf condition={(s) => !s.message.isCopied}><CopyIcon /></AuiIf>
              </TooltipIconButton>
            </ActionBarPrimitive.Copy>
          </ActionBarPrimitive.Root>
        )}
      </div>
    </MessagePrimitive.Root>
  );
}

function Suggestions() {
  return (
    <div className="aui-thread-welcome-suggestions flex flex-col empty:hidden">
      <ThreadPrimitive.Suggestions>
        {() => (
          <SuggestionPrimitive.Trigger send={false} asChild>
            <button type="button" className="aui-thread-welcome-suggestion hover:bg-foreground/[0.03] flex w-full items-baseline gap-2.5 rounded-md px-2 py-2 text-start text-sm">
              <span aria-hidden className="text-muted-foreground/60 font-mono text-xs">&gt;</span>
              <SuggestionPrimitive.Title className="min-w-0 flex-1 truncate" />
            </button>
          </SuggestionPrimitive.Trigger>
        )}
      </ThreadPrimitive.Suggestions>
    </div>
  );
}

function Composer({ cancelling }: { cancelling: boolean }) {
  const reviewing = useAuiState((s) => s.thread.isSendDisabled && !s.thread.isRunning);
  const scripted = useAuiState((s) => (s.thread.extras as DemoConfig | undefined)?.scripted);
  const prompt = scripted ? "Enter a JSON command or select an example..." : "Send a message...";
  return (
    <ComposerPrimitive.Root className="aui-composer-root relative flex w-full flex-col">
      <div className="border-foreground/10 focus-within:border-foreground/25 flex w-full cursor-text flex-col gap-2 rounded-(--composer-radius) border bg-(--composer-bg) p-(--composer-padding)">
        <ComposerPrimitive.Input
          placeholder={reviewing ? "A decision is required before the next message." : prompt}
          disabled={reviewing}
          aria-label="Message input"
          className="aui-composer-input caret-primary placeholder:text-muted-foreground/60 max-h-48 min-h-10 w-full resize-none bg-transparent px-2.5 py-1 text-base leading-6 outline-none"
          autoFocus
          rows={1}
          enterKeyHint="send"
          addAttachmentOnPaste={false}
        />
        <div className="aui-composer-action-wrapper flex items-center justify-between">
          <div>{!reviewing && <DataVersions />}</div>
          <AuiIf condition={(s) => !s.thread.isRunning}>
            <ComposerPrimitive.Send asChild>
              <TooltipIconButton tooltip="Send message" aria-label="Send message" type="button" variant="default" className="aui-composer-send size-7 rounded-full">
                <ArrowUpIcon className="size-4" />
              </TooltipIconButton>
            </ComposerPrimitive.Send>
          </AuiIf>
          <AuiIf condition={(s) => s.thread.isRunning}>
            <ComposerPrimitive.Cancel asChild>
              <Button type="button" size="icon" disabled={cancelling} className="aui-composer-cancel size-7 rounded-full" aria-label="Stop generating">
                <SquareIcon className="size-3.5 fill-current" />
              </Button>
            </ComposerPrimitive.Cancel>
          </AuiIf>
        </div>
      </div>
    </ComposerPrimitive.Root>
  );
}

export function Thread({ cancelling, notice }: { cancelling: boolean; notice: ReactNode }) {
  const empty = useAuiState((s) => s.thread.messages.length === 0);
  const config = useAuiState((s) => s.thread.extras as DemoConfig | undefined);
  return (
    <ThreadPrimitive.Root
      className="aui-root aui-thread-root bg-background @container flex h-full flex-col"
      style={{
        "--thread-max-width": "44rem",
        "--composer-bg": "color-mix(in oklab, var(--color-muted) 30%, transparent)",
        "--composer-radius": "1rem",
        "--composer-padding": "8px",
      } as React.CSSProperties}
    >
      <ThreadPrimitive.Viewport turnAnchor="top" className="relative flex flex-1 flex-col overflow-x-hidden overflow-y-auto scroll-smooth">
        <div className={cn("mx-auto flex w-full max-w-(--thread-max-width) flex-1 flex-col px-4 pt-4", empty && "justify-center")}>
          <AuiIf condition={(s) => s.thread.isEmpty && !s.thread.isLoading}>
            <div className="aui-thread-welcome-root mb-6 flex flex-col gap-2 px-2">
              <h1 className="text-2xl font-medium tracking-tight">How can I help you today?</h1>
              {config?.scripted && <p className="text-muted-foreground text-sm">The scripted worker accepts JSON commands. You can try an example below.</p>}
            </div>
          </AuiIf>
          <div className="mb-10 flex flex-col gap-y-6 empty:hidden">
            <ThreadPrimitive.Messages>
              {({ message }) => message.role === "user" ? <UserMessage /> : <AssistantMessage />}
            </ThreadPrimitive.Messages>
          </div>
          <ThreadPrimitive.ViewportFooter className={cn(
            "aui-thread-viewport-footer bg-background relative flex flex-col gap-3 pb-4 md:pb-6",
            !empty && "sticky bottom-0 mt-auto rounded-t-(--composer-radius)",
          )}>
            <ThreadPrimitive.ScrollToBottom asChild>
              <TooltipIconButton tooltip="Scroll to bottom" variant="outline" className="bg-background absolute -top-12 z-10 self-center rounded-full p-4 disabled:invisible">
                <ArrowDownIcon />
              </TooltipIconButton>
            </ThreadPrimitive.ScrollToBottom>
            {notice}
            <Composer cancelling={cancelling} />
            <AuiIf condition={(s) => s.composer.isEmpty && !s.thread.isSendDisabled && !s.thread.isDisabled}>
              <Suggestions />
            </AuiIf>
          </ThreadPrimitive.ViewportFooter>
        </div>
      </ThreadPrimitive.Viewport>
    </ThreadPrimitive.Root>
  );
}
