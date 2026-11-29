/** Private stdio bridge for the Python host. Forwards DSH events as observable data. */
import { createInterface } from 'node:readline';
import { createHash } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { DshMcpClient, DshMcpError } from './client.mjs';

const MAX_TRANSCRIPT_BYTES = 384_000;
const MAX_TRANSCRIPT_ITEM = 12_000;
const TRANSCRIPT_KINDS = new Set(['thinking', 'text', 'tool_call', 'tool_result', 'tool_error',
  'status', 'error', 'event']);

/**
 * Convert one DSH progress notification into a display event. Session lines
 * carry native identity and are never forwarded; unknown lines stay hidden so
 * the bridge cannot become a raw log fan-out.
 */
export function progressEvent(message) {
  if (typeof message !== 'string') return null;
  const text = message.trim();
  if (!text) return null;
  const body = tag => text.slice(tag.length).trim();
  if (text.startsWith('🧠 ')) return { kind: 'thinking', text: body('🧠 ') };
  if (text.startsWith('🔧 ')) return { kind: 'tool_call', text: body('🔧 ') };
  if (text.startsWith('✔ ')) return { kind: 'tool_result', text: body('✔ ') };
  if (text.startsWith('✖ ')) return { kind: 'tool_error', text: body('✖ ') };
  if (text.startsWith('💬 ')) return { kind: 'text', text: body('💬 ') };
  if (text.startsWith('⚠ ')) return { kind: 'error', text: body('⚠ ') };
  if (text.startsWith('primary (') || text.startsWith('fallback (')
      || text.startsWith('primary unavailable (')) return { kind: 'status', text };
  if (/^(?:turn|step) \d+ (?:started|done|completed|ended)/u.test(text)
      || text.startsWith('final:')) return { kind: 'status', text };
  return null;
}

function printable(value) {
  if (typeof value === 'string') return value;
  if (value === undefined || value === null) return '';
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
}

function clipItem(text) {
  const value = String(text ?? '');
  return value.length > MAX_TRANSCRIPT_ITEM
    ? value.slice(0, MAX_TRANSCRIPT_ITEM) + '\n…（单条输出过长，已截断）' : value;
}

/**
 * Turn the raw `run_task_json` NDJSON stream into display entries. The full
 * reasoning text, tool arguments and tool results are preserved; only the
 * session-identity event is dropped and the total size is capped.
 */
export function eventStreamTranscript(raw) {
  const events = [];
  for (const line of String(raw ?? '').split('\n')) {
    const value = line.trim();
    if (!value) continue;
    let event;
    try { event = JSON.parse(value); } catch { continue; }
    if (event && typeof event === 'object' && !Array.isArray(event)) events.push(event);
  }
  const tools = new Map();
  const entries = [];
  let finalText = '';
  let bytes = 0;
  let truncated = false;
  const push = (kind, text, tool) => {
    if (!TRANSCRIPT_KINDS.has(kind) || typeof text !== 'string') return;
    const clipped = clipItem(text);
    if (!clipped.trim()) return;
    const size = Buffer.byteLength(clipped, 'utf8') + 48;
    if (bytes + size > MAX_TRANSCRIPT_BYTES) { truncated = true; return; }
    bytes += size;
    entries.push(tool ? { kind, tool, text: clipped } : { kind, text: clipped });
  };
  for (const event of events) {
    switch (event.type) {
      case 'session':
        break;
      case 'status': {
        if (event.phase === 'turn_start') push('status', `turn ${event.turn ?? '?'} started`);
        else if (event.phase === 'step_start') push('status', `step ${event.step ?? '?'} started`);
        else if (event.phase === 'step_end') {
          const usage = event.usage ?? {};
          push('status', `step ${event.step ?? '?'} done (in ${usage.inputTokens ?? '?'} / out ${usage.outputTokens ?? '?'} tokens)`);
        } else if (event.phase === 'turn_end') {
          const kind = event.reason?.kind;
          push('status', kind ? `turn ended: ${kind}` : 'turn ended');
        }
        break;
      }
      case 'thinking':
        push('thinking', printable(event.text));
        break;
      case 'text':
        push('text', printable(event.text));
        break;
      case 'tool_call': {
        const tool = String(event.tool ?? 'tool');
        if (event.callId !== undefined) tools.set(event.callId, tool);
        push('tool_call', printable(event.input), tool);
        break;
      }
      case 'tool_result': {
        const tool = tools.get(event.callId) ?? String(event.tool ?? 'tool');
        const failed = event.status === 'error' || event.error !== undefined;
        push(failed ? 'tool_error' : 'tool_result', printable(event.result ?? event.error), tool);
        break;
      }
      case 'turn_end':
        push('status', `turn ${event.turn ?? '?'} ended`);
        break;
      case 'error':
        push('error', printable(event.message ?? event.error));
        break;
      case 'truncated':
        push('event', '（DSH 事件流超过服务端上限，后续记录被截断）');
        break;
      case 'final':
        if (typeof event.text === 'string') finalText = event.text;
        break;
      default:
        push('event', printable(event));
    }
  }
  if (truncated) entries.push({ kind: 'event', text: '（事件记录超过显示上限，后续内容已省略）' });
  return { text: finalText, transcript: entries, eventCount: events.length };
}

