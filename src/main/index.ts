import { BrowserWindow, Menu, app, dialog, ipcMain, nativeTheme, net, protocol, session, shell } from 'electron';
import type { MenuItemConstructorOptions, WebFrameMain } from 'electron';
import { promises as fs } from 'fs';
import { homedir } from 'os';
import { basename, join, normalize, sep } from 'path';
import { pathToFileURL } from 'url';

import type { CustomText, RecentProject } from '../preload/api';
import { compilePolicy, formatPolicy, lintCustom, warmUpSidecar } from './backend';
import { registerDeployHandlers } from './deploy';
import { registerHubHandlers } from './hub';
import { appendToLog, logFile, redactHome, startLogging, systemDescription } from './log';
import { registerMcpHandlers } from './mcp';
import { registerModuleHandlers } from './modules';
import { type Theme, clearRecentProjects, getRecentProjects, getTheme, onRecentsChanged, registerProjectHandlers, setTheme } from './project';
import { registerTestEnvHandlers } from './testenv';

const APP_TITLE = 'CFEngine Policy Builder';
const REPOSITORY_URL = 'https://github.com/cfengine/policy-builder';
const MAX_TITLE_LENGTH = 200;

startLogging();

// Per window, from window:set-document: unsaved changes, whether a project is open (and has a folder), and
// whether the user already agreed to lose the changes.
interface DocumentState {
  closeConfirmed: boolean;
  edited: boolean;
  hasProject: boolean;
  onDisk: boolean;
  quitAfterClose: boolean;
}
const documentState = new WeakMap<BrowserWindow, DocumentState>();
let quitting = false;
// The window the application menu talks to.
let menuWindow: BrowserWindow | null = null;

// Sidebar/palette resize state the renderer asks us to persist across
// launches — kept as its own small file rather than folded into a future
// cfbs.json, since it's a window-chrome preference, not project data.
interface LayoutSettings {
  leftSidebarFraction: number;
  paletteHeightFraction: number;
  rightSidebarFraction: number;
}

function isLayoutSettings(value: unknown): value is LayoutSettings {
  if (typeof value !== 'object' || value === null) return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.leftSidebarFraction === 'number' &&
    Number.isFinite(candidate.leftSidebarFraction) &&
    typeof candidate.rightSidebarFraction === 'number' &&
    Number.isFinite(candidate.rightSidebarFraction) &&
    typeof candidate.paletteHeightFraction === 'number' &&
    Number.isFinite(candidate.paletteHeightFraction)
  );
}

function layoutSettingsPath(): string {
  return join(app.getPath('userData'), 'layout-settings.json');
}

// electron-vite exposes the dev renderer URL via this env var; a packaged app never
// reads it (it would trust whatever page it names) and loads the built renderer.
const rendererDevUrl = app.isPackaged ? undefined : process.env['ELECTRON_RENDERER_URL'];

// Only ever hand http(s) links to the OS: shell.openExternal with any other
// scheme (file:, smb:, custom protocols…) can execute programs.
function openExternalIfSafe(url: string): void {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return;
  }
  if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
    shell.openExternal(url);
  }
}

// The built renderer is served from app://bundle/, not file:// (Electron's security checklist #18):
// a standard, secure origin of its own, so file:// keeps no extra privileges (see electron-builder.yml).
const APP_ORIGIN = 'app://bundle';
const rendererDir = join(__dirname, '../renderer');
protocol.registerSchemesAsPrivileged([{ scheme: 'app', privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true } }]);

// app://bundle/<path> → the built renderer's file; nothing outside its folder.
function serveRenderer(request: Request): Promise<Response> | Response {
  const url = new URL(request.url);
  let path: string;
  try {
    path = normalize(join(rendererDir, decodeURIComponent(url.pathname)));
  } catch {
    return new Response('Not found', { status: 404 }); // a malformed %-escape
  }
  if (url.host !== 'bundle' || !path.startsWith(rendererDir + sep)) return new Response('Not found', { status: 404 });
  return net.fetch(pathToFileURL(path).href).catch(() => new Response('Not found', { status: 404 }));
}

