// The main process's console, mirrored to a log file a user can attach to a bug report.
import { app } from 'electron';
import { appendFileSync, mkdirSync, renameSync, statSync } from 'fs';
import { homedir, release } from 'os';
import { join } from 'path';
import { format } from 'util';

const MAX_BYTES = 1_000_000;
const LEVELS = ['log', 'info', 'warn', 'error'] as const;

let file = '';
let size = 0;

// The log file's path, or '' when it couldn't be created.
export const logFile = () => file;

// The home directory as ~, however a message spells it (on Windows also with / or escaped \\).
export function redactHome(text: string, home = homedir()): string {
  if (home.length < 2) return text;
  const forms = [...new Set([home, home.replaceAll('\\', '/'), home.replaceAll('\\', '\\\\')])].sort((a, b) => b.length - a.length);
  return forms.reduce((result, form) => result.replaceAll(form, '~'), text);
}

// "macOS 15.1.0 (arm64)", for the log and bug reports.
export function systemDescription(): string {
  const os = { darwin: 'macOS', linux: 'Linux', win32: 'Windows' }[process.platform as string] ?? process.platform;
  const arch = app.runningUnderARM64Translation ? `${process.arch} build on arm64` : process.arch;
  return `${os} ${process.getSystemVersion?.() ?? release()} (${arch})`;
}

// Straight to the file, not the terminal (the renderer's own messages, already in its DevTools).
export function appendToLog(level: string, ...args: unknown[]): void {
  if (!file) return;
  try {
    const line = `${new Date().toISOString()} [${level}] ${redactHome(format(...args))}\n`;
    if (size > 0 && size + line.length > MAX_BYTES) rotate();
    appendFileSync(file, line);
    size += Buffer.byteLength(line);
  } catch {
    // A full disk or a locked file mustn't break the app.
  }
}

// One previous file is kept: main.old.log. While the rename fails (a file open elsewhere on Windows), it grows.
function rotate(): void {
  try {
    renameSync(file, file.replace(/\.log$/, '.old.log'));
    size = 0;
  } catch {
    // Tried again with the next line.
  }
}

export function startLogging(): void {
  if (file) return;
  try {
    const directory = app.getPath('logs');
    mkdirSync(directory, { recursive: true });
    file = join(directory, 'main.log');
    size = statSync(file, { throwIfNoEntry: false })?.size ?? 0;
  } catch {
    file = '';
    return;
  }
  for (const level of LEVELS) {
    const original = console[level].bind(console);
    console[level] = (...args: unknown[]) => {
      original(...args);
      appendToLog(level, ...args);
    };
  }
  process.on('uncaughtExceptionMonitor', error => appendToLog('error', 'Uncaught exception:', error));
  app.on('render-process-gone', (_event, _contents, { exitCode, reason }) => {
    if (reason !== 'clean-exit') console.error(`Window process gone: ${reason} (exit code ${exitCode})`);
  });
  app.on('child-process-gone', (_event, { exitCode, reason, type }) => {
    if (reason !== 'clean-exit') console.error(`${type} process gone: ${reason} (exit code ${exitCode})`);
  });
  console.info(`Started ${app.getName()} ${app.getVersion()} on ${systemDescription()}, Electron ${process.versions.electron}`);
}
