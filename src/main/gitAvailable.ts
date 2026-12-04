import { execFile } from 'child_process';
import { constants, promises as fs } from 'fs';
import { delimiter, join } from 'path';

const TIMEOUT_MS = 10_000;

// stdout, or null if the command failed; no console window flashes up on Windows.
const outputOf = (file: string, args: string[]) =>
  new Promise<string | null>(resolve => execFile(file, args, { timeout: TIMEOUT_MS, windowsHide: true }, (error, stdout) => resolve(error ? null : stdout)));

const executable = (path: string) =>
  fs.access(path, constants.X_OK).then(
    () => true,
    () => false
  );

async function firstOnPath(name: string): Promise<string | null> {
  for (const directory of (process.env.PATH ?? '').split(delimiter).filter(Boolean)) {
    if (await executable(join(directory, name))) return join(directory, name);
  }
  return null;
}

/**
 * Whether the system's git runs. macOS's /usr/bin/git is a stub that opens the Command Line Tools
 * installer when they're missing: there, look for git in the developer folder xcode-select names.
 */
export async function gitAvailable(): Promise<boolean> {
  if (process.platform === 'darwin' && (await firstOnPath('git')) === '/usr/bin/git') {
    const developer = (await outputOf('/usr/bin/xcode-select', ['-p']))?.trim();
    return developer ? executable(join(developer, 'usr', 'bin', 'git')) : false;
  }
  return (await outputOf('git', ['--version'])) !== null;
}
