/** Independent DSH stdio MCP transport. No application or credential imports. */
import { spawn } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { StringDecoder } from 'node:string_decoder';

const VERSIONS = ['2025-06-18', '2025-03-26', '2024-11-05'];
const TASK_KEYS = new Set(['task', 'cwd', 'thread', 'timeoutMs', 'permissionMode', 'approvalPolicy',
  'fallback', 'freshOnFallback', 'signal', 'onProgress', 'requestTimeoutMs']);
const THREAD_KEYS = ['tenantId', 'userId', 'agentId', 'threadId'];
const ESSENTIAL_ENV = ['PATH', 'Path', 'PATHEXT', 'SYSTEMROOT', 'SystemRoot', 'WINDIR', 'HOME',
  'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'LANG', 'LC_ALL', 'HOMEDRIVE', 'HOMEPATH'];

export class DshMcpError extends Error {
  constructor(code) { super(code); this.name = 'DshMcpError'; this.code = code; }
}
const failure = code => new DshMcpError(code);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const comparable = value => process.platform === 'win32' ? path.normalize(value).toLowerCase() : path.normalize(value);
async function waitWithin(promise, ms) {
  let timer;
  try { return await Promise.race([promise, new Promise(resolve => { timer = setTimeout(resolve, ms); })]); }
  finally { clearTimeout(timer); }
}
const validId = value => typeof value === 'string' && value.trim().length > 0
  && value.length <= 256 && !/[\u0000-\u001f]/u.test(value);

export function minimumRequestTimeoutMs(timeoutMs, requested) {
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1000 || timeoutMs > 86400000
      || (requested !== undefined && (!Number.isSafeInteger(requested) || requested < 1 || requested > 86460000))) {
    throw failure('INVALID_TIMEOUT');
  }
  return Math.max(timeoutMs + 30000, requested ?? 0);
}

function serverEnvironment(extra) {
  if (!object(extra) || Object.entries(extra).some(([key, value]) => typeof value !== 'string'
      || key.includes('=') || key.includes('\0') || value.includes('\0')) || extra.DSH_CLI_CMD) {
    throw failure('INVALID_ENVIRONMENT');
  }
  const result = {};
  for (const key of ESSENTIAL_ENV) if (process.env[key]) result[key] = process.env[key];
  for (const [key, value] of Object.entries(process.env)) {
    if ((key === 'DSH_HOME' || key === 'DSH_AGENTS_HOME' || key === 'DSH_CLI_SHIM'
         || key.startsWith('DSH_MCP_')) && value) result[key] = value;
  }
  // Explicit administrator environment only. Never import Amadeus provider keys.
  for (const [key, value] of Object.entries(extra)) {
    if (!(ESSENTIAL_ENV.includes(key) || key === 'DSH_HOME' || key === 'DSH_AGENTS_HOME'
          || key === 'DSH_CLI_SHIM' || key.startsWith('DSH_MCP_') || key.startsWith('DSH_CLIENT_TEST_'))) {
      throw failure('INVALID_ENVIRONMENT');
    }
    result[key] = value;
  }
  return result;
}

