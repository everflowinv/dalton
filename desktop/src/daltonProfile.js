'use strict'

const fs = require('node:fs')
const path = require('node:path')

const DESKTOP_ROOT = path.join(__dirname, '..')
const PROFILES_DIR = path.join(DESKTOP_ROOT, '..', 'config', 'dalton', 'clients')
const ASSETS_DIR = path.join(PROFILES_DIR, 'assets')
const BUILD_CONFIG_PATH = path.join(DESKTOP_ROOT, 'config', 'build.json')

const PROFILE_NAME_RE = /^[a-z][a-z0-9-]*$/
const SCHEME_RE = /^[a-z][a-z0-9+.-]*$/
const SEMVER_RE = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/
// macOS installs an update only from a build signed with a Developer ID, which
// these builds are not; Windows installs an unsigned one.
const UPDATE_MODE = { mac: 'notify', win: 'auto', linux: 'notify' }

const REQUIRED_FIELDS = [
  'profile',
  'appName',
  'appId',
  'scheme',
  'packageName',
  'artifactPrefix',
]

function normalizePlatform(platform) {
  const raw = String(platform || '').trim().toLowerCase()
  if (raw === 'darwin' || raw === 'mac' || raw === 'macos') return 'mac'
  if (raw === 'win32' || raw === 'win' || raw === 'windows') return 'win'
  if (raw === 'linux') return 'linux'
  throw new Error(`client profile: unsupported target platform '${platform}'`)
}

function requireTargetPlatform(env = process.env) {
  const raw = nonEmpty(env.CLIENT_TARGET_PLATFORM)
  if (!raw) {
    throw new Error(
      'client profile: CLIENT_TARGET_PLATFORM is required; run scripts/dalton/clients/build_desktop.sh <profile> <mac|win>',
    )
  }
  return normalizePlatform(raw)
}

function assertProfileName(profileName) {
  const name = String(profileName || '').trim()
  if (!PROFILE_NAME_RE.test(name)) {
    throw new Error(`client profile: invalid profile name '${profileName}'`)
  }
  return name
}

function validateOrigin(value, label) {
  let parsed
  try {
    parsed = new URL(value)
  } catch {
    throw new Error(`client profile: ${label}='${value}' is not a valid URL`)
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`client profile: ${label}='${value}' must be an http:// or https:// origin`)
  }
  if (parsed.username || parsed.password) {
    throw new Error(`client profile: ${label} must be an origin only, without a username or password`)
  }
  if (parsed.pathname !== '/' || parsed.search || parsed.hash) {
    throw new Error(`client profile: ${label}='${value}' must be the server's root address, without a path`)
  }
  return parsed.origin
}

function validateHttpUrl(value, label) {
  let parsed
  try {
    parsed = new URL(value)
  } catch {
    throw new Error(`client profile: ${label}='${value}' is not a valid URL`)
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`client profile: ${label}='${value}' must be an http:// or https:// page`)
  }
  return parsed.href
}

function validateVersion(value) {
  const v = String(value || '').trim()
  if (!v) return null
  if (!SEMVER_RE.test(v)) {
    throw new Error(`client profile: CLIENT_VERSION='${value}' is not a valid semver version`)
  }
  return v
}

function readProfile(profileName, { profilesDir = PROFILES_DIR } = {}) {
  const name = assertProfileName(profileName)
  const file = path.join(profilesDir, `${name}.json`)
  let raw
  try {
    raw = JSON.parse(fs.readFileSync(file, 'utf8'))
  } catch (err) {
    if (err.code === 'ENOENT') {
      throw new Error(`client profile: profile '${name}' not found at ${file}`)
    }
    throw new Error(`client profile: ${path.basename(file)} is unreadable: ${err.message}`)
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error(`client profile: ${path.basename(file)} must contain a JSON object`)
  }
  for (const field of REQUIRED_FIELDS) {
    if (raw[field] === undefined || raw[field] === null || raw[field] === '') {
      throw new Error(`client profile: ${path.basename(file)} is missing required field '${field}'`)
    }
  }
  if (raw.profile !== name) {
    throw new Error(`client profile: ${path.basename(file)} declares profile '${raw.profile}', expected '${name}'`)
  }
  if (typeof raw.scheme !== 'string' || !SCHEME_RE.test(raw.scheme)) {
    throw new Error(`client profile: invalid scheme '${raw.scheme}' in ${path.basename(file)}`)
  }
  return raw
}

function nonEmpty(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed || null
}

/**
 * Resolves a Dalton client profile merged with build-time environment overrides
 * into separate runtime (written to build.json) and packaging metadata objects.
 *
 * `fixedOriginRequired` is declared in the profile JSON: profiles that require a
 * fixed server fail without CLIENT_FIXED_ORIGIN, while profiles without it
 * ignore CLIENT_FIXED_ORIGIN so they always show the server picker.
 *
 * `updateFeed` is required on every platform and returned only under `packaging`
 * so the runtime always reads the baked `app-update.yml` written from this value.
 */
