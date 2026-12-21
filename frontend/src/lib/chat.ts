import {
  active, api, ApiError,
  type DemoConfig, type Pending, type Submission, type Summary,
} from "./agent.ts";
import { followRun, initialRun, type Run } from "./runs.ts";

type Problem = {
  message: string;
  retry?: Submission;
};

type ChatState = {
  id: string;
  threads: Summary[];
  config?: DemoConfig;
  listError?: string;
  loading: boolean;
  runs: Run[];
  pending?: Pending;
  sending?: Submission;
  cancelling: boolean;
  problem?: Problem;
};

function describe(error: unknown) {
  return error instanceof ApiError ? error.message : "Could not reach the Agent API.";
}

const currentId = () => window.location.hash.slice(1);

// Only the visible conversation has readers. Closing them leaves all DBOS
// workflows running. History and pending decisions always come from the API.
export class Chat {
  private session = new AbortController();
  private listRequest = 0;
  private listeners = new Set<() => void>();
  private state: ChatState = {
    id: currentId(), threads: [], loading: true, runs: [], cancelling: false,
  };

  snapshot = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private set(changes: Partial<ChatState>) {
    this.state = { ...this.state, ...changes };
    this.listeners.forEach((listener) => listener());
  }

  start = () => {
    const restore = () => void this.open(currentId());
    const reconnect = () => {
      const { runs, sending, problem } = this.state;
      if (!sending && !problem && runs.some((run) => run.connection === "disconnected")) void this.reload();
      else void this.refresh();
    };
    // Another tab or reviewer can finish a run while this page is open.
    const refreshPending = window.setInterval(() => {
      const { id, threads } = this.state;
      if (!document.hidden && threads.some((thread) =>
        thread.status === "awaiting_approval" || (thread.conversation_id !== id && active(thread.status)))) {
        void this.refresh();
      }
    }, 8_000);
    restore();
    window.addEventListener("popstate", restore);
    window.addEventListener("online", reconnect);
    window.addEventListener("focus", this.refresh);
    return () => {
      this.session.abort();
      window.clearInterval(refreshPending);
      window.removeEventListener("popstate", restore);
      window.removeEventListener("online", reconnect);
      window.removeEventListener("focus", this.refresh);
    };
  };

  navigate = (id = "") => {
    if (this.state.sending) return;
    history.pushState(null, "", id ? `#${id}` : location.pathname);
    return this.open(id);
  };

  refresh = async () => {
    const { signal } = this.session;
    const request = ++this.listRequest;
    try {
      const threads = await api.list(signal);
      if (signal.aborted || request !== this.listRequest) return;
      this.set({ threads, listError: undefined });
      // A second reviewer or browser may have supplied the continuation.
      const { id, loading, sending, runs } = this.state;
      const latest = threads.find((thread) => thread.conversation_id === id);
      if (latest && !loading && !sending && latest.run_id !== runs.at(-1)?.run_id) {
        await this.open(id);
      }
    } catch (error) {
      if (!signal.aborted && request === this.listRequest) this.set({ listError: describe(error) });
    }
  };

  reload = () => this.open(this.state.id);

  private async open(id: string) {
    this.session.abort();
    this.session = new AbortController();
    const { signal } = this.session;
    this.set({
      id, runs: [], loading: true, pending: undefined,
      cancelling: false, sending: undefined, problem: undefined,
    });
    void this.refresh();
    try {
      const [config, entries] = await Promise.all([
        this.state.config ?? api.config(signal),
        id ? api.history(id, signal) : [],
      ]);
      if (signal.aborted) return;
      const runs = entries.map(initialRun);
      this.set({ config, runs, loading: false });
      const last = runs.at(-1);
      if (last?.status === "awaiting_approval") void this.loadPending(last);
      // Start with the current run and bound the number of history readers.
      const backlog = [...runs];
      const replay = async () => {
        while (backlog.length && !signal.aborted) await this.watch(backlog.pop()!, signal);
      };
      for (let i = 0; i < 3; i++) void replay();
    } catch (error) {
      if (!signal.aborted) this.set({ loading: false, problem: { message: describe(error) } });
    }
  }

