import { spawnSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const TRAY_ICON_FILES = ['tray.png', 'tray@2x.png', 'trayTemplate.png', 'trayTemplate@2x.png']

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ))
}

async function loadProfileModule() {
  return (await import('../src/daltonProfile.js')).default
}

/**
 * Generates build.json for a Dalton client profile build, failing closed when
 * CLIENT_TARGET_PLATFORM, required fixedOrigin, updateFeed, or downloadPage
 * is missing or invalid.
 */
export async function writeProfileBuildConfig({ targetPath, feedProblem, env = process.env }) {
  const daltonProfile = await loadProfileModule()
  const profileName = (env.CLIENT_PROFILE || '').trim()
  let resolved
  try {
    resolved = daltonProfile.resolveProfileBuild(profileName, { env })
  } catch (err) {
    console.error(`[config] ${err.message}`)
    process.exit(1)
  }
  const problem = feedProblem(resolved.packaging.updateFeed)
  if (problem) {
    console.error(`[config] CLIENT_UPDATE_FEED='${resolved.packaging.updateFeed}' ${problem}`)
    process.exit(1)
  }
  const { runtimeConfig } = resolved
  fsWriteJson(targetPath, runtimeConfig)
  console.log([
    `[config] profile=${runtimeConfig.clientProfile}`,
    `platform=${resolved.packaging.targetPlatform}`,
    `edition=${runtimeConfig.edition}`,
    runtimeConfig.fixedOrigin && `fixedOrigin=${runtimeConfig.fixedOrigin}`,
    `updates=${runtimeConfig.updateMode}`,
  ].filter(Boolean).join(' '))
  return resolved
}

function fsWriteJson(targetPath, data) {
  mkdirSync(path.dirname(targetPath), { recursive: true })
  writeFileSync(targetPath, `${JSON.stringify(data, null, 2)}\n`)
}

/**
 * Produces a profile-branded outage.html so the LangAlpha SVG mark, <title>,
 * and <h1> are never flashed before outage.js runs.
 */
export function renderBrandedOutageHtml({ sourceHtml, appName, glyphSvg }) {
  const safeName = escapeHtml(appName)
  const markSvg = glyphSvg
    .replace(/stroke="black"/g, 'stroke="currentColor"')
    .replace(/<svg\b([^>]*)>/, (_whole, attrs) => {
      const cleaned = attrs
        .replace(/\s+(?:width|height|class|aria-hidden)="[^"]*"/g, '')
        .trim()
      return `<svg class="mark" aria-hidden="true"${cleaned ? ` ${cleaned}` : ''}>`
    })

  let html = sourceHtml
  if (!html.includes('<title>LangAlpha</title>')) {
    throw new Error('outage.html no longer contains <title>LangAlpha</title>')
  }
  if (!html.includes('<h1 id="title">Can\'t reach LangAlpha</h1>')) {
    throw new Error('outage.html no longer contains the default heading')
  }
  if (!/<svg class="mark"[\s\S]*?<\/svg>/.test(html)) {
    throw new Error('outage.html no longer contains the inline .mark SVG')
  }
  if (!html.includes('<script src="./outage.js"></script>')) {
    throw new Error('outage.html no longer contains <script src="./outage.js"></script>')
  }
  html = html
    .replace('<title>LangAlpha</title>', () => `<title>${safeName}</title>`)
    .replace('<h1 id="title">Can\'t reach LangAlpha</h1>', () => `<h1 id="title">Cannot reach ${safeName}</h1>`)
    .replace(/<svg class="mark"[\s\S]*?<\/svg>/, () => markSvg)
    .replace(
      '<script src="./outage.js"></script>',
      () => '<script src="./dalton-outage.js"></script>\n<script src="./outage.js"></script>',
    )
  return html
}

/**
 * Resolves profile packaging inputs and applies all profile-specific edits to
 * electron-builder.yml via the caller's `replace` helper.
 */