// IPC handlers only answer our own renderer: the dev-server origin in dev, app://bundle in production.
function isTrustedFrame(frame: WebFrameMain | null): boolean {
  if (!frame || frame !== frame.top) return false;
  const url = new URL(frame.url);
  // Node gives non-special schemes like app: a "null" origin: compare scheme and host.
  return rendererDevUrl ? url.origin === new URL(rendererDevUrl).origin : `${url.protocol}//${url.host}` === APP_ORIGIN;
}

// Mirrors the three entry points on NoProjectScreen's welcome card — the
// renderer owns what each one actually does (open the dialog, dispatch the
// demo builder); this just forwards a "you chose X" signal down the same
// window's preload bridge, since a Menu click handler runs in the main
// process and has no access to renderer state.
// ~/projects/web for a folder in the home directory.
function displayPath(path: string): string {
  const home = homedir();
  return path === home || path.startsWith(home + sep) ? `~${path.slice(home.length)}` : path;
}

// Windows and Linux read "&" in a menu label as a mnemonic marker: "&&" shows one.
const menuLabel = (text: string) => (process.platform === 'darwin' ? text : text.replaceAll('&', '&&'));

// A new GitHub issue with the environment filled in; the log's folder opens beside it to drag the file in.
function reportIssue(): void {
  const log = logFile();
  const body = [
    '### What happened?',
    '',
    '',
    '### Steps to reproduce',
    '',
    '1. ',
    '',
    '### Environment',
    '',
    `- Policy Builder ${app.getVersion()}`,
    `- ${systemDescription()}`,
    `- Electron ${process.versions.electron}`,
    ...(log
      ? [
          '',
          '### Log',
          '',
          `Drag in the log file, \`${redactHome(log)}\` (its folder just opened). The issue is public: check the log for anything private first.`
        ]
      : [])
  ].join('\n');
  if (log) shell.showItemInFolder(log);
  openExternalIfSafe(`${REPOSITORY_URL}/issues/new?body=${encodeURIComponent(body)}`);
}

async function confirmClearRecents(window: BrowserWindow): Promise<void> {
  const { response } = await dialog.showMessageBox(window, {
    type: 'question',
    message: 'Clear the list of recently opened projects?',
    detail: 'The projects themselves stay as they are.',
    buttons: ['Clear', 'Cancel'],
    defaultId: 0,
    cancelId: 1
  });
  if (response === 0) await clearRecentProjects();
}

