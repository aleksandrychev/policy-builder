import { type ChildProcessWithoutNullStreams, spawn } from 'child_process';
import { app } from 'electron';
import { existsSync, readdirSync, statSync } from 'fs';
import { join } from 'path';

import type { BuildResult, CompiledPolicy, CustomProblem, CustomText } from '../preload/api';

/**
 * Runs the bundled Python sidecar (see `python/`): one short-lived process per
 * action, input on stdin, result on stdout, diagnostics on stderr.
 */

const FORMAT_TIMEOUT_MS = 30_000;
const COMPILE_TIMEOUT_MS = 30_000;
// Downloading masterfiles on a slow network can take a while.
const INIT_TIMEOUT_MS = 120_000;
// Docker queries and the release-data lookup (a network fetch).
const TESTENV_TIMEOUT_MS = 60_000;
// cfbs build may download masterfiles, then lint + cf-promises run (maybe in a container).
const BUILD_TIMEOUT_MS = 300_000;
// cf-remote deploy: discovery, the copy and two agent runs on the hub.
const DEPLOY_TIMEOUT_MS = 600_000;

const isWindows = process.platform === 'win32';
const executableName = isWindows ? 'cfpb-backend.exe' : 'cfpb-backend';

type SidecarResult = {
  code: number | null;
  signal: NodeJS.Signals | null;
  stderr: string;
  stdout: string;
  timedOut?: boolean;
};

// Every sidecar still running, so quitting the app stops them (and what they started).
const running = new Set<ChildProcessWithoutNullStreams>();
let quitHooked = false;

// Its own process group (POSIX), so stopping it also stops the ssh, git and cf-promises it runs.
function spawnSidecar(command: string, args: string[]): ChildProcessWithoutNullStreams {
  const child = spawn(command, args, { windowsHide: true, detached: !isWindows });
  running.add(child);
  child.on('close', () => running.delete(child));
  if (!quitHooked) {
    quitHooked = true;
    app.on('will-quit', () => running.forEach(stop));
  }
  return child;
}

// SIGTERM lets the sidecar clean up (its containers) before it exits.
function stop(child: ChildProcessWithoutNullStreams): void {
  if (isWindows || !child.pid) {
    child.kill();
    return;
  }
  try {
    process.kill(-child.pid, 'SIGTERM');
  } catch {
    child.kill('SIGTERM'); // the group is gone already
  }
}

const modifiedAt = (path: string) => {
  try {
    return statSync(path).mtimeMs;
  } catch {
    return 0;
  }
};

// What the bundle carries a copy of: the sidecar's modules and the block descriptors.
function newestSource(repoRoot: string): number {
  const files = (dir: string, extension: string, recursive: boolean): string[] => {
    try {
      return readdirSync(dir, { withFileTypes: true, recursive }).flatMap(entry =>
        entry.isFile() && entry.name.endsWith(extension) ? [join(entry.parentPath, entry.name)] : []
      );
    } catch {
      return [];
    }
  };
  return Math.max(0, ...[...files(join(repoRoot, 'python'), '.py', false), ...files(join(repoRoot, 'blocks'), '.json', true)].map(modifiedAt));
}

const warned = new Set<string>();
const warnOnce = (message: string) => {
  if (!warned.has(message)) console.warn(`[backend] ${message}`);
  warned.add(message);
};

/**
 * Packaged: the PyInstaller bundle in the app's resources. Development: that
 * bundle if built and newer than the sources, else the uv virtualenv
 * (`npm run backend:sync` suffices).
 */
