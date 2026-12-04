import { type ChildProcess, execFile } from 'child_process';
import { existsSync, promises as fs } from 'fs';
import { tmpdir } from 'os';
import { delimiter, join } from 'path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { gitAvailable } from './gitAvailable';

vi.mock('child_process', async importOriginal => {
  const original = await importOriginal<typeof import('child_process')>();
  return { ...original, execFile: vi.fn(original.execFile) };
});

const run = vi.mocked(execFile);
const platform = Object.getOwnPropertyDescriptor(process, 'platform')!;
let temp = '';

// The next execFile call answers with `stdout`, or fails when it is null.
function answerOnce(stdout: string | null) {
  run.mockImplementationOnce(((_file: string, _args: string[], _options: object, callback: (error: Error | null, stdout: string) => void) => {
    callback(stdout === null ? new Error('failed') : null, stdout ?? '');
    return {} as ChildProcess;
  }) as unknown as typeof execFile);
}

beforeEach(async () => {
  temp = await fs.mkdtemp(join(tmpdir(), 'cfpb-git-'));
  run.mockReset(); // drops a failed test's unused answers; the passthrough stays
});

afterEach(async () => {
  Object.defineProperty(process, 'platform', platform);
  vi.unstubAllEnvs();
  await fs.rm(temp, { recursive: true, force: true });
});

describe('gitAvailable', () => {
  it('is true when git runs, false when it isn’t on PATH', async () => {
    expect(await gitAvailable()).toBe(true);
    vi.stubEnv('PATH', join(temp, 'none'));
    expect(await gitAvailable()).toBe(false);
  });

  it.skipIf(process.platform === 'win32')('runs a git that isn’t macOS’s /usr/bin/git stub', async () => {
    const bin = join(temp, 'bin');
    await fs.mkdir(bin);
    await fs.writeFile(join(bin, 'git'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
    Object.defineProperty(process, 'platform', { value: 'darwin' });
    vi.stubEnv('PATH', [join(temp, 'none'), bin].join(delimiter));
    expect(await gitAvailable()).toBe(true);
    expect(run).toHaveBeenCalledWith('git', ['--version'], expect.anything(), expect.any(Function));
  });

  // Running the stub would open the Command Line Tools installer: only xcode-select runs.
  it.skipIf(!existsSync('/usr/bin/git'))('asks xcode-select for the developer folder’s git instead of running /usr/bin/git', async () => {
    Object.defineProperty(process, 'platform', { value: 'darwin' });
    vi.stubEnv('PATH', '/usr/bin');
    const developer = join(temp, 'CommandLineTools');

    answerOnce(`${developer}\n`);
    expect(await gitAvailable()).toBe(false); // a folder without git, as after some macOS upgrades

    await fs.mkdir(join(developer, 'usr', 'bin'), { recursive: true });
    await fs.writeFile(join(developer, 'usr', 'bin', 'git'), '', { mode: 0o755 });
    answerOnce(`${developer}\n`);
    expect(await gitAvailable()).toBe(true);

    answerOnce(null);
    expect(await gitAvailable()).toBe(false);

    expect(run.mock.calls.map(([file]) => file)).toEqual(['/usr/bin/xcode-select', '/usr/bin/xcode-select', '/usr/bin/xcode-select']);
  });
});