function buildApplicationMenu(mainWindow: BrowserWindow, recents: RecentProject[]): Menu {
  const isMac = process.platform === 'darwin';
  const send = (channel: string, argument?: string) => () => mainWindow.webContents.send(channel, argument);
  // An editing or canvas command: the renderer runs it on the canvas, or natively in a focused text field.
  const command = (id: string) => send('menu:command', id);
  const { hasProject = false, onDisk = false } = documentState.get(mainWindow) ?? {};
  // As VS Code lists them: by folder, home as ~ (names can repeat; folders can't).
  const openRecent: MenuItemConstructorOptions[] = [
    ...recents.map(recent => ({
      label: menuLabel(displayPath(recent.path)),
      toolTip: recent.name,
      enabled: recent.exists,
      click: send('menu:open-recent', recent.path)
    })),
    ...(recents.length ? [{ type: 'separator' as const }] : []),
    { label: 'Clear Recently Opened…', enabled: recents.length > 0, click: () => void confirmClearRecents(mainWindow) }
  ];

  const template: MenuItemConstructorOptions[] = [
    ...(isMac ? [{ role: 'appMenu' as const }] : []),
    {
      label: 'File',
      submenu: [
        { label: 'New Project…', accelerator: 'CmdOrCtrl+N', click: send('menu:new-project') },
        { label: 'Open Project…', accelerator: 'CmdOrCtrl+O', click: send('menu:open-project') },
        { label: 'Open Recent', submenu: openRecent },
        { type: 'separator' },
        { label: 'Save', accelerator: 'CmdOrCtrl+S', enabled: hasProject, click: send('menu:save') },
        { label: 'Reload from Disk', enabled: onDisk, click: send('menu:reload-project') },
        { label: 'Close Project', enabled: hasProject, click: send('menu:close-project') },
        { type: 'separator' },
        { label: isMac ? 'Show Project in Finder' : 'Show Project Folder', enabled: onDisk, click: send('menu:show-project-folder') },
        { label: 'Project Settings…', accelerator: 'CmdOrCtrl+,', enabled: hasProject, click: send('menu:project-settings') },
        { label: 'Connect AI Agent…', click: send('menu:connect-agent') },
        { type: 'separator' },
        { label: 'Try Demo: Nginx Web Server', click: send('menu:try-demo') },
        { type: 'separator' },
        isMac ? { role: 'close' } : { role: 'quit' }
      ]
    },
    // Not the built-in editMenu: its items only edit text, never the canvas (blocks, its undo history).
    {
      label: 'Edit',
      submenu: [
        { label: 'Undo', accelerator: 'CmdOrCtrl+Z', click: command('undo') },
        { label: 'Redo', accelerator: isMac ? 'Shift+Cmd+Z' : 'Ctrl+Y', click: command('redo') },
        { type: 'separator' },
        { label: 'Cut', accelerator: 'CmdOrCtrl+X', click: command('cut') },
        { label: 'Copy', accelerator: 'CmdOrCtrl+C', click: command('copy') },
        { label: 'Paste', accelerator: 'CmdOrCtrl+V', click: command('paste') },
        // The renderer handles the key itself: shown here, not registered (it would take Backspace from text fields).
        { label: 'Delete', accelerator: isMac ? 'Backspace' : 'Delete', registerAccelerator: false, click: command('delete') },
        { label: 'Select All', accelerator: 'CmdOrCtrl+A', click: command('selectAll') },
        { type: 'separator' },
        { label: 'Group', accelerator: 'CmdOrCtrl+G', registerAccelerator: false, click: command('group') },
        { label: 'Ungroup', accelerator: 'Shift+CmdOrCtrl+G', registerAccelerator: false, click: command('ungroup') }
      ]
    },
    // The project's tabs and the canvas's view; no page zoom: Ctrl/Cmd +/-/0 zoom the canvas (renderer, so
    // shown, not registered). Reload and DevTools only in development: a reload drops unsaved changes unasked.
    {
      label: 'View',
      submenu: [
        ...['Canvas', 'Generated Policy', 'Tests & Logs', 'Deployment'].map((label, index) => ({
          label,
          accelerator: `CmdOrCtrl+${index + 1}`,
          enabled: hasProject,
          click: command(`tab-${index}`)
        })),
        { type: 'separator' },
        { label: 'Toggle Side Bar', accelerator: 'CmdOrCtrl+B', enabled: hasProject, click: command('sidebar-toggle') },
        { label: 'Blocks and Files', accelerator: 'Shift+CmdOrCtrl+E', enabled: hasProject, click: command('view-policy') },
        { label: 'Modules', accelerator: 'Shift+CmdOrCtrl+X', enabled: hasProject, click: command('view-modules') },
        { type: 'separator' },
        { label: 'Zoom In', accelerator: 'CmdOrCtrl+=', registerAccelerator: false, enabled: hasProject, click: command('zoomIn') },
        { label: 'Zoom Out', accelerator: 'CmdOrCtrl+-', registerAccelerator: false, enabled: hasProject, click: command('zoomOut') },
        { label: 'Actual Size', accelerator: 'CmdOrCtrl+0', registerAccelerator: false, enabled: hasProject, click: command('zoomReset') },
        { label: 'Fit to View', accelerator: '1', registerAccelerator: false, enabled: hasProject, click: command('zoomFit') },
        { type: 'separator' },
        {
          label: 'Appearance',
          submenu: (['system', 'light', 'dark'] as const).map(theme => ({
            label: { system: 'System', light: 'Light', dark: 'Dark' }[theme],
            type: 'radio' as const,
            checked: nativeTheme.themeSource === theme,
            click: () => applyTheme(theme)
          }))
        },
        { type: 'separator' },
        { label: 'Tidy Up Canvas…', enabled: hasProject, click: command('tidy') },
        { label: 'Toggle Maximized Canvas', enabled: hasProject, click: command('maximize') },
        { type: 'separator' },
        ...(app.isPackaged
          ? []
          : [{ role: 'reload' as const }, { role: 'forceReload' as const }, { role: 'toggleDevTools' as const }, { type: 'separator' as const }]),
        { role: 'togglefullscreen' }
      ]
    },
    ...(isMac ? [{ role: 'windowMenu' as const }] : []),
    // role 'help' gets macOS's menu search field.
    {
      role: 'help',
      submenu: [
        { label: 'Keyboard Shortcuts', click: send('menu:keyboard-shortcuts') },
        { type: 'separator' },
        { label: 'CFEngine Documentation', click: () => openExternalIfSafe('https://docs.cfengine.com/') },
        { label: 'Policy Builder on GitHub', click: () => openExternalIfSafe(REPOSITORY_URL) },
        { label: 'Report an Issue…', click: reportIssue },
        { label: isMac ? 'Show Log in Finder' : 'Show Log Folder', enabled: Boolean(logFile()), click: () => shell.showItemInFolder(logFile()) },
        // macOS has About in the app menu.
        ...(isMac ? [] : [{ type: 'separator' as const }, { role: 'about' as const }])
      ]
    }
  ];

  return Menu.buildFromTemplate(template);
}