export async function prepareProfileBuild({ root, env = process.env, feedProblem, replace, signing = false }) {
  const profileName = (env.CLIENT_PROFILE || '').trim()
  if (!profileName) return null

  const daltonProfile = await loadProfileModule()
  let resolved
  let clientVersion
  try {
    resolved = daltonProfile.resolveProfileBuild(profileName, { env })
    clientVersion = daltonProfile.validateVersion((env.CLIENT_VERSION || '').trim())
  } catch (err) {
    console.error(`[build] ${err.message}`)
    process.exit(1)
  }

  const { packaging } = resolved
  const problem = feedProblem(packaging.updateFeed)
  if (problem) {
    console.error(`[build] CLIENT_UPDATE_FEED='${packaging.updateFeed}' ${problem}`)
    process.exit(1)
  }

  const adhocSigning = packaging.targetPlatform === 'mac' && !signing
  if (adhocSigning) {
    // electron-builder 26 treats `identity: null` as completely unsigned; `"-"`
    // applies a free ad-hoc signature. Disable hardenedRuntime so macOS library
    // validation does not block Electron's frameworks without a Developer ID.
    replace(/^ {2}identity: null\r?$/m, '  identity: "-"', 'identity: null')
    replace(/^ {2}hardenedRuntime: true\r?$/m, '  hardenedRuntime: false', 'hardenedRuntime: true')
    replace(/^ {2}sign: true\r?$/m, '  sign: false', 'dmg.sign: true')
    replace(/^ {2}writeUpdateInfo: false\r?$/m, '  writeUpdateInfo: true', 'dmg.writeUpdateInfo: false')
    console.log('[build] ad-hoc signing enabled (identity: "-", hardenedRuntime: false)')
  }

  const metaLines = [
    `  name: ${packaging.packageName}`,
    ...(clientVersion ? [`  version: ${JSON.stringify(clientVersion)}`] : []),
    `  description: ${JSON.stringify(packaging.description)}`,
    `  homepage: ${JSON.stringify(packaging.homepage)}`,
    '  author:',
    `    name: ${JSON.stringify(packaging.appName)}`,
  ]
  replace(/^appId: ai\.langalpha\.desktop\.oss\r?$/m, () => `appId: ${packaging.appId}`, 'appId')
  replace(/^productName: LangAlpha OSS\r?$/m, () => `productName: ${packaging.appName}`, 'productName')
  replace(/^copyright: LangAlpha\r?$/m, () => `copyright: ${packaging.appName}`, 'copyright')
  replace(/^ {2}- name: LangAlpha OSS\r?$/m, () => `  - name: ${packaging.appName}`, 'protocol name')
  replace(/^ {6}- langalpha-oss\r?$/m, () => `      - ${packaging.scheme}`, 'protocol scheme')
  replace(/^ {2}name: langalpha-desktop-oss\r?$/m, () => metaLines.join('\n'), 'package name')
  replace(
    /^artifactName: LangAlpha\$\{EDITION_TAG\}-\$\{version\}-\$\{arch\}\.\$\{ext\}\r?$/m,
    () => `artifactName: ${packaging.artifactPrefix}-\${version}-\${arch}.\${ext}`,
    'artifactName',
  )

  // electron-builder's default NSIS ships an Intel-only makensis for macOS;
  // this bundle has an Apple silicon one, so a Mac without Rosetta can build.
  replace(/^nsis:\r?$/m, () => 'toolsets:\n  nsis: "1.2.1"\n\nnsis:', 'nsis toolset')

  const trayDir = daltonProfile.profileTrayIconsDir(profileName, packaging.targetPlatform, { desktopRoot: root })
  for (const name of TRAY_ICON_FILES) {
    if (!existsSync(path.join(trayDir, name))) {
      console.error(`[build] missing profile tray icon ${path.relative(root, path.join(trayDir, name))}; run scripts/make-tray-icons.mjs`)
      process.exit(1)
    }
  }
  const relTrayDir = path.relative(root, trayDir).split(path.sep).join('/')
  replace(
    /^ {2}- resources\/tray\*\.png\r?$/m,
    () => `  - from: ${JSON.stringify(relTrayDir)}\n    to: resources\n    filter:\n      - "tray*.png"`,
    'tray icons',
  )

  const outageSource = path.join(root, 'outage', 'outage.html')
  const glyphSource = path.join(daltonProfile.profileAssetsDir(profileName), 'glyph.svg')
  const outageScriptSource = path.join(here, 'dalton-outage.js')
  const outageOutDir = daltonProfile.profileOutageDir(profileName, packaging.targetPlatform, { desktopRoot: root })
  mkdirSync(outageOutDir, { recursive: true })
  const brandedHtml = renderBrandedOutageHtml({
    sourceHtml: readFileSync(outageSource, 'utf8'),
    appName: packaging.appName,
    glyphSvg: readFileSync(glyphSource, 'utf8'),
  })
  writeFileSync(path.join(outageOutDir, 'outage.html'), brandedHtml)
  copyFileSync(outageScriptSource, path.join(outageOutDir, 'dalton-outage.js'))
  const relOutageDir = path.relative(root, outageOutDir).split(path.sep).join('/')
  replace(
    /^ {2}- outage\/\*\*\/\*\r?$/m,
    () => `  - outage/**/*\n  - "!outage/outage.html"\n  - from: ${JSON.stringify(relOutageDir)}\n    to: outage\n    filter:\n      - "outage.html"\n      - "dalton-outage.js"`,
    'outage files',
  )

  return {
    profileName,
    outputKey: `${profileName}/${packaging.targetPlatform}`,
    identity: {
      appId: packaging.appId,
      productName: packaging.appName,
      scheme: packaging.scheme,
    },
    feed: packaging.updateFeed,
    clientVersion,
    adhocSigning,
  }
}