class SessionStore {
  constructor(filename) {
    this.filename = filename == null ? null : path.resolve(filename);
    this.data = { version: 1, threads: {}, sessions: {} };
    this.tail = Promise.resolve();
    this.lock = null;
    this.lockToken = randomUUID();
  }
  async open() {
    if (!this.filename) return;
    await fs.mkdir(path.dirname(this.filename), { recursive: true });
    try {
      this.lock = await fs.open(this.filename + '.lock', 'wx', 0o600);
      await this.lock.writeFile(JSON.stringify({ pid: process.pid, token: this.lockToken }));
    } catch (error) {
      if (error.code === 'EEXIST') throw failure('SESSION_STORE_LOCKED');
      if (this.lock) await this.close();
      throw failure('SESSION_STORE_UNAVAILABLE');
    }
    try {
      const info = await fs.lstat(this.filename);
      if (!info.isFile() || info.isSymbolicLink() || info.size > 8 * 1024 * 1024) throw failure('SESSION_STORE_INVALID');
      const data = JSON.parse(await fs.readFile(this.filename, 'utf8'));
      if (!object(data) || data.version !== 1 || !object(data.threads) || !object(data.sessions)
          || Object.keys(data.threads).length > 10000 || Object.keys(data.sessions).length > 50000) {
        throw failure('SESSION_STORE_INVALID');
      }
      for (const [key, entry] of Object.entries(data.threads)) {
        if (!object(entry) || !object(entry.owner) || THREAD_KEYS.some(name => !validId(entry.owner[name]))
            || !validId(entry.sessionId) || typeof entry.cwd !== 'string' || !path.isAbsolute(entry.cwd)
            || typeof entry.namespace !== 'string' || !/^[a-f0-9]{64}$/u.test(entry.namespace)
            || key !== digest([entry.namespace, entry.owner, comparable(entry.cwd)])) throw failure('SESSION_STORE_INVALID');
        const session = data.sessions[digest([entry.namespace, entry.sessionId])];
        if (!object(session) || session.key !== key || comparable(session.cwd) !== comparable(entry.cwd)
            || digest(session.owner) !== digest(entry.owner)) throw failure('SESSION_STORE_INVALID');
      }
      this.data = data;
    } catch (error) {
      if (error.code !== 'ENOENT') {
        await this.close();
        throw error instanceof DshMcpError ? error : failure('SESSION_STORE_INVALID');
      }
    }
  }
  lookup(context) {
    for (const entry of Object.values(this.data.threads)) {
      if (digest([entry.namespace, entry.owner]) === context.threadKey && comparable(entry.cwd) !== comparable(context.cwd)) {
        throw failure('SESSION_CWD_MISMATCH');
      }
    }
    return this.data.threads[context.key]?.sessionId;
  }
  remember(context, sessionId) {
    if (!validId(sessionId)) throw failure('INVALID_SESSION_ID');
    this.lookup(context);
    const sessionKey = digest([context.namespace, sessionId]);
    const existing = this.data.sessions[sessionKey];
    if (existing && existing.key !== context.key) {
      throw failure(comparable(existing.cwd) !== comparable(context.cwd) ? 'SESSION_CWD_MISMATCH' : 'SESSION_SCOPE_MISMATCH');
    }
    const entry = { namespace: context.namespace, owner: context.owner, cwd: context.cwd, sessionId, updatedAt: new Date().toISOString() };
    this.data.threads[context.key] = entry;
    this.data.sessions[sessionKey] = { key: context.key, owner: context.owner, cwd: context.cwd };
    const serialized = JSON.stringify(this.data);
    if (Buffer.byteLength(serialized) > 8 * 1024 * 1024) throw failure('SESSION_STORE_LIMIT');
    if (this.filename) {
      this.tail = this.tail.then(async () => {
        const temporary = this.filename + '.' + randomUUID() + '.tmp';
        try {
          const handle = await fs.open(temporary, 'wx', 0o600);
          try { await handle.writeFile(serialized, 'utf8'); await handle.sync(); } finally { await handle.close(); }
          await fs.rename(temporary, this.filename);
        } catch {
          await fs.unlink(temporary).catch(() => {});
          throw failure('SESSION_STORE_WRITE_FAILED');
        }
      });
      // The request awaits flush(); avoid an unhandled rejection while still running.
      this.tail.catch(() => {});
    }
  }
  async flush() { await this.tail; }
  async close() {
    await this.tail.catch(() => {});
    if (this.lock) {
      await this.lock.close().catch(() => {});
      this.lock = null;
      try {
        const value = JSON.parse(await fs.readFile(this.filename + '.lock', 'utf8'));
        if (value.token === this.lockToken) await fs.unlink(this.filename + '.lock');
      } catch { /* never remove another owner's lock */ }
    }
  }
}