  private async loadPending(run: Run) {
    const { signal } = this.session;
    try {
      const pending = await api.pending(run.conversation_id, signal);
      if (signal.aborted) return;
      if (pending.run_id !== run.run_id) {
        await this.reload();
        return;
      }
      this.set({ pending });
    } catch (error) {
      if (signal.aborted) return;
      this.set({ problem: { message: `Could not load the pending decision. ${describe(error)}` } });
      if (error instanceof ApiError && error.status === 404) void this.refresh();
    }
  }

  private async watch(initial: Run, signal: AbortSignal) {
    let watchingStatus = active(initial.status);
    await followRun(initial, signal, (run) => {
      const runs = this.state.runs.map((item) => item.run_id === run.run_id ? run : item);
      this.set({ runs });
      if (watchingStatus && !active(run.status)) {
        watchingStatus = false;
        this.set({ cancelling: false });
        void this.refresh();
        if (run.status === "awaiting_approval") void this.loadPending(run);
      }
    });
  }

  send = async (text: string) => {
    if (this.state.problem || !text.trim() || this.state.runs.at(-1)?.status === "awaiting_approval") return;
    await this.submit({ request_id: crypto.randomUUID(), message: text });
  };

  review = async (approvalId: string, approved: boolean) => {
    const { pending, config, runs, problem } = this.state;
    const last = runs.at(-1);
    if (problem || !pending || last?.status !== "awaiting_approval"
      || pending.run_id !== approvalId || last.run_id !== approvalId) {
      throw new Error("This approval is no longer available.");
    }
    if ("preview_id" in pending.arguments && !config?.hasReviewer) throw new Error("Reviewer required.");
    const accepted = await this.submit({
      request_id: crypto.randomUUID(),
      tool_call_id: pending.tool_call_id,
      decision: approved ? "approve" : "reject",
    });
    // assistant-ui emits an approval event when the adapter resolves.
    if (!accepted) throw new Error("The decision was not confirmed.");
  };

  private async submit(body: Submission) {
    const { signal } = this.session;
    const { runs, loading, sending } = this.state;
    if (loading || sending || active(runs.at(-1)?.status)) return;
    this.set({ sending: body, problem: undefined });
    try {
      if (!this.state.id) {
        const created = await api.create(signal);
        if (signal.aborted) return;
        history.replaceState(null, "", `#${created.conversation_id}`);
        this.set({ id: created.conversation_id });
      }
      const accepted = await api.submit(this.state.id, body, signal);
      if (signal.aborted) return;
      const run = initialRun({
        ...accepted, status: "queued", output: null,
        message: "message" in body ? body.message : null,
        tool_call_id: "tool_call_id" in body ? body.tool_call_id : null,
        decision: "decision" in body ? body.decision : null,
      });
      // History readers can publish additional events during the POST.
      this.set({ sending: undefined, pending: undefined, runs: [...this.state.runs, run] });
      void this.watch(run, signal);
      void this.refresh();
      return true;
    } catch (error) {
      if (signal.aborted) return;
      // Replay only on an explicit retry, with the exact same request and ID.
      const conflict = error instanceof ApiError && error.status < 500;
      this.set({
        sending: undefined,
        problem: { message: describe(error), retry: conflict ? undefined : body },
      });
      if (conflict) void this.refresh();
    }
  }

  retry = async () => {
    const retry = this.state.problem?.retry;
    if (retry) await this.submit(retry);
    else await this.reload();
  };

  cancel = async () => {
    const { signal } = this.session;
    const run = this.state.runs.at(-1);
    if (!run || !active(run.status) || this.state.cancelling) return;
    this.set({ cancelling: true, problem: undefined });
    try {
      // A 202 is an acknowledgement. Only a status read tells who won the
      // race between cancellation and saving a successful result.
      await api.cancel(run.run_id, signal);
      if (!signal.aborted && this.state.runs.at(-1)?.connection === "disconnected") await this.reload();
    } catch (error) {
      if (signal.aborted || !active(this.state.runs.at(-1)?.status)) return;
      this.set({ cancelling: false, problem: { message: describe(error) } });
    }
  };
}