export function resolveCommand(): { command: string; commandArgs: string[] } {
  if (app.isPackaged) {
    return { command: join(process.resourcesPath, 'backend', executableName), commandArgs: [] };
  }

  // __dirname is out/main in development, so two levels up is the repo root.
  const repoRoot = join(__dirname, '../..');
  const bundled = join(repoRoot, 'python/dist/cfpb-backend', executableName);
  const venvPython = join(repoRoot, 'python/.venv', isWindows ? 'Scripts/python.exe' : 'bin/python');
  const venv = { command: venvPython, commandArgs: ['-m', 'cfpb_backend'] };
  if (!existsSync(bundled)) return venv;
  // A bundle built before the latest change to python/ or blocks/ would compile with the old code.
  if (modifiedAt(bundled) >= newestSource(repoRoot)) return { command: bundled, commandArgs: [] };
  if (existsSync(venvPython)) {
    warnOnce('python/dist is older than python/ or blocks/: using python/.venv (npm run backend:build to rebuild it)');
    return venv;
  }
  warnOnce('python/dist is older than python/ or blocks/ and there is no python/.venv: run npm run backend:build');
  return { command: bundled, commandArgs: [] };
}

// Spawns the sidecar with `args`, feeds `input` on stdin, and resolves with the
// raw outcome; rejects only when the process cannot be spawned at all.
function runSidecar(args: string[], input: string, timeoutMs: number, onStderrLine?: (line: string) => void): Promise<SidecarResult> {
  const { command, commandArgs } = resolveCommand();
  if (!existsSync(command)) {
    return Promise.reject(new Error(`Python backend not found at ${command} — run \`npm run backend:build\` (or \`npm run backend:sync\` for development)`));
  }

  return new Promise<SidecarResult>((resolve, reject) => {
    // No guard flag: settling an already-settled promise is a no-op.
    const child = spawnSidecar(command, [...commandArgs, ...args]);
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      stop(child);
    }, timeoutMs);

    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      stdout += chunk;
    });
    child.stderr.setEncoding('utf8');
    let pending = '';
    child.stderr.on('data', (chunk: string) => {
      stderr += chunk;
      if (!onStderrLine) return;
      const lines = (pending + chunk).split('\n');
      pending = lines.pop() ?? '';
      lines.forEach(onStderrLine);
    });

    // A failed spawn (no execute permission, wrong architecture) arrives as an
    // event rather than a throw, so it has to become a rejection.
    child.on('error', error => {
      clearTimeout(timer);
      reject(error);
    });

    // Without a listener, EPIPE from a child that died before draining stdin
    // would crash the main process. 'close' still settles with the real cause.
    child.stdin.on('error', () => {});

    child.on('close', (code, signal) => {
      clearTimeout(timer);
      resolve({ code, signal, stdout, stderr, timedOut });
    });

    child.stdin.end(input, 'utf8');
  });
}

/** A streaming sidecar run: one JSON event per stdout line, until the process ends. */
export interface SidecarStream {
  cancel: () => void;
  // Resolves when the process exits: ok, or the last stderr line as the message.
  done: Promise<{ message?: string; ok: boolean }>;
}

/**
 * Spawns the sidecar for a long action (test environments): no timeout, each
 * stdout line parsed as one event and handed to `onEvent` as it arrives.
 */
export function startSidecarStream(args: string[], input: string, onEvent: (event: Record<string, unknown>) => void): SidecarStream {
  const { command, commandArgs } = resolveCommand();
  if (!existsSync(command)) {
    return { cancel: () => {}, done: Promise.resolve({ ok: false, message: `Python backend not found at ${command}` }) };
  }
  const child = spawnSidecar(command, [...commandArgs, ...args]);
  let buffered = '';
  let stderr = '';
  let cancelled = false;
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', (chunk: string) => {
    buffered += chunk;
    const lines = buffered.split('\n');
    buffered = lines.pop() ?? '';
    for (const line of lines) {
      if (!line.trim()) continue;
      try {
        onEvent(JSON.parse(line) as Record<string, unknown>);
      } catch {
        onEvent({ t: 'log', line });
      }
    }
  });
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', (chunk: string) => {
    stderr += chunk;
  });
  child.stdin.on('error', () => {});
  child.stdin.end(input, 'utf8');
  const done = new Promise<{ message?: string; ok: boolean }>(resolve => {
    child.on('error', error => resolve({ ok: false, message: error.message }));
    child.on('close', code => {
      logStderr(stderr);
      if (cancelled) return resolve({ ok: false, message: 'Cancelled' });
      const lastLine = stderr.trim().split(/\r?\n/).filter(Boolean).pop();
      resolve(code === 0 ? { ok: true } : { ok: false, message: lastLine ?? `Process failed (exit ${code})` });
    });
  });
  return {
    cancel: () => {
      cancelled = true;
      stop(child);
    },
    done
  };
}