export async function serve(input = process.stdin, output = process.stdout) {
  let client = null, initializing = null, stopping = null;
  const runs = new Map();
  let outputOpen = true;
  const send = value => { if (outputOpen) output.write(JSON.stringify(value) + '\n'); };
  const error = (id, code) => send({ id, error: { code } });
  const shutdown = () => {
    if (!stopping) stopping = (async () => {
      if (initializing) await initializing.catch(() => {});
      if (client) await client.close();
    })();
    return stopping;
  };
  const onOutputError = () => { outputOpen = false; void shutdown(); input.destroy(); };
  output.on('error', onOutputError);
  async function dispatch(message) {
    const { id, method, params = {} } = message;
    if (typeof id !== 'string' || id.length > 128 || typeof method !== 'string') return;
    try {
      if (method === 'initialize') {
        if (client || initializing || stopping) throw new DshMcpError('ALREADY_INITIALIZED');
        initializing = (async () => {
          const { launcher, ...configuration } = params;
          if (launcher) {
            const { createLauncher } = await import('./launcher.mjs');
            const shimPath = await createLauncher(launcher);
            configuration.env = { ...configuration.env, DSH_CLI_SHIM: shimPath };
            // The owned shim directory changes per connection. Session identity
            // follows its trusted native target, never that temporary location.
            configuration.launcherIdentity = createHash('sha256').update(JSON.stringify({
              command: launcher.targetCommand, args: launcher.targetArgs ?? [], adapter: 'amadeus-boundary-v1',
            })).digest('hex');
          }
          client = new DshMcpClient(configuration);
          const initialized = await client.start();
          const tools = await client.listTools();
          if (initialized.serverInfo.name !== 'dsh-headless'
              || tools.length !== 2 || !['run_task', 'run_task_json'].every(name => tools.some(tool => tool.name === name))) {
            throw new DshMcpError('UNEXPECTED_SERVER');
          }
          return { protocolVersion: initialized.protocolVersion, serverInfo: initialized.serverInfo,
            tools: tools.map(tool => tool.name) };
        })();
        send({ id, result: await initializing });
      } else if (method === 'cancel') {
        runs.get(params.requestId)?.abort();
        send({ id, result: { accepted: runs.has(params.requestId) } });
      } else if (method === 'run_task') {
        if (!client || stopping) throw new DshMcpError('NOT_INITIALIZED');
        await initializing;
        if (runs.has(id)) throw new DshMcpError('DUPLICATE_REQUEST');
        const controller = new AbortController();
        runs.set(id, controller);
        try {
          const { tool, ...task } = params;
          const eventStream = tool === 'run_task_json';
          const options = { ...task, signal: controller.signal,
            onProgress(progress) {
              const event = progressEvent(progress.message);
              if (event) send({ id, event: { type: 'tool', status: 'running', ...event } });
            } };
          const result = eventStream ? await client.runTaskJson(options) : await client.runTask(options);
          // A failed call can contain private provider stderr in its envelope.
          // Only the authoritative fields required by the host cross this pipe.
          const structured = result.structuredContent ?? {};
          const keys = ['text', 'session_id', 'exit_code', 'route', 'fallback_used', 'fallback_reason',
            'duration_ms', 'timed_out', 'event_count', 'error_code', 'cancelled_before_dispatch'];
          const fields = Object.fromEntries(keys.filter(key => Object.hasOwn(structured, key)).map(key => [key, structured[key]]));
          if (eventStream) {
            const content = Array.isArray(result.content)
              ? result.content.filter(part => part && part.type === 'text' && typeof part.text === 'string')
                .map(part => part.text).join('\n') : '';
            const parsed = eventStreamTranscript(content);
            // The host only consumes the leading answer window; cap it here so
            // one enormous final message cannot starve the transcript frame.
            if (parsed.text) fields.text = parsed.text.slice(0, 16000);
            fields.transcript = parsed.transcript;
            if (typeof fields.event_count !== 'number') fields.event_count = parsed.eventCount;
          }
          send({ id, result: { isError: result.isError === true, structuredContent: fields } });
        } finally { runs.delete(id); }
      } else if (method === 'close') {
        await shutdown();
        send({ id, result: { closed: true } });
      } else throw new DshMcpError('UNKNOWN_METHOD');
    } catch (exc) {
      error(id, exc instanceof DshMcpError ? exc.code : 'BRIDGE_ERROR');
    }
  }
  const lines = createInterface({ input, crlfDelay: Infinity });
  for await (const line of lines) {
    if (Buffer.byteLength(line) > 2 * 1024 * 1024) { await shutdown(); break; }
    let message;
    try { message = JSON.parse(line); } catch { await shutdown(); break; }
    if (!message || typeof message !== 'object' || Array.isArray(message)) { await shutdown(); break; }
    // Dispatch independently: a cancellation must not queue behind its task.
    void dispatch(message);
  }
  await shutdown();
  output.removeListener('error', onOutputError);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  serve().catch(() => { process.exitCode = 1; });
}