/** One long-lived server. Progress is internal data, never automatically logged. */
export class DshMcpClient {
  constructor({ serverPath, command = process.execPath, serverArgs = [], serverCwd = process.cwd(), env = {},
    sessionStorePath = null, initializeTimeoutMs = 15000, closeTimeoutMs = 10000,
    cancelGraceMs = 30000, maxFrameBytes = 32 * 1024 * 1024, progressChannel = 'progress', launcherIdentity = null } = {}) {
    if (typeof serverPath !== 'string' || !serverPath || typeof command !== 'string' || !command
        || !Array.isArray(serverArgs) || serverArgs.some(value => typeof value !== 'string' || value.includes('\0'))
        || typeof serverCwd !== 'string' || !path.isAbsolute(serverCwd)
        || !['progress', 'logging'].includes(progressChannel)
        || (launcherIdentity !== null && (typeof launcherIdentity !== 'string' || !launcherIdentity.trim()
          || launcherIdentity.length > 1024 || /[\u0000-\u001f]/u.test(launcherIdentity)))
        || !Number.isInteger(maxFrameBytes) || maxFrameBytes < 1024 || maxFrameBytes > 64 * 1024 * 1024
        || [initializeTimeoutMs, closeTimeoutMs, cancelGraceMs].some(value => !Number.isInteger(value) || value < 100 || value > 60000)) {
      throw failure('INVALID_CONFIGURATION');
    }
    this.serverPath = path.resolve(serverPath);
    this.command = command;
    this.serverArgs = [...serverArgs];
    this.serverCwd = serverCwd;
    this.environment = serverEnvironment(env);
    const dshHome = this.environment.DSH_HOME || path.join(this.environment.USERPROFILE || this.environment.HOME || os.homedir(), '.dsh');
    this.namespace = digest({ server: comparable(this.serverPath), command, serverArgs,
      profile: this.environment.DSH_MCP_PROFILE || 'headless', home: comparable(path.resolve(dshHome)),
      launcher: launcherIdentity ?? (this.environment.DSH_CLI_SHIM || null),
      fallbackPatch: this.environment.DSH_MCP_FALLBACK_PATCH || null });
    this.sessionStorePath = sessionStorePath;
    this.initializeTimeoutMs = initializeTimeoutMs;
    this.closeTimeoutMs = closeTimeoutMs;
    this.cancelGraceMs = cancelGraceMs;
    this.maxFrameBytes = maxFrameBytes;
    this.progressChannel = progressChannel;
    this.state = 'new';
    this._nextId = 1;
    this._pending = new Map();
    this._locks = new Map();
    this._tasks = new Set();
    this._child = null;
    this._store = null;
    this._startPromise = null;
    this._failureCleanup = Promise.resolve();
  }
  get serverPid() { return this._child?.pid ?? null; }
  get pid() { return this.serverPid; }
  async start() {
    if (this.state === 'closed' || this.state === 'closing') throw failure('CLIENT_CLOSED');
    if (this.state === 'ready') return this.serverInfo;
    if (this._startPromise) return this._startPromise;
    this._startPromise = this._start();
    try { return await this._startPromise; } finally { this._startPromise = null; }
  }
  async _start() {
    await this._failureCleanup;
    if (['closing', 'closed'].includes(this.state)) throw failure('CLIENT_CLOSED');
    this.state = 'starting';
    const store = this._store ?? new SessionStore(this.sessionStorePath);
    try { await store.open(); } catch (error) { this.state = 'failed'; throw error; }
    this._store = store;
    if (['closing', 'closed'].includes(this.state)) { await store.close(); throw failure('CLIENT_CLOSED'); }
    let child;
    try {
      child = spawn(this.command, [this.serverPath, ...this.serverArgs], {
        cwd: this.serverCwd, env: this.environment, shell: false, windowsHide: true,
        detached: process.platform !== 'win32', stdio: ['pipe', 'pipe', 'pipe'],
      });
    } catch {
      this.state = 'failed'; await store.close(); throw failure('SERVER_START_FAILED');
    }
    this._child = child;
    this._closedPromise = new Promise(resolve => { this._resolveClosed = resolve; });
    const decoder = new StringDecoder('utf8');
    let buffer = '', bufferedBytes = 0;
    child.stdout.on('data', chunk => {
      if (this._child !== child) return;
      bufferedBytes += chunk.length;
      buffer += decoder.write(chunk);
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        const bytes = Buffer.byteLength(line, 'utf8') + 1;
        bufferedBytes -= bytes;
        if (bytes > this.maxFrameBytes) { this._fail('FRAME_LIMIT'); return; }
        if (line.trim()) {
          try { this._frame(JSON.parse(line)); } catch { this._fail('PROTOCOL_ERROR'); return; }
        }
      }
      if (bufferedBytes > this.maxFrameBytes) this._fail('FRAME_LIMIT');
    });
    // Drain only; server stderr can contain provider reasoning or private paths.
    child.stderr.on('data', () => {});
    child.stdin.on('error', () => this._fail('SERVER_DISCONNECTED'));
    child.on('error', () => this._fail('SERVER_START_FAILED'));
    child.on('close', () => {
      if (this._child !== child) return;
      const unexpected = !['closing', 'closed'].includes(this.state);
      this._rejectPending(unexpected ? 'SERVER_EXITED' : 'CLIENT_CLOSED');
      this.state = unexpected ? 'failed' : this.state;
      this._child = null;
      this._failureCleanup = store.close();
      this._resolveClosed?.();
    });
    try {
      const info = await this._rpc('initialize', {
        protocolVersion: VERSIONS[0], capabilities: {}, clientInfo: { name: 'amadeus-dsh-mcp-client', version: '0.1.0' },
      }, { timeoutMs: this.initializeTimeoutMs });
      if (['closing', 'closed'].includes(this.state)) throw failure('CLIENT_CLOSED');
      if (!object(info) || !VERSIONS.includes(info.protocolVersion) || !object(info.serverInfo)) throw failure('PROTOCOL_ERROR');
      await this._notify('notifications/initialized');
      if (['closing', 'closed'].includes(this.state)) throw failure('CLIENT_CLOSED');
      this.serverInfo = info;
      this.state = 'ready';
      return info;
    } catch (error) {
      await this._killServer();
      await store.close();
      if (!['closing', 'closed'].includes(this.state)) this.state = 'failed';
      throw error instanceof DshMcpError ? error : failure('SERVER_START_FAILED');
    }
  }
  async listTools() {
    await this.start();
    const result = await this._rpc('tools/list', {}, { timeoutMs: this.initializeTimeoutMs });
    if (!object(result) || !Array.isArray(result.tools)) throw failure('PROTOCOL_ERROR');
    return result.tools;
  }
  runTask(options) { return this._trackedTask('run_task', options); }
  runTaskJson(options) { return this._trackedTask('run_task_json', options); }
  _trackedTask(name, options) {
    const promise = this._runTask(name, options);
    this._tasks.add(promise);
    promise.then(() => this._tasks.delete(promise), () => this._tasks.delete(promise));
    return promise;
  }
  _validateTask(options) {
    if (!object(options) || Object.keys(options).some(key => !TASK_KEYS.has(key))
        || typeof options.task !== 'string' || !options.task.trim() || options.task.includes('\0')
        || Buffer.byteLength(options.task, 'utf8') > 1024 * 1024
        || typeof options.cwd !== 'string' || !path.isAbsolute(options.cwd)
        || !object(options.thread) || Object.keys(options.thread).some(key => !THREAD_KEYS.includes(key))
        || THREAD_KEYS.some(key => !validId(options.thread[key]))
        || (options.permissionMode !== undefined && !['read-only', 'workspace-write'].includes(options.permissionMode))
        || (options.approvalPolicy !== undefined && options.approvalPolicy !== 'never')
        || ['fallback', 'freshOnFallback'].some(key => options[key] !== undefined && typeof options[key] !== 'boolean')
        || (options.onProgress !== undefined && typeof options.onProgress !== 'function')
        || (options.signal !== undefined && (!(options.signal instanceof AbortSignal)))) {
      throw failure('INVALID_TASK_ARGUMENTS');
    }
    return Object.fromEntries(THREAD_KEYS.map(key => [key, options.thread[key]]));
  }
  async _context(options) {
    const owner = this._validateTask(options);
    let cwd;
    try { cwd = await fs.realpath(options.cwd); if (!(await fs.stat(cwd)).isDirectory()) throw failure('INVALID_CWD'); }
    catch { throw failure('INVALID_CWD'); }
    return { namespace: this.namespace, owner, cwd, threadKey: digest([this.namespace, owner]),
      key: digest([this.namespace, owner, comparable(cwd)]) };
  }
  async _withLock(key, action, signal, onQueuedAbort) {
    const previous = this._locks.get(key) ?? Promise.resolve();
    let resolveGate;
    const current = new Promise(resolve => { resolveGate = resolve; });
    const release = () => {
      resolveGate();
      if (this._locks.get(key) === current) this._locks.delete(key);
    };
    this._locks.set(key, current);
    const aborted = Symbol('queued-abort');
    let abort;
    try {
      await new Promise((resolve, reject) => {
        abort = () => reject(aborted);
        if (signal?.aborted) abort();
        else signal?.addEventListener('abort', abort, { once: true });
        previous.then(resolve);
      });
    } catch (error) {
      // A cancelled queue entry returns promptly, but its FIFO placeholder
      // must remain behind the current holder until that holder releases.
      previous.then(release);
      if (error === aborted) return onQueuedAbort ? onQueuedAbort() : this._cancelledResult();
      throw error;
    } finally { if (abort) signal?.removeEventListener('abort', abort); }
    try { return await action(); } finally { release(); }
  }
  _cancelledResult(sessionId) {
    return { isError: true, content: [{ type: 'text', text: 'Cancelled before dispatch.' }],
      structuredContent: { session_id: sessionId ?? null, text: '', error_code: 'CANCELLED', cancelled_before_dispatch: true } };
  }
  async _runTask(name, options) {
    const owner = this._validateTask(options);
    const threadKey = digest([this.namespace, owner]);
    const budget = options.timeoutMs ?? 900000;
    const timeoutMs = minimumRequestTimeoutMs(budget, options.requestTimeoutMs);
    const queuedAbort = () => {
      const entry = Object.values(this._store?.data.threads ?? {})
        .find(value => digest([value.namespace, value.owner]) === threadKey);
      return this._cancelledResult(entry?.sessionId);
    };
    if (options.signal?.aborted) return queuedAbort();
    // Reserve the thread FIFO slot before any asynchronous realpath/start work.
    return this._withLock('thread:' + threadKey, async () => {
      const context = await this._context(options);
      if (options.signal?.aborted) return queuedAbort();
      await this.start();
    const execute = async () => {
      if (['closed', 'closing'].includes(this.state)) throw failure('CLIENT_CLOSED');
      if (this.state !== 'ready') throw failure('SERVER_EXITED');
      const sessionId = this._store.lookup(context);
      if (options.signal?.aborted) return this._cancelledResult(sessionId);
      const call = async () => {
        if (options.signal?.aborted) return this._cancelledResult(sessionId);
        if (this.state !== 'ready') throw failure('SERVER_EXITED');
        const args = { task: options.task, cwd: context.cwd, timeout_ms: budget,
          permission_mode: options.permissionMode ?? 'workspace-write', approval_policy: 'never',
          fallback: options.fallback ?? true, fresh_on_fallback: options.freshOnFallback ?? false };
        if (sessionId) args.session_id = sessionId;
        if (name === 'run_task') { args.include_meta = false; args.include_transcript = false; }
        const token = 'dsh-run-' + randomUUID();
        const params = { name, arguments: args };
        if (this.progressChannel === 'progress') params._meta = { progressToken: token };
        const result = await this._rpc('tools/call', params, { timeoutMs, context, token,
          signal: options.signal, onProgress: options.onProgress });
        await this._store.flush();
        return result;
      };
      return sessionId ? this._withLock('session:' + sessionId, call, options.signal,
        () => this._cancelledResult(sessionId)) : call();
    };
    // Logging lacks a request id. Its explicit fallback mode serializes calls
    // globally; the default progress-token mode permits distinct threads in parallel.
      return this.progressChannel === 'logging'
        ? this._withLock('logging', execute, options.signal, queuedAbort) : execute();
    }, options.signal, queuedAbort);
  }
  async _write(message) {
    if (!this._child?.stdin.writable) throw failure('SERVER_DISCONNECTED');
    const text = JSON.stringify(message) + '\n';
    try { await new Promise((resolve, reject) => this._child.stdin.write(text, 'utf8', error => error ? reject(error) : resolve())); }
    catch { throw failure('SERVER_DISCONNECTED'); }
  }
  _notify(method, params) { return this._write({ jsonrpc: '2.0', method, ...(params === undefined ? {} : { params }) }); }
  _rpc(method, params, options) {
    if (!this._child || this._pending.size >= 256) return Promise.reject(failure('SERVER_UNAVAILABLE'));
    const id = this._nextId++;
    return new Promise((resolve, reject) => {
      const record = { id, method, ...options, resolve, reject, lastProgress: -1, cancelled: false };
      const finish = (error, result) => {
        if (!this._pending.delete(id)) return;
        clearTimeout(record.timer); clearTimeout(record.cancelTimer);
        record.signal?.removeEventListener('abort', record.abort);
        error ? reject(error) : resolve(result);
      };
      record.finish = finish;
      record.abort = () => this._cancel(record, 'Client requested cancellation.');
      record.timer = setTimeout(() => {
        if (method === 'tools/call') {
          record.deadlineExceeded = true;
          this._cancel(record, 'Client request deadline exceeded.');
        } else { finish(failure('REQUEST_TIMEOUT')); this._fail('REQUEST_TIMEOUT'); }
      }, options.timeoutMs);
      this._pending.set(id, record);
      this._write({ jsonrpc: '2.0', id, method, params }).then(() => {
        if (!this._pending.has(id)) return;
        record.sent = true;
        if (record.signal?.aborted) record.abort();
        else record.signal?.addEventListener('abort', record.abort, { once: true });
      }, () => { finish(failure('SERVER_DISCONNECTED')); this._fail('SERVER_DISCONNECTED'); });
    });
  }
  _cancel(record, reason) {
    if (record.cancelled || record.responseReceived || !this._pending.has(record.id)) return;
    record.cancelled = true;
    this._notify('notifications/cancelled', { requestId: record.id, reason }).catch(() => this._fail('SERVER_DISCONNECTED'));
    record.cancelTimer = setTimeout(() => this._fail(record.deadlineExceeded ? 'REQUEST_TIMEOUT' : 'CANCEL_ACK_TIMEOUT'), this.cancelGraceMs);
  }
  _remember(record, sessionId, cwd) {
    if (!record.context || !sessionId) return;
    if (cwd && comparable(cwd) !== comparable(record.context.cwd)) throw failure('SESSION_CWD_MISMATCH');
    this._store.remember(record.context, sessionId);
  }
  _progress(record, channel, params) {
    if (!record || record.method !== 'tools/call' || record.responseReceived) return;
    if (channel === 'progress') {
      if (!Number.isFinite(params.progress) || params.progress <= record.lastProgress) return;
      record.lastProgress = params.progress;
    }
    const message = channel === 'progress' ? params.message : params.data;
    if (typeof message !== 'string') return;
    const session = /^session ([^\s()]{1,256})(?: \(cwd (.*)\))?$/u.exec(message);
    if (session) {
      try { this._remember(record, session[1], session[2]); }
      catch (error) { record.contextError = error; this._cancel(record, 'Session boundary mismatch.'); }
    }
    if (record.onProgress) {
      try {
        const outcome = record.onProgress({ channel, progressToken: record.token,
          progress: channel === 'progress' ? params.progress : undefined, message });
        if (outcome?.then) Promise.resolve(outcome).catch(() => {});
      } catch { /* callbacks cannot compromise the transport */ }
    }
  }
  _frame(message) {
    if (!object(message) || message.jsonrpc !== '2.0') throw failure('PROTOCOL_ERROR');
    if (message.method) {
      if (message.id !== undefined) {
        this._write(message.method === 'ping' ? { jsonrpc: '2.0', id: message.id, result: {} }
          : { jsonrpc: '2.0', id: message.id, error: { code: -32601, message: 'Unsupported client method.' } }).catch(() => {});
      } else if (message.method === 'notifications/progress' && this.progressChannel === 'progress') {
        const params = message.params;
        if (!object(params)) throw failure('PROTOCOL_ERROR');
        const record = [...this._pending.values()].find(item => item.token === params.progressToken);
        this._progress(record, 'progress', params);
      } else if (message.method === 'notifications/message' && this.progressChannel === 'logging') {
        const active = [...this._pending.values()].filter(item => item.method === 'tools/call');
        if (active.length === 1 && object(message.params)) this._progress(active[0], 'logging', message.params);
      }
      return;
    }
    const record = this._pending.get(message.id);
    if (!record) return;
    record.responseReceived = true;
    if (message.error) { record.finish(failure('RPC_ERROR')); return; }
    if (!Object.hasOwn(message, 'result')) throw failure('PROTOCOL_ERROR');
    if (record.method === 'tools/call') {
      const result = message.result;
      if (!object(result) || !Array.isArray(result.content)) throw failure('PROTOCOL_ERROR');
      try { this._remember(record, result.structuredContent?.session_id); }
      catch (error) { record.finish(error); return; }
      if (record.contextError) { record.finish(record.contextError); return; }
      // Preserve the authoritative envelope, including CANCELLED with isError
      // false. A transport result alone does not prove the business task succeeded.
    }
    record.finish(null, message.result);
  }
  _rejectPending(code) { for (const record of [...this._pending.values()]) record.finish(failure(code)); }
  _fail(code) {
    if (['closed', 'closing'].includes(this.state)) return;
    this.state = 'failed';
    this._rejectPending(code);
    this._killServer().catch(() => {});
  }
  async _killServer() {
    const child = this._child;
    if (!child) return;
    if (process.platform === 'win32' && child.pid && child.exitCode === null) {
      await new Promise(resolve => {
        const killer = spawn(path.join(process.env.SYSTEMROOT || 'C:/Windows', 'System32/taskkill.exe'),
          ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, shell: false, stdio: 'ignore' });
        const timer = setTimeout(() => { killer.kill(); resolve(); }, 3000);
        killer.once('error', () => { clearTimeout(timer); resolve(); });
        killer.once('close', () => { clearTimeout(timer); resolve(); });
      });
    } else if (child.pid && process.platform !== 'win32') {
      try { process.kill(-child.pid, 'SIGKILL'); } catch { /* already gone */ }
    }
    try { child.kill('SIGKILL'); } catch { /* already gone */ }
    child.stdin.destroy(); child.stdout.destroy(); child.stderr.destroy();
    await waitWithin(this._closedPromise, 3000);
  }
  async close() {
    if (this.state === 'closed') return;
    if (this._closePromise) return this._closePromise;
    this._closePromise = this._close();
    return this._closePromise;
  }
  async _close() {
    this.state = 'closing';
    if (this._startPromise) {
      this._rejectPending('CLIENT_CLOSED');
      await waitWithin(this._startPromise.catch(() => {}), this.closeTimeoutMs);
    }
    for (const record of this._pending.values()) if (record.method === 'tools/call') this._cancel(record, 'Client is closing.');
    await waitWithin(Promise.allSettled([...this._tasks]), this.closeTimeoutMs);
    if (this._child) {
      this._child.stdin.end();
      await waitWithin(this._closedPromise, this.closeTimeoutMs);
      if (this._child) await this._killServer();
    }
    this._rejectPending('CLIENT_CLOSED');
    await this._store?.close();
    await this._failureCleanup;
    this.state = 'closed';
  }
}
