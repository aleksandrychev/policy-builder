import { contextBridge, ipcRenderer, webUtils } from 'electron';

import type {
  BaseImage,
  BuildResult,
  CompiledPolicy,
  CreateProjectRequest,
  CustomProblem,
  CustomText,
  DockerStatus,
  GitStatus,
  HubProbe,
  HubState,
  ImageSearch,
  MasterfilesVersions,
  McpPermissions,
  McpStatus,
  ModuleDetailsResult,
  ModuleIndexResult,
  NativeEdit,
  OpenedProject,
  OperationResult,
  ProjectContent,
  ProjectStorage,
  ProvidedCfbsModule,
  RecentProject,
  SavedHub,
  TargetCheck,
  TestEnvEvent,
  TestEnvRequest
} from './api';

// Everything the renderer can ask the main process to do goes through this
// typed bridge (see api.d.ts — the filename is load-bearing, see the note
// there). Keep it minimal and explicit.

// ipcRenderer.invoke wraps rejections as "Error invoking remote method 'x':
// Error: <message>". The renderer shows these messages to the user, so strip
// the plumbing prefix here rather than in every consumer.
function invoke<T>(channel: string, ...invokeArgs: unknown[]): Promise<T> {
  return ipcRenderer.invoke(channel, ...invokeArgs).catch((cause: unknown) => {
    const message = cause instanceof Error ? cause.message : String(cause);
    throw new Error(message.replace(/^Error invoking remote method '[^']*': (?:\w*Error: )?/, ''));
  });
}

interface LayoutSettings {
  leftSidebarFraction: number;
  paletteHeightFraction: number;
  rightSidebarFraction: number;
}

export type MenuAction =
  | 'close-project'
  | 'close-requested'
  | 'command'
  | 'connect-agent'
  | 'keyboard-shortcuts'
  | 'new-project'
  | 'open-project'
  | 'open-recent'
  | 'project-settings'
  | 'recents-changed'
  | 'reload-project'
  | 'save'
  | 'show-project-folder'
  | 'try-demo';

const MENU_CHANNELS: Record<string, MenuAction> = {
  'menu:new-project': 'new-project',
  'menu:open-project': 'open-project',
  // Carries the project path.
  'menu:open-recent': 'open-recent',
  'menu:save': 'save',
  'menu:project-settings': 'project-settings',
  'menu:connect-agent': 'connect-agent',
  'menu:try-demo': 'try-demo',
  'menu:close-project': 'close-project',
  'menu:keyboard-shortcuts': 'keyboard-shortcuts',
  'menu:reload-project': 'reload-project',
  'menu:show-project-folder': 'show-project-folder',
  // Carries the command (Edit and View menus): see the renderer's menuCommands.ts.
  'menu:command': 'command',
  // Not a menu item: main asking whether a window with unsaved changes may close.
  'window:close-requested': 'close-requested',
  'window:recents-changed': 'recents-changed'
};

// Menu clicks fire in the main process (see main/index.ts's
// buildApplicationMenu), so the renderer hears about them as events rather
// than a request/response — unlike everything else in `api`, which the
// renderer calls to ask main to do something.
function onMenuAction(callback: (action: MenuAction, argument?: string) => void): () => void {
  const listeners = Object.entries(MENU_CHANNELS).map(([channel, action]) => {
    const listener = (_event: unknown, argument?: unknown) => callback(action, typeof argument === 'string' ? argument : undefined);
    ipcRenderer.on(channel, listener);
    return { channel, listener };
  });
  return () => {
    for (const { channel, listener } of listeners) ipcRenderer.removeListener(channel, listener);
  };
}

// Events of streaming test-environment runs (image pulls, later container setup and agent runs).
function onTestEnvEvent(callback: (runId: string, event: TestEnvEvent) => void): () => void {
  const listener = (_event: unknown, runId: string, payload: TestEnvEvent) => callback(runId, payload);
  ipcRenderer.on('testenv:event', listener);
  return () => ipcRenderer.removeListener('testenv:event', listener);
}

// Claude Code's tool calls (over MCP), answered from the project state with mcpToolResult.
function onMcpToolRequest(callback: (requestId: string, name: string, input: unknown) => void): () => void {
  const listener = (_event: unknown, requestId: string, name: string, input: unknown) => callback(requestId, name, input);
  ipcRenderer.on('mcp:tool-request', listener);
  return () => ipcRenderer.removeListener('mcp:tool-request', listener);
}

// View → Appearance, or the OS when it's System: whether the window should now be dark.
function onThemeUpdated(callback: (dark: boolean) => void): () => void {
  const listener = (_event: unknown, dark: boolean) => callback(dark);
  ipcRenderer.on('theme:updated', listener);
  return () => ipcRenderer.removeListener('theme:updated', listener);
}

function onDeployProgress(callback: (stage: string) => void): () => void {
  const listener = (_event: unknown, stage: string) => callback(stage);
  ipcRenderer.on('deploy:progress', listener);
  return () => ipcRenderer.removeListener('deploy:progress', listener);
}

const api = {
  /** This computer's CPU architecture, as test environments name it. */
  machineArch: (): 'aarch64' | 'x86_64' => (process.arch === 'arm64' ? 'aarch64' : 'x86_64'),
  /** Returns whether the OS currently prefers a dark color scheme. */
  shouldUseDarkColors: (): Promise<boolean> => invoke('theme:should-use-dark'),

  /** Subscribes to native menu clicks, window-close requests and recent-project changes; call the returned function to unsubscribe. */
  onMenuAction,
  onTestEnvEvent,
  onMcpToolRequest,
  mcpStatus: (): Promise<McpStatus> => invoke('mcp:status'),
  mcpSetEnabled: (enabled: boolean): Promise<McpStatus> => invoke('mcp:set-enabled', enabled),
  mcpSetPermissions: (permissions: McpPermissions): Promise<McpStatus> => invoke('mcp:set-permissions', permissions),
  mcpToolResult: (requestId: string, result: { content: string; ok: boolean }): Promise<void> => invoke('mcp:tool-result', requestId, result),
  /** Each step of a running Build or SSH deploy as it starts: build, lint, promises, copy, validate, install, update, policy. */
  onDeployProgress,
  onThemeUpdated,
  testEnvDoctor: (): Promise<DockerStatus> => invoke('testenv:doctor'),
  testEnvImages: (): Promise<{ platforms: BaseImage[] }> => invoke('testenv:images'),
  testEnvStart: (
    action: 'destroy' | 'exec' | 'inspect' | 'pull' | 'reset' | 'run' | 'start' | 'stop' | 'test' | 'up',
    request: TestEnvRequest | { arch?: string; image: string }
  ): Promise<string> => invoke('testenv:start', action, request),
  testEnvPlatforms: (query: {
    arch: string;
    edition: string;
    version: string;
  }): Promise<{ latest: string | null; platforms: { client: boolean; hub: boolean; id: string; label: string }[] }> => invoke('testenv:platforms', query),
  testEnvSearch: (query: { hub: boolean; term: string }): Promise<ImageSearch> => invoke('testenv:search', query),
  testEnvStatus: (request: TestEnvRequest): Promise<{ hosts: Record<string, { container?: string; ip?: string | null; state: string }> }> =>
    invoke('testenv:status', request),
  cancelTestEnvRun: (runId: string): Promise<void> => invoke('testenv:cancel', runId),

  /** Deployment: build a saved project's policy set and check it. */
  buildPolicySet: (path: string): Promise<OperationResult<{ build: BuildResult }>> => invoke('deploy:build', path),
  validateCfbsProject: (path: string): Promise<OperationResult<{ provided: ProvidedCfbsModule | null }>> => invoke('deploy:validate', path),
  /** Deployment over SSH: build and check the saved project, then make it the hub's masterfiles. */
  deployOverSsh: (
    path: string,
    target: { host: string; key: string | null; port: number | null }
  ): Promise<OperationResult<{ build: BuildResult; deployed: boolean; log: string }>> => invoke('deploy:ssh', path, target),
  /** Enterprise hubs: saved ones, a certificate check, log in + save, and the Deployment actions. */
  hubList: (): Promise<SavedHub[]> => invoke('hub:list'),
  hubProbe: (url: string): Promise<OperationResult<{ probe: HubProbe }>> => invoke('hub:probe', url),
  hubConnect: (request: {
    fingerprint: string | null;
    password: string;
    url: string;
    username: string;
  }): Promise<OperationResult<{ hub: SavedHub; state: HubState }>> => invoke('hub:connect', request),
  hubForget: (url: string): Promise<void> => invoke('hub:forget', url),
  hubState: (url: string): Promise<OperationResult<{ state: HubState }>> => invoke('hub:state', url),
  hubConfigureVcs: (
    url: string,
    settings: { gitPassword?: string; gitPrivateKey?: string; gitRefspec: string; gitServer: string; gitUsername?: string; projectSubdirectory?: string }
  ): Promise<OperationResult<{ state: HubState }>> => invoke('hub:configure-vcs', url, settings),
  hubPickKey: (): Promise<OperationResult<{ path: string; token: string }> | null> => invoke('hub:pick-key'),
  hubDeploy: (url: string): Promise<OperationResult<{ deployed: 'no' | 'unknown' | 'yes'; enabledDeploys?: boolean; output: string; state: HubState }>> =>
    invoke('hub:deploy', url),
  /** A file picker in ~/.ssh for the hub's private key; null if cancelled. */
  pickSshKey: (): Promise<string | null> => invoke('deploy:pick-key'),
  /** Shows a file of the project in the OS file manager. */
  revealInProject: (path: string, file: string): Promise<void> => invoke('deploy:reveal', path, file),
  gitAvailable: (): Promise<boolean> => invoke('git:available'),
  gitStatus: (path: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:status', path),
  gitInit: (path: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:init', path),
  gitCommit: (path: string, message: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:commit', path, message),
  gitSetRemote: (path: string, url: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:set-remote', path, url),
  gitSetBranch: (path: string, name: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:set-branch', path, name),
  gitPush: (path: string): Promise<OperationResult<{ status: GitStatus }>> => invoke('git:push', path),
  gitSync: (path: string, mode: 'force' | 'rebase'): Promise<OperationResult<{ pulled: boolean; status: GitStatus }>> => invoke('git:sync', path, mode),

  /** Sets the window title (null: no project) and the unsaved-changes state. */
  setDocument: (document: { edited: boolean; onDisk?: boolean; title: string | null }): Promise<void> => invoke('window:set-document', document),
  nativeEdit: (command: NativeEdit): Promise<void> => invoke('window:native-edit', command),

  /** Tells main the user agreed to close the window despite unsaved changes. */
  confirmWindowClose: (): Promise<void> => invoke('window:close-confirmed'),

  /** The folder new projects go in by default: the last one used, else ~/Documents. */
  getDefaultProjectParent: (): Promise<string> => invoke('project:default-parent'),

  /** Opens a native folder picker, or null if cancelled. */
  pickDirectory: (defaultPath?: string): Promise<string | null> => invoke('project:pick-directory', defaultPath),

  /** Newest 3.27.x masterfiles release (built-in fallback when offline). */
  getMasterfilesVersions: (): Promise<MasterfilesVersions> => invoke('project:masterfiles-versions'),
  getModuleIndex: (refresh?: boolean): Promise<ModuleIndexResult> => invoke('modules:index', refresh === true),
  getModuleDetails: (name: string): Promise<ModuleDetailsResult> => invoke('modules:details', name),

  /** Checks whether a project folder can be created at parent/folderName. */
  checkProjectTarget: (parent: string, folderName: string): Promise<TargetCheck> => invoke('project:check-target', { parent, folderName }),

  /** Runs `cfbs init` into parent/folderName, then writes the builder's content into its cfbs.json. */
  createProject: (request: CreateProjectRequest): Promise<OperationResult<{ masterfiles: string | null; path: string }>> => invoke('project:create', request),

  /** Reads a project's cfbs.json: `path` is its folder or the cfbs.json; without one, a native picker asks (null: cancelled). */
  openProject: (request: { path?: string } = {}): Promise<OperationResult<OpenedProject> | null> => invoke('project:open', request),

  /** The last few opened/created projects, most recent first. */
  getRecentProjects: (): Promise<RecentProject[]> => invoke('project:recents'),

  /** Removes a project from the recent-projects list. */
  forgetRecentProject: (path: string): Promise<void> => invoke('project:forget-recent', { path }),

  /** The file-system path of a File dropped onto the window. */
  getPathForFile: (file: File): string => webUtils.getPathForFile(file),

  /** Merges the builder's content into the project's cfbs.json. */
  saveProject: (path: string, content: ProjectContent, storage: ProjectStorage): Promise<OperationResult<{ masterfiles: string | null }>> =>
    invoke('project:save', { path, ...content, storage }),

  /** Shows the project's cfbs.json in the OS file manager. */
  revealProject: (path: string): Promise<void> => invoke('project:reveal', path),

  /** Formats CFEngine policy text with the bundled `cfengine format` engine. */
  formatPolicy: (source: string): Promise<string> => invoke('policy:format', source),
  compilePolicy: (project: object): Promise<CompiledPolicy> => invoke('policy:compile', project),
  lintCustom: (blocks: CustomText[]): Promise<Record<string, CustomProblem[]>> => invoke('policy:lint-custom', blocks),

  /** Opens a native file picker and reads the chosen file as text, or null if cancelled. */
  importTextFile: (): Promise<{ content: string; fileName: string } | null> => invoke('file:import-text'),

  /** Returns the last-saved sidebar/palette sizes, or null if none were saved yet. */
  getLayoutSettings: (): Promise<LayoutSettings | null> => invoke('layout:get'),

  /** Persists sidebar/palette sizes so they survive an app restart. */
  setLayoutSettings: (settings: LayoutSettings): Promise<void> => invoke('layout:set', settings)
};

if (process.contextIsolated) {
  try {
    contextBridge.exposeInMainWorld('api', api);
  } catch (error) {
    console.error(error);
  }
} else {
  // contextIsolation is enabled in this app, so this branch is a fallback only.
  window.api = api;
}