const windowBackground = () => (nativeTheme.shouldUseDarkColors ? '#21262A' : '#ffffff');

function applyTheme(theme: Theme): void {
  nativeTheme.themeSource = theme;
  void setTheme(theme).catch(error => console.error('Saving the appearance failed:', error));
}

async function refreshMenu(): Promise<void> {
  if (!menuWindow || menuWindow.isDestroyed()) return;
  const window = menuWindow;
  const recents = await getRecentProjects().catch(() => []);
  if (window === menuWindow && !window.isDestroyed()) Menu.setApplicationMenu(buildApplicationMenu(window, recents));
}

// End-to-end runs (development builds only): no window on screen and no Dock icon, so tests
// don't steal focus. Playwright drives the page all the same.
const HIDDEN = !app.isPackaged && process.env.CFPB_E2E_HIDDEN === '1';
if (HIDDEN) app.dock?.hide();
// Under test the page always renders frames, even before the window counts as visible.
const TESTING = HIDDEN || (!app.isPackaged && process.env.CFPB_E2E === '1');

function createWindow(): void {
  const mainWindow = new BrowserWindow({
    width: 1280,
    height: 800,
    minWidth: 940,
    minHeight: 600,
    show: false,
    title: APP_TITLE,
    backgroundColor: windowBackground(),
    webPreferences: {
      preload: join(__dirname, '../preload/index.js'),
      sandbox: true,
      contextIsolation: true,
      // A hidden or not-yet-visible window would otherwise have its frames and timers throttled.
      backgroundThrottling: !TESTING
    }
  });

  menuWindow = mainWindow;
  Menu.setApplicationMenu(buildApplicationMenu(mainWindow, []));
  void refreshMenu();
  // A recent project's folder may have gone (or come back) meanwhile.
  mainWindow.on('focus', () => void refreshMenu());
  documentState.set(mainWindow, { closeConfirmed: false, edited: false, hasProject: false, onDisk: false, quitAfterClose: false });

  // With unsaved changes the renderer asks Save / Don't Save / Cancel, then confirms via window:close-confirmed.
  mainWindow.on('close', event => {
    const state = documentState.get(mainWindow);
    if (!state?.edited || state.closeConfirmed) return;
    event.preventDefault();
    state.quitAfterClose = quitting;
    quitting = false;
    mainWindow.webContents.send('window:close-requested');
  });

  mainWindow.on('ready-to-show', () => {
    if (!HIDDEN) mainWindow.show();
    warmUpSidecar();
  });

  // The page's warnings and errors, for bug reports.
  mainWindow.webContents.on('console-message', ({ level, lineNumber, message, sourceId }) => {
    if (level === 'warning' || level === 'error') appendToLog(`renderer ${level}`, `${message} (${sourceId}:${lineNumber})`);
  });

  // Chromium remembers a page zoom per origin across launches; the app has none any more.
  mainWindow.webContents.on('did-finish-load', () => mainWindow.webContents.setZoomFactor(1));

  // Open external links in the user's browser, never in-app.
  mainWindow.webContents.setWindowOpenHandler(details => {
    openExternalIfSafe(details.url);
    return { action: 'deny' };
  });

  // The app never navigates after load; anything else (dragged links, a
  // compromised renderer setting location.href) goes to the browser instead.
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (url !== mainWindow.webContents.getURL()) {
      event.preventDefault();
      openExternalIfSafe(url);
    }
  });

  if (rendererDevUrl) {
    mainWindow.loadURL(rendererDevUrl);
  } else {
    mainWindow.loadURL(`${APP_ORIGIN}/index.html`);
  }
}