function resolveProfileBuild(profileName, {
  env = process.env,
  targetPlatform,
  profilesDir = PROFILES_DIR,
} = {}) {
  const raw = readProfile(profileName, { profilesDir })
  const platform = targetPlatform ? normalizePlatform(targetPlatform) : requireTargetPlatform(env)

  const fixedOriginRequired = raw.fixedOriginRequired === true
  const fixedOriginRaw = fixedOriginRequired
    ? (nonEmpty(env.CLIENT_FIXED_ORIGIN) ?? nonEmpty(raw.fixedOrigin))
    : null
  const updateFeed = nonEmpty(env.CLIENT_UPDATE_FEED) ?? nonEmpty(raw.updateFeed)
  const downloadPageRaw = nonEmpty(env.CLIENT_DOWNLOAD_PAGE) ?? nonEmpty(raw.downloadPage)

  const fixedOrigin = fixedOriginRaw ? validateOrigin(fixedOriginRaw, 'CLIENT_FIXED_ORIGIN') : null
  const downloadPage = downloadPageRaw ? validateHttpUrl(downloadPageRaw, 'CLIENT_DOWNLOAD_PAGE') : null
  const updateMode = UPDATE_MODE[platform]

  if (fixedOriginRequired && !fixedOrigin) {
    throw new Error(`client profile: CLIENT_FIXED_ORIGIN is required for profile '${raw.profile}'`)
  }

  if (!updateFeed) {
    throw new Error(`client profile: CLIENT_UPDATE_FEED is required for profile '${raw.profile}' on '${platform}'`)
  }

  if (updateMode === 'notify' && !downloadPage) {
    throw new Error(`client profile: updateMode 'notify' for '${platform}' requires CLIENT_DOWNLOAD_PAGE`)
  }

  const runtimeConfig = {
    edition: 'oss',
    clientProfile: raw.profile,
    appName: raw.appName,
    appId: raw.appId,
    scheme: raw.scheme,
    fixedOrigin,
    updateMode,
  }
  if (downloadPage) runtimeConfig.downloadPage = downloadPage

  const packaging = {
    profile: raw.profile,
    targetPlatform: platform,
    appName: raw.appName,
    appId: raw.appId,
    scheme: raw.scheme,
    packageName: raw.packageName,
    artifactPrefix: raw.artifactPrefix,
    updateFeed,
    downloadPage,
    fixedOrigin,
    updateMode,
    homepage: downloadPage || fixedOrigin || updateFeed,
    description: `${raw.appName} desktop client`,
  }

  return { runtimeConfig, packaging }
}

function isProfileConfig(cfg) {
  return Boolean(cfg && typeof cfg.clientProfile === 'string' && cfg.clientProfile.trim())
}

function profileAssetsDir(profileName, { assetsDir = ASSETS_DIR } = {}) {
  const name = assertProfileName(profileName)
  return path.join(assetsDir, name)
}

function profileOutputDir(profileName, targetPlatform, { desktopRoot = DESKTOP_ROOT } = {}) {
  const name = assertProfileName(profileName)
  const platform = normalizePlatform(targetPlatform)
  return path.join(desktopRoot, 'dist', name, platform)
}

function profileTrayIconsDir(profileName, targetPlatform, { desktopRoot = DESKTOP_ROOT } = {}) {
  return path.join(profileOutputDir(profileName, targetPlatform, { desktopRoot }), 'tray-icons')
}

function profileOutageDir(profileName, targetPlatform, { desktopRoot = DESKTOP_ROOT } = {}) {
  return path.join(profileOutputDir(profileName, targetPlatform, { desktopRoot }), 'outage')
}

/**
 * Reads the packaged profile's appName directly from config/build.json before
 * config.js runs, so a startup crash dialog uses the right product name.
 */
function readBuildBrandName(buildConfigPath = BUILD_CONFIG_PATH) {
  try {
    const parsed = JSON.parse(fs.readFileSync(buildConfigPath, 'utf8'))
    if (isProfileConfig(parsed) && typeof parsed.appName === 'string' && parsed.appName.trim()) {
      return parsed.appName.trim()
    }
  } catch {
    // Missing or unreadable build.json falls back to the upstream brand name.
  }
  return 'LangAlpha'
}

module.exports = {
  DESKTOP_ROOT,
  PROFILES_DIR,
  ASSETS_DIR,
  BUILD_CONFIG_PATH,
  UPDATE_MODE,
  normalizePlatform,
  requireTargetPlatform,
  assertProfileName,
  validateOrigin,
  validateHttpUrl,
  validateVersion,
  readProfile,
  resolveProfileBuild,
  isProfileConfig,
  profileAssetsDir,
  profileOutputDir,
  profileTrayIconsDir,
  profileOutageDir,
  readBuildBrandName,
}
