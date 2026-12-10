import type { TestEnvironment } from './types';

type Arch = TestEnvironment['arch'];

// Docker's own architecture, once a check has answered: hosts in it run natively.
let dockerArch: Arch | null = null;

/** Remembers the architecture Docker reports (`docker info`), for new environments. */
export function rememberDockerArch(arch: string | undefined): void {
  if (arch === 'aarch64' || arch === 'arm64') dockerArch = 'aarch64';
  else if (arch === 'x86_64' || arch === 'amd64') dockerArch = 'x86_64';
}

/** A new environment's architecture: Docker's, else this computer's (a local Docker runs that one). */
export const defaultArch = (): Arch => dockerArch ?? (window.api?.machineArch?.() === 'aarch64' ? 'aarch64' : 'x86_64');