/** A one-shot test-environment query (`testenv doctor|images|package|status`), resolving with its JSON answer. */
export async function testEnvQuery(action: 'doctor' | 'images' | 'package' | 'platforms' | 'search' | 'status', input: unknown = {}): Promise<unknown> {
  const result = await runSidecar(['testenv', action], JSON.stringify(input), TESTENV_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, TESTENV_TIMEOUT_MS);
  try {
    return JSON.parse(result.stdout) as unknown;
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable answer'), { details: result.stdout });
  }
}

// Maps a failed sidecar outcome to an Error: the last stderr line as the
// message (the sidecar's summary), the whole stderr as `details`.
export function sidecarError({ code, signal, stderr, timedOut }: SidecarResult, timeoutMs: number): Error & { details: string } {
  const details = stderr.trim();
  const lastLine = details
    .split(/\r?\n/)
    .filter(line => line.trim())
    .pop();
  let message: string;
  // The sidecar exits on our SIGTERM (143) rather than dying of it.
  if (timedOut || signal === 'SIGTERM') message = `Process timed out after ${timeoutMs}ms`;
  else message = lastLine ?? (signal ? `Process was killed by ${signal}` : `Process failed (exit ${code})`);
  return Object.assign(new Error(message), { details });
}

// Forward diagnostics so sidecar warnings show in the Electron console.
function logStderr(stderr: string) {
  if (stderr.trim()) console.error(`[cfpb-backend] ${stderr.trim()}`);
}

/**
 * Formats CFEngine policy, resolving with the formatted text
 */
export async function formatPolicy(source: string): Promise<string> {
  const result = await runSidecar(['format'], source, FORMAT_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code === 0) return result.stdout;
  throw sidecarError(result, FORMAT_TIMEOUT_MS);
}

export type InitCfbsProjectOptions = {
  // The builder's own content (modules, provided module, project data), written before the initial commit.
  content?: { buildModules?: unknown[]; modules: unknown[]; project: object; provided: object };
  description: string;
  directory: string;
  git: boolean;
  masterfiles: string;
  name: string;
  // A module gets no cfbs init and no masterfiles: its cfbs.json provides the project.
  type: 'module' | 'policy-set';
};

export type InitCfbsProjectResult = {
  masterfiles: Record<string, unknown> | null;
  path: string;
};

/**
 * Creates a cfbs project in `directory` (absent or empty). Rejects with the
 * sidecar's one-line summary as the message and its full stderr as `details`.
 */
export async function initCfbsProject(options: InitCfbsProjectOptions): Promise<InitCfbsProjectResult> {
  const result = await runSidecar(['init'], JSON.stringify(options), INIT_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, INIT_TIMEOUT_MS);
  try {
    return JSON.parse(result.stdout) as InitCfbsProjectResult;
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable init result'), { details: result.stdout });
  }
}

/**
 * Generates the policy for the builder's project data (.policy-builder/project.json),
 * resolving with every generated file by project path (the .cf files, and the
 * templates in ./templates/) and where each block landed in them.
 */
export async function compilePolicy(project: unknown): Promise<CompiledPolicy> {
  const result = await runSidecar(['compile'], JSON.stringify(project), COMPILE_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, COMPILE_TIMEOUT_MS);
  try {
    const parsed = JSON.parse(result.stdout) as {
      files: Record<string, string>;
      source_map?: CompiledPolicy['sourceMap'];
    };
    if (typeof parsed.files !== 'object' || parsed.files === null) throw new Error('no files');
    return { files: parsed.files, sourceMap: parsed.source_map ?? {} };
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable compile result'), { details: result.stdout });
  }
}