export function verifyAdhocMacApps({ root, apps }) {
  for (const app of apps) {
    const rel = path.relative(root, app)
    const info = spawnSync('codesign', ['-dv', app], { encoding: 'utf8' })
    const details = `${info.stdout || ''}\n${info.stderr || ''}`
    if (!details.includes('Signature=adhoc')) {
      console.error(`[build] ad-hoc signing was requested but ${rel} is not ad-hoc signed`)
      console.error(details.trim())
      process.exit(1)
    }
    console.log(`[build] ad-hoc signed and verified: ${rel}`)
  }
}

export async function resolveTrayIconInputs({ env = process.env, desktopRoot }) {
  const profileName = (env.CLIENT_PROFILE || '').trim()
  if (!profileName) return null
  const daltonProfile = await loadProfileModule()
  const targetPlatform = daltonProfile.requireTargetPlatform(env)
  const assetsDir = daltonProfile.profileAssetsDir(profileName)
  return {
    outDir: daltonProfile.profileTrayIconsDir(profileName, targetPlatform, { desktopRoot }),
    glyphSvg: readFileSync(path.join(assetsDir, 'glyph.svg'), 'utf8').replace(/stroke-width="3"/g, 'stroke-width="4.4"'),
    squircleSvg: readFileSync(path.join(assetsDir, 'icon.svg'), 'utf8').replace(/stroke-width="3"/g, 'stroke-width="4"'),
    trim: true,
  }
}

export async function renderTrayIconPipeline(pipeline, size, { trim = false } = {}) {
  const transparent = { r: 0, g: 0, b: 0, alpha: 0 }
  if (!trim) return pipeline.resize(size, size, { fit: 'contain', background: transparent })
  const inner = Math.max(1, Math.round(size * 0.88))
  const padX = size - inner
  const padLeft = Math.floor(padX / 2)
  return pipeline
    .trim()
    .resize(inner, inner, { fit: 'contain', background: transparent })
    .extend({
      top: padLeft,
      left: padLeft,
      bottom: padX - padLeft,
      right: padX - padLeft,
      background: transparent,
    })
}