app.whenReady().then(() => {
  protocol.handle('app', serveRenderer);
  app.setAppUserModelId('com.northerntech.cfengine-policy-builder');

  // The app needs no web permissions (camera, geolocation, notifications…) except writing
  // text to the clipboard (Copy in Generated Policy); deny anything else that asks, or checks.
  session.defaultSession.setPermissionRequestHandler((_webContents, permission, callback) => {
    callback(permission === 'clipboard-sanitized-write');
  });
  session.defaultSession.setPermissionCheckHandler((_webContents, permission) => permission === 'clipboard-sanitized-write');

  ipcMain.handle('theme:should-use-dark', event => {
    if (!isTrustedFrame(event.senderFrame)) return false;
    return nativeTheme.shouldUseDarkColors;
  });

  ipcMain.handle('window:set-document', (event, document: { edited?: unknown; onDisk?: unknown; title?: unknown }) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    const window = BrowserWindow.fromWebContents(event.sender);
    const state = window && documentState.get(window);
    if (!window || !state) return;
    const { edited, onDisk = false, title } = document ?? {};
    if (typeof edited !== 'boolean' || typeof onDisk !== 'boolean' || (title !== null && typeof title !== 'string')) throw new Error('invalid document state');
    state.edited = edited;
    // The File menu enables its project items by these.
    const hasProject = title !== null;
    if (state.hasProject !== hasProject || state.onDisk !== onDisk) {
      Object.assign(state, { hasProject, onDisk });
      void refreshMenu();
    }
    window.setTitle(title ? `${title.slice(0, MAX_TITLE_LENGTH)} — ${APP_TITLE}` : APP_TITLE);
    if (process.platform === 'darwin') window.setDocumentEdited(edited);
  });

  // Edit menu commands on a focused text field (the renderer decides: see menu:command).
  const NATIVE_EDITS = ['undo', 'redo', 'cut', 'copy', 'paste', 'delete', 'selectAll'] as const;
  ipcMain.handle('window:native-edit', (event, edit: unknown) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    const command = NATIVE_EDITS.find(candidate => candidate === edit);
    if (!command) throw new Error('unknown edit command');
    event.sender[command]();
  });

  ipcMain.handle('window:close-confirmed', event => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    const window = BrowserWindow.fromWebContents(event.sender);
    const state = window && documentState.get(window);
    if (!window || !state) return;
    state.closeConfirmed = true;
    if (state.quitAfterClose) app.quit();
    else window.close();
  });

  registerProjectHandlers(isTrustedFrame);
  registerModuleHandlers(isTrustedFrame);
  registerTestEnvHandlers(isTrustedFrame);
  registerDeployHandlers(isTrustedFrame);
  registerHubHandlers(isTrustedFrame);
  registerMcpHandlers(isTrustedFrame);
  // The File menu and the start screen both list recent projects.
  onRecentsChanged(() => {
    void refreshMenu();
    for (const window of BrowserWindow.getAllWindows()) window.webContents.send('window:recents-changed');
  });

  ipcMain.handle('policy:format', (event, source: unknown) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    // Arguments crossing the bridge are untrusted input, even from our own
    // renderer: check the type here rather than handing it to spawn.
    if (typeof source !== 'string') throw new Error('policy source must be a string');
    return formatPolicy(source);
  });

  // The Generated Policy tab's preview: the same compile as a save, nothing written.
  ipcMain.handle('policy:compile', (event, project: unknown) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    if (typeof project !== 'object' || project === null || Array.isArray(project)) throw new Error('project data must be an object');
    return compilePolicy(project);
  });

  // Custom CFEngine blocks' text, checked as the user types.
  ipcMain.handle('policy:lint-custom', (event, blocks: unknown) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    if (!Array.isArray(blocks) || blocks.length > 200) throw new Error('blocks must be a list');
    const texts = blocks.map(block => {
      const { definitions, id, namespace, promises } = (typeof block === 'object' && block !== null ? block : {}) as Record<string, unknown>;
      if ([definitions, id, namespace, promises].some(value => typeof value !== 'string'))
        throw new Error('each block has id, namespace, promises, definitions');
      if ((promises as string).length + (definitions as string).length > 200_000) throw new Error('custom text too long');
      return { definitions, id, namespace, promises } as CustomText;
    });
    return lintCustom(texts);
  });

  // 1 MB is plenty for config/template/script text and keeps a single
  // import from bloating the in-memory project (everything here lands in a
  // Redux field, not a file reference).
  const MAX_IMPORT_BYTES = 1_000_000;

  ipcMain.handle('file:import-text', async event => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    const window = BrowserWindow.fromWebContents(event.sender);
    const result = await (window ? dialog.showOpenDialog(window, { properties: ['openFile'] }) : dialog.showOpenDialog({ properties: ['openFile'] }));
    if (result.canceled || result.filePaths.length === 0) return null;
    const [filePath] = result.filePaths;
    const stats = await fs.stat(filePath);
    if (stats.size > MAX_IMPORT_BYTES) throw new Error(`File is too large (max ${MAX_IMPORT_BYTES / 1_000_000} MB)`);
    const buffer = await fs.readFile(filePath);
    // A NUL byte practically never appears in real text — cheap guard against
    // importing a binary file's garbled bytes straight into a policy field.
    if (buffer.includes(0)) throw new Error('That file looks like it contains binary data, not text');
    return { content: buffer.toString('utf-8'), fileName: basename(filePath) };
  });

  ipcMain.handle('layout:get', async event => {
    if (!isTrustedFrame(event.senderFrame)) return null;
    try {
      const raw = await fs.readFile(layoutSettingsPath(), 'utf-8');
      const parsed = JSON.parse(raw);
      return isLayoutSettings(parsed) ? parsed : null;
    } catch {
      return null;
    }
  });

  ipcMain.handle('layout:set', async (event, settings: unknown) => {
    if (!isTrustedFrame(event.senderFrame)) throw new Error('untrusted sender');
    if (!isLayoutSettings(settings)) throw new Error('invalid layout settings');
    await fs.writeFile(layoutSettingsPath(), JSON.stringify(settings, null, 2));
  });

  // The saved appearance before the first window, so it opens in the right colours.
  void getTheme()
    .catch((): Theme => 'system')
    .then(theme => {
      nativeTheme.themeSource = theme;
      createWindow();
    });
  // The page switches, and the colour behind it while it loads or resizes.
  nativeTheme.on('updated', () =>
    BrowserWindow.getAllWindows().forEach(window => {
      window.setBackgroundColor(windowBackground());
      window.webContents.send('theme:updated', nativeTheme.shouldUseDarkColors);
    })
  );

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

// macOS: a recent project picked from the Dock menu (or a folder dropped on the Dock icon).
app.on('open-file', (event, path) => {
  event.preventDefault();
  if (menuWindow && !menuWindow.isDestroyed()) menuWindow.webContents.send('menu:open-recent', path);
});

// A quit (⌘Q) goes through each window's 'close'; if one asks first, quit again once it is confirmed.
app.on('before-quit', () => {
  quitting = true;
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});
