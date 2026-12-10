// Each test loads its own copy: what Docker reported is module state.
const load = async () => {
  vi.resetModules();
  return { ...(await import('./defaultArch')), ...(await import('.')) };
};

describe('a new environment’s architecture', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('is this computer’s until Docker has answered, then Docker’s', async () => {
    vi.stubGlobal('api', { machineArch: () => 'aarch64' });
    const { newEnvironment, rememberDockerArch } = await load();
    expect(newEnvironment('Test').arch).toBe('aarch64');
    rememberDockerArch('x86_64');
    expect(newEnvironment('Test').arch).toBe('x86_64');
    rememberDockerArch('arm64');
    expect(newEnvironment('Test').arch).toBe('aarch64');
    // Anything else (an old Docker, s390x…) keeps what was known.
    rememberDockerArch(undefined);
    expect(newEnvironment('Test').arch).toBe('aarch64');
  });

  it('is x86_64 without the desktop app', async () => {
    const { newEnvironment } = await load();
    expect(newEnvironment('Test').arch).toBe('x86_64');
  });
});
