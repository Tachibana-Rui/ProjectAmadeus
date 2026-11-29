/**
 * Trusted launch indirection for the existing DSH MCP server.
 *
 * The caller owns `directory`, the implementation module and boundary patches.
 * They must stay outside the task's writable business root and writable TEMP.
 * No task, profile, credential or conversation content is read here.
 */
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, realpath, rm, stat, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const MODES = new Set(['read-only', 'workspace-write']);
const clean = value => typeof value === 'string' && value.length > 0
  && !/[\u0000-\u001f\u007f]/u.test(value);

export class LauncherError extends Error {
  constructor(code) { super(code); this.name = 'LauncherError'; this.code = code; }
}

function requireValue(condition, code) { if (!condition) throw new LauncherError(code); }

async function existingFile(value, code) {
  requireValue(clean(value) && path.isAbsolute(value), code);
  try {
    const resolved = await realpath(value);
    requireValue((await stat(resolved)).isFile(), code);
    return resolved;
  } catch (error) {
    if (error instanceof LauncherError) throw error;
    throw new LauncherError(code);
  }
}

function shimRelative(directory, destination) {
  requireValue(path.parse(directory).root.toLowerCase() === path.parse(destination).root.toLowerCase(),
    'launcher_cross_volume_not_supported');
  const relative = path.relative(directory, destination);
  // The vendor parser reads these quoted paths without invoking the .cmd.
  // Reject batch expansion characters to keep manual execution equivalent.
  requireValue(relative && !path.isAbsolute(relative) && !/["%!\r\n]/u.test(relative), 'invalid_shim_path');
  return relative;
}

async function boundaryConfiguration({ boundaryPatch, boundaryPatches }) {
  requireValue(Boolean(boundaryPatch) !== Boolean(boundaryPatches), 'boundary_configuration_required');
  if (boundaryPatch) return { boundaryPatch: await existingFile(boundaryPatch, 'invalid_boundary_patch') };
  requireValue(boundaryPatches && typeof boundaryPatches === 'object' && !Array.isArray(boundaryPatches)
    && Object.keys(boundaryPatches).length === 2
    && [...MODES].every(mode => Object.hasOwn(boundaryPatches, mode)), 'invalid_boundary_modes');
  const patches = {};
  for (const mode of MODES) patches[mode] = await existingFile(boundaryPatches[mode], 'invalid_boundary_patch');
  return { boundaryPatches: patches };
}

function within(root, target) {
  const relative = path.relative(root, target);
  return !path.isAbsolute(relative) && relative !== '..' && !relative.startsWith('..' + path.sep);
}

async function boundaryTemplate(filename) {
  let patch;
  try { patch = JSON.parse(await readFile(filename, 'utf8')); }
  catch { throw new LauncherError('invalid_boundary_template'); }
  requireValue(Array.isArray(patch), 'invalid_boundary_template');
  const policies = patch.filter(item => item?.id === 'sandbox-policy');
  const filesystems = patch.filter(item => item?.id === 'fs-sandbox');
  requireValue(policies.length === 1 && filesystems.length === 1
    && policies[0].disabled === false && filesystems[0].disabled === false
    && policies[0].config && filesystems[0].config
    && clean(filesystems[0].config.cwd) && clean(policies[0].config.workspaceRoot)
    && path.isAbsolute(policies[0].config.workspaceRoot)
    && MODES.has(policies[0].config.mode)
    && Array.isArray(policies[0].config.additionalWritableRoots)
    && policies[0].config.additionalWritableRoots.length === 0, 'invalid_boundary_template');
  let root;
  try { root = await realpath(policies[0].config.workspaceRoot); }
  catch { throw new LauncherError('invalid_business_root'); }
  requireValue((await stat(root)).isDirectory(), 'invalid_business_root');
  return { patch, root, mode: policies[0].config.mode, filesystem: filesystems[0] };
}

async function retainTemplates(boundary, owned) {
  const entries = boundary.boundaryPatches ? Object.entries(boundary.boundaryPatches) : [['static', boundary.boundaryPatch]];
  const copies = {};
  for (const [mode, filename] of entries) {
    const template = await boundaryTemplate(filename);
    requireValue(mode === 'static' || template.mode === mode, 'boundary_mode_mismatch');
    requireValue(!within(template.root, owned), 'executor_runtime_conflict');
    const copy = path.join(owned, `boundary-${mode}.json`);
    await writeFile(copy, JSON.stringify(template.patch), { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    copies[mode] = copy;
  }
  return boundary.boundaryPatches ? { boundaryPatches: copies } : { boundaryPatch: copies.static };
}

/**
 * Create a standard %~dp0 wrapper which the vendor resolves to shell:false.
 *
 * `entryPath` is this self-contained trusted implementation module, not a task
 * entry. Its source is copied into the owned control directory so future task
 * edits to a project checkout cannot replace an already-created launcher.
 * Returns the absolute shimPath. Each connection should use a fresh owned
 * directory: existing control files are never overwritten. Cross-volume
 * relative node/module paths fail explicitly. The server environment must
 * unset DSH_CLI_CMD when assigning DSH_CLI_SHIM, because the vendor gives CMD
 * precedence over SHIM. This function does not mutate process.env.
 *
 * rebaseFilesystemCwd snapshots trusted JSON templates and changes only their
 * fs-sandbox.config.cwd per invocation. Business root/mode/provider URIs stay
 * fixed. It validates canonical cwd, uses sibling per-call control and temp
 * directories, sets only TEMP/TMP to the latter, and cleans normal calls. Forced
 * process-tree termination can leave a call directory; its owner removes the
 * whole connection directory after shutdown. Referenced provider modules must
 * also remain in host-controlled storage for the connection's lifetime.
 */
export async function createLauncher({ directory, nodeExecutable, entryPath,
  targetCommand, targetArgs = [], boundaryPatch, boundaryPatches, routePatch, rebaseFilesystemCwd = false }) {
  requireValue(process.platform === 'win32', 'windows_launcher_required');
  requireValue(clean(directory) && path.isAbsolute(directory), 'invalid_launcher_directory');
  const node = await existingFile(nodeExecutable, 'invalid_node_executable');
  const implementation = await existingFile(entryPath, 'invalid_launcher_entry');
  const command = await existingFile(targetCommand, 'invalid_target_command');
  requireValue(process.platform !== 'win32' || (path.extname(node).toLowerCase() === '.exe'
    && path.extname(command).toLowerCase() === '.exe'), 'native_executable_required');
  requireValue(/\.[cm]?js$/iu.test(implementation), 'invalid_launcher_entry');
  requireValue(Array.isArray(targetArgs) && targetArgs.every(value => clean(value)), 'invalid_target_arguments');
  requireValue(typeof rebaseFilesystemCwd === 'boolean', 'invalid_launcher_configuration');
  let boundary = await boundaryConfiguration({ boundaryPatch, boundaryPatches });
  const modelRoute = routePatch === undefined ? null : await existingFile(routePatch, 'invalid_route_patch');
  shimRelative(path.resolve(directory), node);
  shimRelative(path.resolve(directory), implementation);
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const owned = await realpath(directory);
  const nodeRelative = shimRelative(owned, node);
  shimRelative(owned, implementation);
  const bootstrap = path.join(owned, 'launcher-entry.mjs');
  const runtimePath = path.join(owned, 'launcher-runtime.mjs');
  const configPath = path.join(owned, 'launcher-config.json');
  const shimPath = path.join(owned, 'dsh-safe.cmd');
  if (rebaseFilesystemCwd) boundary = await retainTemplates(boundary, owned);
  const config = { version: 1, targetCommand: command, targetArgs: [...targetArgs], ...boundary, rebaseFilesystemCwd,
    ...(modelRoute ? { routePatch: modelRoute } : {}) };
  await writeFile(configPath, JSON.stringify(config, null, 2), { encoding: 'utf8', flag: 'wx', mode: 0o600 });
  await writeFile(runtimePath, await readFile(implementation), { flag: 'wx', mode: 0o600 });
  const entry = `import { runLauncher } from './launcher-runtime.mjs';
try {
  process.exitCode = await runLauncher(new URL('./launcher-config.json', import.meta.url), process.argv.slice(2));
} catch (error) {
  const code = typeof error?.code === 'string' && /^[a-z_]+$/.test(error.code) ? error.code : 'launcher_failed';
  process.stderr.write('[amadeus-dsh-launcher] ' + code + '\\n');
  process.exitCode = 1;
}
`;
  await writeFile(bootstrap, entry, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
  await writeFile(shimPath, `@echo off\r\n"%~dp0${nodeRelative}" "%~dp0launcher-entry.mjs" %*\r\n`,
    { encoding: 'utf8', flag: 'wx', mode: 0o600 });
  return shimPath;
}

function requestedMode(args) {
  let mode;
  for (let index = 0; index < args.length; index += 1) {
    if (args[index] === '--permission-mode') mode = args[index + 1];
    else if (args[index].startsWith('--permission-mode=')) mode = args[index].slice('--permission-mode='.length);
  }
  if (mode !== undefined) requireValue(MODES.has(mode), 'unsupported_permission_mode');
  return mode;
}

/** Global patches precede headless flags; the trusted patch is the last overlay. */
export function withBoundary(config, args) {
  requireValue(Array.isArray(args) && args.every(value => clean(value)), 'invalid_server_arguments');
  requireValue(args.at(-1) === '-' && args.slice(0, -1).every(value => value !== '-' && value !== '--'),
    'invalid_stdin_arguments');
  const mode = requestedMode(args);
  if (config.boundaryPatches) requireValue(mode !== undefined, 'permission_mode_required');
  const patch = config.boundaryPatches ? config.boundaryPatches[mode] : config.boundaryPatch;
  requireValue(clean(patch) && path.isAbsolute(patch), 'invalid_boundary_patch');
  const headless = args.findIndex(value => /^(?:--session-id|--permission-mode|--approval-policy|--add-dir|--json)(?:=|$)/u.test(value));
  const insertion = headless < 0 ? args.length - 1 : headless;
  requireValue(!args.slice(insertion).some(value => /^(?:--patch|--profile)(?:=|$)/u.test(value)),
    'invalid_server_argument_order');
  const patches = [];
  if (config.routePatch !== undefined) {
    requireValue(clean(config.routePatch) && path.isAbsolute(config.routePatch), 'invalid_route_patch');
    patches.push('--patch', config.routePatch);
  }
  patches.push('--patch', patch);
  return [...config.targetArgs, ...args.slice(0, insertion), ...patches, ...args.slice(insertion)];
}

async function perCallBoundary(owned, templatePath, args) {
  const template = await boundaryTemplate(templatePath);
  const mode = requestedMode(args);
  requireValue(mode === undefined || mode === template.mode, 'boundary_mode_mismatch');
  const cwd = await realpath(process.cwd());
  requireValue(within(template.root, cwd), 'task_cwd_outside_business_root');
  requireValue(!within(template.root, owned), 'executor_runtime_conflict');
  const folder = await mkdtemp(path.join(owned, 'call-'));
  const canonical = await realpath(folder);
  requireValue(path.dirname(canonical) === owned && path.basename(canonical).startsWith('call-'),
    'invalid_invocation_directory');
  const cleanup = async () => {
    // Only our mkdtemp child is removable; never delete a path derived from a
    // task, provider URI, cwd or template field.
    if (path.dirname(canonical) !== owned || !path.basename(canonical).startsWith('call-')) {
      throw new LauncherError('invalid_invocation_directory');
    }
    await rm(canonical, { recursive: true, force: true, maxRetries: 3, retryDelay: 50 });
  };
  try {
    const control = path.join(canonical, 'control'), temporary = path.join(canonical, 'temp');
    await mkdir(control, { mode: 0o700 }); await mkdir(temporary, { mode: 0o700 });
    template.filesystem.config.cwd = cwd;
    const patch = path.join(control, 'boundary.patch.json');
    await writeFile(patch, JSON.stringify(template.patch), { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    return { patch, temporary, cleanup };
  } catch (error) { await cleanup(); throw error; }
}

/** Internal bootstrap API; configuration is only supplied by createLauncher. */
export async function runLauncher(configUrl, args) {
  const configPath = configUrl instanceof URL ? fileURLToPath(configUrl) : configUrl;
  const config = JSON.parse(await readFile(configPath, 'utf8'));
  requireValue(config?.version === 1, 'invalid_launcher_configuration');
  const command = await existingFile(config.targetCommand, 'invalid_target_command');
  requireValue(process.platform !== 'win32' || path.extname(command).toLowerCase() === '.exe',
    'native_executable_required');
  requireValue(Array.isArray(config.targetArgs) && config.targetArgs.every(value => clean(value)),
    'invalid_target_arguments');
  requireValue(config.rebaseFilesystemCwd === undefined || typeof config.rebaseFilesystemCwd === 'boolean',
    'invalid_launcher_configuration');
  const boundary = await boundaryConfiguration(config);
  let argv = withBoundary({ ...config, ...boundary }, args), invocation;
  if (config.rebaseFilesystemCwd) {
    const owned = await realpath(path.dirname(configPath));
    invocation = await perCallBoundary(owned, argv[argv.lastIndexOf('--patch') + 1], args);
    const { boundaryPatches: ignored, ...single } = config;
    argv = withBoundary({ ...single, boundaryPatch: invocation.patch }, args);
  }
  try { return await new Promise(resolve => {
    const environment = invocation ? { ...process.env, TEMP: invocation.temporary, TMP: invocation.temporary } : process.env;
    const child = spawn(command, argv, { cwd: process.cwd(), env: environment,
      shell: false, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
    const forward = signal => { try { child.kill(signal); } catch { /* already exited */ } };
    const interrupt = () => forward('SIGINT');
    const terminate = () => forward('SIGTERM');
    process.once('SIGINT', interrupt); process.once('SIGTERM', terminate);
    process.stdin.pipe(child.stdin);
    child.stdout.pipe(process.stdout); child.stderr.pipe(process.stderr);
    child.stdin.on('error', () => {});
    child.once('error', () => process.stderr.write('[amadeus-dsh-launcher] target_launch_failed\n'));
    child.once('close', (code, signal) => {
      process.removeListener('SIGINT', interrupt); process.removeListener('SIGTERM', terminate);
      process.stdin.unpipe(child.stdin);
      resolve(Number.isInteger(code) && code >= 0 ? code : 1);
    });
  }); } finally { await invocation?.cleanup(); }
}
