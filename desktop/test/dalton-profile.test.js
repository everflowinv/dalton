'use strict'

const { test, describe, after } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const vm = require('node:vm')
const Module = require('node:module')
const { EventEmitter } = require('node:events')
const { spawnSync } = require('node:child_process')

const daltonProfile = require('../src/daltonProfile')

const DESKTOP = path.join(__dirname, '..')
const TEMP_DIRS = []

function makeTempDir(prefix) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)))
  TEMP_DIRS.push(dir)
  return dir
}

after(() => {
  for (const dir of TEMP_DIRS) fs.rmSync(dir, { recursive: true, force: true })
})

function createWorkspace(profileName, targetPlatform, { withTrayIcons = true } = {}) {
  const top = makeTempDir('la-dalton-ws-')
  const desktop = path.join(top, 'desktop')
  fs.cpSync(path.join(DESKTOP, 'scripts'), path.join(desktop, 'scripts'), { recursive: true })
  fs.cpSync(path.join(DESKTOP, 'src'), path.join(desktop, 'src'), { recursive: true })
  fs.cpSync(path.join(DESKTOP, 'outage'), path.join(desktop, 'outage'), { recursive: true })
  fs.cpSync(path.join(DESKTOP, 'setup'), path.join(desktop, 'setup'), { recursive: true })
  fs.cpSync(path.join(DESKTOP, '..', 'config', 'dalton', 'clients'), path.join(top, 'config', 'dalton', 'clients'), { recursive: true })
  for (const file of ['electron-builder.yml', 'package.json']) {
    fs.copyFileSync(path.join(DESKTOP, file), path.join(desktop, file))
  }
  fs.mkdirSync(path.join(desktop, 'config'), { recursive: true })
  fs.copyFileSync(path.join(DESKTOP, 'config', 'default.json'), path.join(desktop, 'config', 'default.json'))

  if (withTrayIcons && targetPlatform) {
    const trayDir = path.join(desktop, 'dist', profileName, targetPlatform, 'tray-icons')
    fs.mkdirSync(trayDir, { recursive: true })
    for (const name of ['tray.png', 'tray@2x.png', 'trayTemplate.png', 'trayTemplate@2x.png']) {
      fs.writeFileSync(path.join(trayDir, name), 'png')
    }
  }

  const bin = path.join(top, 'bin')
  fs.mkdirSync(bin)
  const builder = path.join(bin, 'electron-builder')
  fs.writeFileSync(builder, [
    '#!/usr/bin/env node',
    "const at = process.argv.indexOf('--config')",
    "require('node:fs').copyFileSync(process.argv[at + 1], process.env.CAPTURE)",
  ].join('\n'))
  fs.chmodSync(builder, 0o755)
  const emulate = path.join(top, 'emulate.mjs')
  fs.writeFileSync(emulate, [
    "Object.defineProperty(process, 'platform', { value: process.env.EMULATE_PLATFORM || 'darwin' })",
    "Object.defineProperty(process, 'arch', { value: process.env.EMULATE_ARCH || 'arm64' })",
  ].join('\n'))
  return { top, desktop, bin, emulate, buildConfigPath: path.join(desktop, 'config', 'build.json') }
}

/**
 * Loads the copied desktop/src modules inside `ws.desktop` with a minimal
 * electron stub so runtime tests never touch the repository's config/build.json.
 */
