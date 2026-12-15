/**
 * Observation masking for pi worker runs.
 *
 * Long runs resend every earlier tool result (whole files, long test logs) in each request. This extension
 * replaces the content of OLD, LARGE tool results with a one-line note, in blocks of `keep` results so the
 * prompt prefix changes rarely and the self-hosted server keeps its cache. The number of most recent tool
 * results to keep intact comes from `FRONTIEREASE_PI_MASK_KEEP`; missing or invalid disables masking.
 *
 * No imports beyond what pi provides; no network, no file access.
 */

interface ContentBlock {
  type: string;
  text?: string;
  [key: string]: unknown;
}

export interface SessionMessage {
  role?: string;
  toolName?: string;
  content?: unknown;
  [key: string]: unknown;
}

interface ContextEvent {
  messages: SessionMessage[];
}

interface PiExtension {
  on(
    event: "context",
    handler: (event: ContextEvent) => Promise<{ messages: SessionMessage[] } | undefined>,
  ): void;
}

/** Tool results whose combined text is at most this many characters are never masked. */
const MIN_CHARS = 800;

function textContent(message: SessionMessage): string {
  const blocks: unknown[] = Array.isArray(message.content) ? message.content : [];
  const parts: string[] = [];
  for (const block of blocks) {
    if (
      block !== null && typeof block === "object" &&
      (block as ContentBlock).type === "text" && typeof (block as ContentBlock).text === "string"
    ) {
      parts.push((block as ContentBlock).text as string);
    }
  }
  return parts.join("\n");
}

/**
 * Mask old large tool results in place; return whether anything changed.
 *
 * With n tool results and `keep` recent ones reserved, the first m = floor(max(0, n - keep) / keep) * keep
 * results are eligible: the boundary moves only every `keep` results, so the prompt prefix changes rarely.
 */
export function maskMessages(messages: SessionMessage[], keep: number): boolean {
  const toolResults: SessionMessage[] = [];
  for (const message of messages) {
    if (message !== null && typeof message === "object" && message.role === "toolResult") {
      toolResults.push(message);
    }
  }
  const maskedCount = Math.floor(Math.max(0, toolResults.length - keep) / keep) * keep;
  let changed = false;
  for (let index = 0; index < maskedCount; index += 1) {
    const message = toolResults[index];
    const text = textContent(message);
    if (text.length > MIN_CHARS) {
      const name = typeof message.toolName === "string" && message.toolName ? message.toolName : "tool";
      message.content = [{
        type: "text",
        text: `[earlier ${name} output omitted (${text.length} chars); run the tool again if you need it]`,
      }];
      changed = true;
    }
  }
  return changed;
}

function parseKeep(raw: string | undefined): number | null {
  if (raw === undefined || !/^\d+$/.test(raw)) return null;
  const keep = Number(raw);
  return Number.isSafeInteger(keep) && keep >= 1 ? keep : null;
}

export default function (pi: PiExtension): void {
  pi.on("context", async (event: ContextEvent) => {
    const env = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
    const keep = parseKeep(env.FRONTIEREASE_PI_MASK_KEEP);
    if (keep === null) return undefined;
    return maskMessages(event.messages, keep) ? { messages: event.messages } : undefined;
  });
}