/** Custom CFEngine blocks' text checked with the bundled linter (cfpb_custom.py): problems by block id. */
export async function lintCustom(blocks: CustomText[]): Promise<Record<string, CustomProblem[]>> {
  const result = await runSidecar(['lint-custom'], JSON.stringify({ blocks }), COMPILE_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, COMPILE_TIMEOUT_MS);
  try {
    const parsed = JSON.parse(result.stdout) as { problems?: Record<string, CustomProblem[]> };
    if (typeof parsed.problems !== 'object' || parsed.problems === null) throw new Error('no problems');
    return parsed.problems;
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable check result'), { details: result.stdout });
  }
}

/** Deployment's Build: `cfbs build` in a saved project, then lint + cf-promises (cfpb_build.py). */
export async function buildPolicySet(path: string, onStage?: (stage: string) => void): Promise<BuildResult> {
  const result = await runSidecar(['build'], JSON.stringify({ path }), BUILD_TIMEOUT_MS, line => {
    const stage = /^::stage (\w+)/.exec(line);
    if (stage) onStage?.(stage[1]);
  });
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, BUILD_TIMEOUT_MS);
  try {
    return JSON.parse(result.stdout) as BuildResult;
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable build result'), { details: result.stdout });
  }
}

/** Deployment over SSH: `cf-remote deploy` in a built project (its out/masterfiles.tgz) to `host` (user@host[:port]). */
export async function deployPolicySet(
  request: { host: string; key: string | null; path: string },
  onStage?: (stage: string) => void
): Promise<{ deployed: boolean; log: string }> {
  const result = await runSidecar(['deploy'], JSON.stringify(request), DEPLOY_TIMEOUT_MS, line => {
    const stage = /^::stage (\w+)/.exec(line);
    if (stage) onStage?.(stage[1]);
  });
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, DEPLOY_TIMEOUT_MS);
  try {
    return JSON.parse(result.stdout) as { deployed: boolean; log: string };
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable deploy result'), { details: result.stdout });
  }
}

/**
 * Runs the sidecar once with an empty project, in the background. The first run of a new
 * build is slow (macOS checks the bundle's binaries, ~10 s): this takes it at launch,
 * not on the first save or Generated Policy view.
 */
export function warmUpSidecar(): void {
  const started = Date.now();
  compilePolicy({ files: [] })
    .then(() => console.log(`[backend] warm-up done in ${Date.now() - started} ms`))
    .catch((error: unknown) => console.warn('[backend] warm-up failed:', error instanceof Error ? error.message : error));
}

/**
 * The masterfiles build entry cfbs writes for `version` ("3.27.1" or "master"), for turning a
 * module into a policy set. Needs the network, like New Project.
 */
/** Adds and removes CFEngine Build modules in a project's cfbs.json (cfbs add / remove; may download). */
export async function syncModules(directory: string, add: string[], remove: string[]): Promise<void> {
  const result = await runSidecar(['modules'], JSON.stringify({ directory, add, remove }), INIT_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, INIT_TIMEOUT_MS);
}

/** `cfbs validate` in a saved project, as the module index checks a module: rejects with cfbs's error. */
export async function validateCfbsProject(directory: string): Promise<void> {
  const result = await runSidecar(['validate'], JSON.stringify({ directory }), INIT_TIMEOUT_MS);
  if (result.code !== 0) throw sidecarError(result, INIT_TIMEOUT_MS);
}

export async function masterfilesEntry(version: string): Promise<Record<string, unknown>> {
  const result = await runSidecar(['masterfiles'], JSON.stringify({ version }), INIT_TIMEOUT_MS);
  logStderr(result.stderr);
  if (result.code !== 0) throw sidecarError(result, INIT_TIMEOUT_MS);
  try {
    const entry = JSON.parse(result.stdout) as Record<string, unknown>;
    if (typeof entry !== 'object' || entry === null || entry.name !== 'masterfiles') throw new Error('not a masterfiles entry');
    return entry;
  } catch {
    throw Object.assign(new Error('Python backend returned an unreadable masterfiles entry'), { details: result.stdout });
  }
}