function loadIsolatedShell(ws, buildConfig, { serverUrl = null, settings = null } = {}) {
  const srcDir = path.join(ws.desktop, 'src')
  const userData = makeTempDir('la-dalton-ud-')
  const realLoad = Module._load
  const windows = []
  const errorBoxes = []
  const exits = []
  let appName = 'langalpha-desktop'
  const origLoad = realLoad

  fs.writeFileSync(ws.buildConfigPath, JSON.stringify(buildConfig, null, 2))
  if (settings) fs.writeFileSync(path.join(userData, 'settings.json'), JSON.stringify(settings))

  class FakeBrowserWindow extends EventEmitter {
    constructor(options = {}) {
      super()
      this.options = options
      this.loaded = []
      this.destroyed = false
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => this.loaded.at(-1) || '',
        loadURL: (u) => this.loadURL(u),
        setWindowOpenHandler() {},
        navigationHistory: { canGoBack: () => false, canGoForward: () => false, getAllEntries: () => [] },
        send() {},
        executeJavaScript: async () => null,
      })
      windows.push(this)
    }
    static getAllWindows() { return windows.filter((w) => !w.destroyed) }
    static getFocusedWindow() { return null }
    isDestroyed() { return this.destroyed }
    loadURL(u) { this.loaded.push(u); return Promise.resolve() }
    loadFile(f) { this.loaded.push(`file://${f}`); return Promise.resolve() }
    show() {}
    focus() {}
    isMinimized() { return false }
    isFocused() { return false }
    close() { this.destroyed = true; this.emit('closed') }
  }

  const stub = {
    app: {
      getName: () => appName,
      getLocale: () => 'en-US',
      setName: (v) => { appName = v },
      getPath: () => userData,
      getVersion: () => '0.2.0',
      isPackaged: true,
      isReady: () => false,
      setAsDefaultProtocolClient: () => true,
      on() {},
      requestSingleInstanceLock: () => true,
      setAppUserModelId() {},
      setBadgeCount: () => true,
      setUserTasks() {},
      exit: (c) => exits.push(c),
      quit() {},
      whenReady: () => new Promise(() => {}),
    },
    net: { isOnline: () => true, request: () => Object.assign(new EventEmitter(), { end() {}, abort() {} }) },
    shell: { openExternal: async () => {} },
    clipboard: { writeText() {} },
    dialog: { showErrorBox: (title, content) => errorBoxes.push({ title, content }), showMessageBox: async () => ({ response: 0 }) },
    BrowserWindow: FakeBrowserWindow,
    BaseWindow: EventEmitter,
    WebContentsView: class {},
    session: { fromPartition: () => ({ setPermissionRequestHandler() {}, setPermissionCheckHandler() {} }) },
    Tray: EventEmitter,
    nativeImage: { createFromBuffer: () => ({ addRepresentation() {}, setTemplateImage() {} }), createEmpty: () => ({}) },
    powerMonitor: new EventEmitter(),
    autoUpdater: new EventEmitter(),
    nativeTheme: { themeSource: 'system' },
    screen: { getDisplayMatching: () => ({ bounds: { x: 0, y: 0, width: 1440, height: 900 }, workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
    Menu: { buildFromTemplate: (t) => t, setApplicationMenu() {}, getApplicationMenu: () => null },
    ipcMain: { on() {}, handle() {} },
  }

  for (const key of Object.keys(require.cache)) {
    if (key.startsWith(srcDir)) delete require.cache[key]
  }
  Module._load = function (request, parent, isMain) {
    if (request === 'electron') return stub
    if (request === 'ws') return class FakeWs {}
    return origLoad.call(this, request, parent, isMain)
  }
  try {
    const store = require(path.join(srcDir, 'store.js'))
    if (serverUrl) store.set('serverUrl', serverUrl)
    const mod = {
      store,
      config: require(path.join(srcDir, 'config.js')),
      origins: require(path.join(srcDir, 'origins.js')),
      backend: require(path.join(srcDir, 'backend.js')),
      policy: require(path.join(srcDir, 'policy.js')),
      menu: require(path.join(srcDir, 'menu.js')),
      updater: require(path.join(srcDir, 'updater.js')),
      main: require(path.join(srcDir, 'main.js')),
      windows,
      errorBoxes,
      exits,
    }
    return mod
  } finally {
    Module._load = origLoad
  }
}

describe('daltonProfile resolution', () => {
  test('everflow resolves runtime and packaging separately per platform', () => {
    const mac = daltonProfile.resolveProfileBuild('everflow', {
      env: {
        CLIENT_TARGET_PLATFORM: 'mac',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com/',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
        CLIENT_DOWNLOAD_PAGE: 'https://app.example.com/download',
        DESKTOP_UPDATE_FEED: 'https://wrong.example.com/feed',
      },
    })
    assert.deepEqual(mac.runtimeConfig, {
      edition: 'oss',
      clientProfile: 'everflow',
      appName: 'Everflow',
      appId: 'com.everflow.app',
      scheme: 'everflow',
      fixedOrigin: 'https://app.example.com',
      updateMode: 'notify',
      downloadPage: 'https://app.example.com/download',
    })
    assert.equal('updateFeed' in mac.runtimeConfig, false)
    assert.equal('copyright' in mac.runtimeConfig, false)
    assert.equal('packageName' in mac.runtimeConfig, false)
    assert.equal('artifactPrefix' in mac.runtimeConfig, false)
    assert.equal(mac.packaging.updateFeed, 'https://app.example.com/downloads/desktop')
    assert.equal(mac.packaging.packageName, 'everflow-desktop')
    assert.equal(mac.packaging.artifactPrefix, 'Everflow')
    assert.equal(mac.packaging.description, 'Everflow desktop client')
    assert.equal(mac.packaging.homepage, 'https://app.example.com/download')

    const win = daltonProfile.resolveProfileBuild('everflow', {
      env: {
        CLIENT_TARGET_PLATFORM: 'win',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
      },
    })
    assert.equal(win.runtimeConfig.updateMode, 'auto')
    assert.equal(win.packaging.updateFeed, 'https://app.example.com/downloads/desktop')
  })

  test('a fixed origin with a path is refused, not cut to its root', () => {
    assert.throws(() => daltonProfile.resolveProfileBuild('everflow', {
      env: {
        CLIENT_TARGET_PLATFORM: 'win',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com/workspace',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
      },
    }), /without a path/)
  })

  test('core ignores CLIENT_FIXED_ORIGIN because it does not declare fixedOriginRequired', () => {
    const win = daltonProfile.resolveProfileBuild('core', {
      env: {
        CLIENT_TARGET_PLATFORM: 'win',
        CLIENT_FIXED_ORIGIN: 'https://should-be-ignored.example.com',
        DESKTOP_UPDATE_FEED: 'https://wrong.example.com/feed',
      },
    })
    assert.equal(win.runtimeConfig.fixedOrigin, null)
    assert.equal(win.packaging.fixedOrigin, null)
    assert.equal(win.runtimeConfig.updateMode, 'auto')
    assert.notEqual(win.packaging.updateFeed, 'https://wrong.example.com/feed')
  })

  test('fixedOriginRequired is driven by profile declaration, not hardcoded name', () => {
    const profilesDir = makeTempDir('la-profiles-')
    fs.writeFileSync(path.join(profilesDir, 'custom.json'), JSON.stringify({
      profile: 'custom',
      appName: 'CustomApp',
      appId: 'com.custom.app',
      scheme: 'custom',
      packageName: 'custom-desktop',
      artifactPrefix: 'Custom',
      fixedOrigin: null,
      fixedOriginRequired: true,
      updateFeed: 'https://custom.example.com/feed',
      downloadPage: 'https://custom.example.com/download',
    }))
    assert.throws(
      () => daltonProfile.resolveProfileBuild('custom', { profilesDir, env: { CLIENT_TARGET_PLATFORM: 'win' } }),
      /CLIENT_FIXED_ORIGIN is required for profile 'custom'/,
    )
    const ok = daltonProfile.resolveProfileBuild('custom', {
      profilesDir,
      env: { CLIENT_TARGET_PLATFORM: 'win', CLIENT_FIXED_ORIGIN: 'https://custom.example.com' },
    })
    assert.equal(ok.runtimeConfig.fixedOrigin, 'https://custom.example.com')
  })

  test('both mac and win require updateFeed and ignore DESKTOP_UPDATE_FEED', () => {
    assert.throws(
      () => daltonProfile.resolveProfileBuild('everflow', {
        env: {
          CLIENT_TARGET_PLATFORM: 'win',
          CLIENT_FIXED_ORIGIN: 'https://app.example.com',
          DESKTOP_UPDATE_FEED: 'https://wrong.example.com/feed',
        },
      }),
      /CLIENT_UPDATE_FEED is required/,
    )
    assert.throws(
      () => daltonProfile.resolveProfileBuild('everflow', {
        env: {
          CLIENT_TARGET_PLATFORM: 'mac',
          CLIENT_FIXED_ORIGIN: 'https://app.example.com',
          CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
        },
      }),
      /requires CLIENT_DOWNLOAD_PAGE/,
    )
  })

  test('write-build-config.mjs requires CLIENT_TARGET_PLATFORM and writes only into temp workspace', () => {
    const ws = createWorkspace('everflow', 'mac')
    const missingPlatform = spawnSync(process.execPath, [path.join(ws.desktop, 'scripts', 'write-build-config.mjs')], {
      cwd: ws.desktop,
      encoding: 'utf8',
      env: {
        PATH: process.env.PATH,
        HOME: process.env.HOME,
        CLIENT_PROFILE: 'everflow',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
        CLIENT_DOWNLOAD_PAGE: 'https://app.example.com/download',
      },
    })
    assert.equal(missingPlatform.status, 1)
    assert.match(missingPlatform.stderr, /CLIENT_TARGET_PLATFORM is required/)
    assert.equal(fs.existsSync(ws.buildConfigPath), false)

    const ok = spawnSync(process.execPath, [path.join(ws.desktop, 'scripts', 'write-build-config.mjs')], {
      cwd: ws.desktop,
      encoding: 'utf8',
      env: {
        PATH: process.env.PATH,
        HOME: process.env.HOME,
        CLIENT_PROFILE: 'everflow',
        CLIENT_TARGET_PLATFORM: 'mac',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
        CLIENT_DOWNLOAD_PAGE: 'https://app.example.com/download',
      },
    })
    assert.equal(ok.status, 0, ok.stderr)
    const parsed = JSON.parse(fs.readFileSync(ws.buildConfigPath, 'utf8'))
    assert.equal(parsed.clientProfile, 'everflow')
    assert.equal(parsed.updateMode, 'notify')
    assert.equal('updateFeed' in parsed, false)
    assert.equal('packageName' in parsed, false)
    assert.equal('artifactPrefix' in parsed, false)
    assert.equal('copyright' in parsed, false)
  })
})

describe('runtime profile behavior (isolated temp workspace)', () => {
  const everflowRuntime = daltonProfile.resolveProfileBuild('everflow', {
    env: {
      CLIENT_TARGET_PLATFORM: 'mac',
      CLIENT_FIXED_ORIGIN: 'https://app.example.com',
      CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
      CLIENT_DOWNLOAD_PAGE: 'https://app.example.com/download',
    },
  }).runtimeConfig
  const coreRuntime = daltonProfile.resolveProfileBuild('core', {
    env: { CLIENT_TARGET_PLATFORM: 'mac' },
  }).runtimeConfig

  test('everflow skips server picker, defaults appChrome true (platformChrome unchanged), hides Change Server, and strips dead exports', () => {
    const shell = loadIsolatedShell(createWorkspace('everflow', 'mac'), everflowRuntime, {
      serverUrl: 'http://stale.example:9999',
      settings: { stackMode: 'bundled' },
    })
    assert.equal(shell.config.isProfile, true)
    assert.equal(shell.config.isSaas, false)
    assert.equal(shell.config.appName, 'Everflow')
    assert.equal(shell.config.brandName, 'Everflow')
    assert.equal(shell.config.fixedOrigin, 'https://app.example.com')
    assert.equal(shell.config.updateFeed, null)
    for (const dead of ['clientProfile', 'copyright', 'packageName', 'artifactPrefix']) {
      assert.equal(Object.hasOwn(shell.config, dead), false, `dead config export '${dead}' should not exist`)
    }

    assert.deepEqual(shell.backend.choice(), { kind: 'server', origin: 'https://app.example.com' })
    assert.equal(shell.origins.appOrigin(), 'https://app.example.com')
    assert.equal(shell.policy.entryUrl(), 'https://app.example.com')
    assert.equal(shell.store.get('appChrome'), true)
    assert.equal(shell.store.get('platformChrome'), false)
    assert.equal(shell.updater.canPickChannel(), false)

    shell.main.openLaunchWindows()
    assert.equal(shell.windows.length, 1)
    assert.deepEqual(shell.windows[0].loaded, ['https://app.example.com'])

    const menu = shell.menu.buildMenu({
      isSaas: false,
      hideServerPicker: true,
      hasBundledStack: false,
      onChangeServer() {},
      onOpenAccount() {},
      onCheckForUpdates() {},
      onReload() {},
      onBack() {},
      onForward() {},
      onHome() {},
      onOpenInBrowser() {},
    })
    const hasPicker = menu.some((m) => (m.submenu || []).some((i) => /Change Server|Run on This Computer/.test(i.label || '')))
    assert.equal(hasPicker, false)
  })

  test('core keeps server picker without bundled stack and opens framed', () => {
    const shell = loadIsolatedShell(createWorkspace('core', 'mac'), coreRuntime)
    assert.equal(shell.config.isProfile, true)
    assert.equal(shell.config.appName, 'Dalton')
    assert.equal(shell.config.fixedOrigin, null)
    assert.equal(shell.backend.hasStack(), false)
    assert.equal(shell.backend.choice(), null)
    assert.equal(shell.policy.entryUrl(), null)
    assert.equal(shell.store.get('appChrome'), false)
  })

  test('startup error box uses profile appName from build.json', () => {
    const ws = createWorkspace('everflow', 'mac')
    fs.writeFileSync(ws.buildConfigPath, JSON.stringify({
      edition: 'oss',
      clientProfile: 'everflow',
      appName: 'Everflow',
      appId: 'com.everflow.app',
      scheme: 'everflow',
      updateMode: 'notify',
    }))
    // Trigger index.js directly against the broken config inside the isolated workspace.
    const srcDir = path.join(ws.desktop, 'src')
    const origLoad = Module._load
    const errorBoxes = []
    const exits = []
    Module._load = function (request, parent, isMain) {
      if (request === 'electron') {
        return {
          app: { exit: (c) => exits.push(c) },
          dialog: { showErrorBox: (t, c) => errorBoxes.push({ title: t, content: c }) },
        }
      }
      return origLoad.call(this, request, parent, isMain)
    }
    try {
      for (const key of Object.keys(require.cache)) {
        if (key.startsWith(srcDir)) delete require.cache[key]
      }
      require(path.join(srcDir, 'index.js'))
    } finally {
      Module._load = origLoad
    }
    assert.equal(errorBoxes.length, 1)
    assert.equal(errorBoxes[0].title, 'Everflow cannot start')
    assert.deepEqual(exits, [1])
  })

  test('setup page hides developer hint and uses brand copy with real location/URLSearchParams', async () => {
    const script = fs.readFileSync(path.join(DESKTOP, 'setup', 'setup.js'), 'utf8')
    const elements = new Map()
    const element = (id) => {
      if (!elements.has(id)) {
        elements.set(id, {
          id, hidden: id === 'back', dataset: {}, listeners: {}, textContent: '', value: '', placeholder: '',
          addEventListener(type, fn) { this.listeners[type] = fn },
          replaceChildren() {}, focus() {}, select() {},
        })
      }
      return elements.get(id)
    }
    const document = { title: 'LangAlpha', getElementById: element, createElement: () => ({ dataset: {} }) }
    vm.runInNewContext(script, {
      document,
      words: (key) => key,
      COPY: { addressMissing: 'addressMissing' },
      location: { search: '?brand=Dalton' },
      URLSearchParams,
      window: {
        langalphaSetup: {
          stackStatus: () => Promise.resolve({ available: false, view: null }),
          current: () => Promise.resolve(null),
          onStackChange() {},
        },
      },
      setTimeout, clearTimeout,
    })
    await new Promise((r) => setImmediate(r))
    assert.equal(document.title, 'Dalton')
    assert.equal(element('server-hint').hidden, true)
    assert.equal(element('url').placeholder, 'https://app.example.com')
    element('test').listeners.click()
    await new Promise((r) => setImmediate(r))
    assert.equal(element('status').textContent, 'addressMissing')
  })

  test('profile copy names the brand and drops developer hints, in both languages', () => {
    const load = (config) => {
      const mod = { exports: {} }
      vm.runInNewContext(fs.readFileSync(path.join(DESKTOP, 'src', 'daltonCopy.js'), 'utf8'), {
        module: mod, require: (id) => (id === './config' ? config : require(path.join(DESKTOP, 'src', id))),
      })
      return mod.exports.profileCopy({
        'en-US': require('../src/locales/en-US.json'),
        'zh-CN': require('../src/locales/zh-CN.json'),
      })
    }
    const fixed = load({ isProfile: true, brandName: 'Everflow', fixedOrigin: 'https://app.example.com' })
    assert.equal(fixed['en-US'].outage['own-unreachable'].title, 'Cannot reach Everflow')
    assert.equal(fixed['zh-CN'].outage['own-unreachable'].title, '无法连接 Everflow')
    assert.equal(fixed['en-US'].update.ready, 'Everflow {{version}} is ready to install.')
    assert.doesNotMatch(JSON.stringify(fixed), /LangAlpha/)

    const core = load({ isProfile: true, brandName: 'Dalton', fixedOrigin: null })
    assert.equal(core['en-US'].setup.serverTitle, 'Connect to Dalton')
    for (const language of ['en-US', 'zh-CN']) {
      for (const reason of ['own-unreachable', 'own-server-error']) {
        assert.equal(core[language].outage[reason].hint, undefined)
        assert.doesNotMatch(core[language].outage[reason].lede, /docker compose|stack/i)
      }
      assert.doesNotMatch(core[language].address.notWebApp, /localhost/)
    }

    const upstream = load({ isProfile: false, brandName: 'LangAlpha', fixedOrigin: null })
    assert.deepEqual(upstream['en-US'], require('../src/locales/en-US.json'))
  })
})

describe('build.mjs profile packaging', () => {
  test('fails without CLIENT_TARGET_PLATFORM even when --win is passed', {
    skip: process.platform === 'win32' && 'the stand-in builder is a POSIX script',
  }, () => {
    const ws = createWorkspace('core', 'win')
    const capture = path.join(ws.top, 'captured.yml')
    const run = spawnSync(process.execPath, ['--import', ws.emulate, 'scripts/build.mjs', '--win', 'nsis', '--x64'], {
      cwd: ws.desktop,
      encoding: 'utf8',
      env: {
        PATH: `${ws.bin}${path.delimiter}${process.env.PATH}`,
        HOME: process.env.HOME,
        CAPTURE: capture,
        CLIENT_PROFILE: 'core',
      },
    })
    assert.equal(run.status, 1)
    assert.match(run.stderr, /CLIENT_TARGET_PLATFORM is required/)
    assert.equal(fs.existsSync(capture), false)
  })

  test('resolves everflow mac config with separate output dir, extraMetadata branding, ad-hoc signing, and branded outage.html', {
    skip: process.platform === 'win32' && 'the stand-in builder is a POSIX script',
  }, () => {
    const ws = createWorkspace('everflow', 'mac')
    const capture = path.join(ws.top, 'captured.yml')
    spawnSync(process.execPath, ['--import', ws.emulate, 'scripts/build.mjs', '--mac', 'dmg', '--arm64', '--x64'], {
      cwd: ws.desktop,
      encoding: 'utf8',
      env: {
        PATH: `${ws.bin}${path.delimiter}${process.env.PATH}`,
        HOME: process.env.HOME,
        CAPTURE: capture,
        EMULATE_PLATFORM: 'darwin',
        EMULATE_ARCH: 'arm64',
        CLIENT_PROFILE: 'everflow',
        CLIENT_TARGET_PLATFORM: 'mac',
        CLIENT_VERSION: '0.2.0',
        CLIENT_FIXED_ORIGIN: 'https://app.example.com',
        CLIENT_UPDATE_FEED: 'https://app.example.com/downloads/desktop',
        CLIENT_DOWNLOAD_PAGE: 'https://app.example.com/download',
        DESKTOP_UPDATE_FEED: 'https://wrong.example.com/feed',
      },
    })
    assert.ok(fs.existsSync(capture), 'build.mjs handed electron-builder no config')
    const yml = fs.readFileSync(capture, 'utf8')
    assert.match(yml, /^appId: com\.everflow\.app$/m)
    assert.match(yml, /^productName: Everflow$/m)
    assert.match(yml, /^copyright: Everflow$/m)
    assert.match(yml, /^ {2}name: everflow-desktop$/m)
    assert.match(yml, /^ {2}version: "0\.2\.0"$/m)
    assert.match(yml, /^ {2}description: "Everflow desktop client"$/m)
    assert.match(yml, /^ {2}homepage: "https:\/\/app\.example\.com\/download"$/m)
    assert.match(yml, /^ {4}name: "Everflow"$/m)
    assert.match(yml, /^artifactName: Everflow-\$\{version\}-\$\{arch\}\.\$\{ext\}$/m)
    assert.match(yml, /^ {2}output: dist\/everflow\/mac$/m)
    assert.match(yml, /^ {2}identity: "-"$/m)
    assert.match(yml, /^ {2}hardenedRuntime: false$/m)
    assert.match(yml, /^ {2}sign: false$/m)
    assert.match(yml, /^ {2}writeUpdateInfo: true$/m)
    assert.match(yml, /^toolsets:\n {2}nsis: "1\.2\.1"$/m)
    assert.match(yml, /"!src\/stack\/\*\*"/)
    assert.match(yml, /from: "dist\/everflow\/mac\/tray-icons"/)
    assert.match(yml, /from: "dist\/everflow\/mac\/outage"/)
    assert.match(yml, /from: "dist\/everflow\/mac\/setup"/)
    assert.match(yml, /url: "https:\/\/app\.example\.com\/downloads\/desktop"/)
    assert.doesNotMatch(yml, /wrong\.example\.com/)
    assert.doesNotMatch(yml, /langalpha-helper/)
    assert.doesNotMatch(yml, /^extraResources:/m)

    const brandedOutage = fs.readFileSync(path.join(ws.desktop, 'dist', 'everflow', 'mac', 'outage', 'outage.html'), 'utf8')
    assert.match(brandedOutage, /<title>Everflow<\/title>/)
    assert.doesNotMatch(brandedOutage, /LangAlpha/)
  })

  test('resolves core win config in dist/core/win without fixedOrigin', {
    skip: process.platform === 'win32' && 'the stand-in builder is a POSIX script',
  }, () => {
    const ws = createWorkspace('core', 'win')
    const capture = path.join(ws.top, 'captured.yml')
    spawnSync(process.execPath, ['--import', ws.emulate, 'scripts/build.mjs', '--win', 'nsis', '--x64'], {
      cwd: ws.desktop,
      encoding: 'utf8',
      env: {
        PATH: `${ws.bin}${path.delimiter}${process.env.PATH}`,
        HOME: process.env.HOME,
        CAPTURE: capture,
        EMULATE_PLATFORM: 'darwin',
        EMULATE_ARCH: 'arm64',
        CLIENT_PROFILE: 'core',
        CLIENT_TARGET_PLATFORM: 'win',
        CLIENT_FIXED_ORIGIN: 'https://should-be-ignored.example.com',
      },
    })
    assert.ok(fs.existsSync(capture))
    const yml = fs.readFileSync(capture, 'utf8')
    assert.match(yml, /^appId: io\.dalton\.core$/m)
    assert.match(yml, /^productName: Dalton$/m)
    assert.match(yml, /^ {2}output: dist\/core\/win$/m)
    assert.match(yml, /from: "dist\/core\/win\/tray-icons"/)
    assert.match(yml, /from: "dist\/core\/win\/outage"/)
    assert.match(yml, /"!setup\/setup\.html"/)
    assert.match(yml, /from: "dist\/core\/win\/setup"/)
    assert.doesNotMatch(yml, /should-be-ignored/)

    const mark = (html) => html.match(/<svg class="mark"[\s\S]*?<\/svg>/)[0]
    const source = fs.readFileSync(path.join(ws.desktop, 'setup', 'setup.html'), 'utf8')
    const branded = fs.readFileSync(path.join(ws.desktop, 'dist', 'core', 'win', 'setup', 'setup.html'), 'utf8')
    assert.match(branded, /<title>Dalton<\/title>/)
    assert.notEqual(mark(branded), mark(source))
    assert.equal(branded.replace(mark(branded), mark(source)).replace('Dalton', 'LangAlpha'), source)
  })
})
