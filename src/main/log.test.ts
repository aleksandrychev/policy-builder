import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'fs';
import { homedir, tmpdir } from 'os';
import { join, sep } from 'path';
import { afterEach, describe, expect, it, vi } from 'vitest';

const logs = vi.hoisted(() => ({ directory: '' }));
vi.mock('electron', async importOriginal => {
  const original = await importOriginal<typeof import('./test/electron')>();
  return { ...original, app: { ...original.app, getName: () => 'Policy Builder', getPath: () => logs.directory } };
});

const LEVELS = ['log', 'info', 'warn', 'error'] as const;
const originalConsole = Object.fromEntries(LEVELS.map(level => [level, console[level]]));

afterEach(() => {
  Object.assign(console, originalConsole);
  vi.restoreAllMocks();
});

// A fresh log module writing to `directory`, the terminal silenced.
async function start(directory = mkdtempSync(join(tmpdir(), 'cfpb-log-'))) {
  logs.directory = directory;
  const terminal = Object.fromEntries(LEVELS.map(level => [level, vi.spyOn(console, level).mockImplementation(() => {})]));
  vi.resetModules();
  const log = await import('./log');
  log.startLogging();
  return { ...log, directory, terminal, read: (name = 'main.log') => readFileSync(join(directory, name), 'utf-8') };
}

describe('the log file', () => {
  it('mirrors the console, the home directory as ~', async () => {
    const log = await start();
    console.error('Saving %s failed', join(homedir(), 'project'));
    expect(log.logFile()).toBe(join(log.directory, 'main.log'));
    expect(log.read()).toMatch(/\[info\] Started Policy Builder 0\.0\.0-test on .+\n.*\[error\] Saving ~.project failed\n$/);
  });

  it('takes the page’s messages without echoing them to the terminal', async () => {
    const log = await start();
    log.appendToLog('renderer error', 'boom');
    expect(log.read()).toContain('[renderer error] boom');
    expect(log.terminal.error).not.toHaveBeenCalled();
  });

  it('keeps one previous file once it reaches 1 MB', async () => {
    const directory = mkdtempSync(join(tmpdir(), 'cfpb-log-'));
    writeFileSync(join(directory, 'main.log'), 'x'.repeat(999_990));
    const log = await start(directory);
    expect(log.read('main.old.log')).toHaveLength(999_990);
    expect(log.read()).toMatch(/^\S+ \[info\] Started/);
  });

  it('keeps writing when the old file can’t be replaced', async () => {
    const directory = mkdtempSync(join(tmpdir(), 'cfpb-log-'));
    writeFileSync(join(directory, 'main.log'), 'x'.repeat(999_990));
    // A folder in main.old.log's place makes the rename fail, as a file held open does on Windows.
    mkdirSync(join(directory, 'main.old.log', 'busy'), { recursive: true });
    const log = await start(directory);
    expect(log.read()).toMatch(/^x{999990}\S+ \[info\] Started/);
  });

  it('leaves the console alone when it can’t be created', async () => {
    const file = join(mkdtempSync(join(tmpdir(), 'cfpb-log-')), 'not-a-folder');
    writeFileSync(file, '');
    const log = await start(join(file, 'logs'));
    expect(log.logFile()).toBe('');
    expect(console.error).toBe(log.terminal.error);
  });
});

describe('redactHome', async () => {
  const { redactHome } = await import('./log');

  it('replaces the home directory however a Windows message spells it', () => {
    const home = 'C:\\Users\\ana';
    expect(redactHome('C:\\Users\\ana\\p, C:/Users/ana/p, "C:\\\\Users\\\\ana\\\\p"', home)).toBe('~\\p, ~/p, "~\\\\p"');
  });

  it('leaves text alone when home is the root', () => {
    expect(redactHome('/etc/hosts', '/')).toBe('/etc/hosts');
  });

  it('works on this system’s home', () => {
    expect(redactHome(`${homedir()}${sep}x`)).toBe(`~${sep}x`);
  });
});
