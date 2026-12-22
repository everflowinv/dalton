/**
 * What `make-release-index.mjs --extended` adds to the index:
 *   - `files`: per-platform `{ file, size, sha256 }` matching `artifacts`
 *   - `android`: `{ versionName, versionCode, url, sha256, size }` when an `.apk` exists
 */
import { createHash } from 'node:crypto'
import {
  closeSync,
  openSync,
  readSync,
  readdirSync,
  statSync,
} from 'node:fs'
import path from 'node:path'

const HASH_CHUNK_BYTES = 1024 * 1024

export function isExtendedMode(argv = process.argv) {
  return argv.includes('--extended')
}

function listFilesByBasename(dir) {
  const map = new Map()
  const walk = (current) => {
    for (const entry of readdirSync(current)) {
      const full = path.join(current, entry)
      if (current === dir && entry === 'versions') continue
      let st
      try {
        st = statSync(full)
      } catch {
        continue
      }
      if (st.isDirectory()) {
        walk(full)
      } else if (st.isFile()) {
        const base = path.basename(full)
        if (map.has(base) && map.get(base) !== full) {
          throw new Error(`[index] duplicate filename '${base}' found under ${dir}`)
        }
        map.set(base, full)
      }
    }
  }
  walk(dir)
  return map
}

function fileInfo(fullPath) {
  const size = statSync(fullPath).size
  const hash = createHash('sha256')
  const fd = openSync(fullPath, 'r')
  try {
    const buf = Buffer.allocUnsafe(HASH_CHUNK_BYTES)
    let bytesRead
    while ((bytesRead = readSync(fd, buf, 0, HASH_CHUNK_BYTES, null)) > 0) {
      hash.update(bytesRead === HASH_CHUNK_BYTES ? buf : buf.subarray(0, bytesRead))
    }
  } finally {
    closeSync(fd)
  }
  return { size, sha256: hash.digest('hex') }
}

function findApkBasename(fileMap, dir) {
  const matches = [...fileMap.keys()].filter((name) => name.endsWith('.apk'))
  if (matches.length > 1) {
    throw new Error(`[index] ${matches.length} APK candidates in ${dir}: ${matches.join(', ')}`)
  }
  return matches[0] || null
}

export function hasExtendedArtifact(dir, argv = process.argv) {
  if (!isExtendedMode(argv)) return false
  const fileMap = listFilesByBasename(dir)
  return findApkBasename(fileMap, dir) !== null
}

/**
 * Match mobile/android/buildSrc/src/main/kotlin/ClientBuildConfig.kt deriveVersionCode:
 * strip leading 'v' and any '-...' / '+...' suffix, then major*1000000 + minor*1000 + patch.
 */
export function deriveVersionCode(version) {
  const core = String(version).replace(/^v/, '').split(/[-+]/, 1)[0]
  const match = /^([0-9]+)\.([0-9]+)\.([0-9]+)$/.exec(core)
  if (!match) {
    throw new Error(`[index] cannot derive Android versionCode from version '${version}' (expected X.Y.Z or X.Y.Z-suffix)`)
  }
  return Number(match[1]) * 1000000 + Number(match[2]) * 1000 + Number(match[3])
}

export function augmentReleaseIndex(index, { dir, argv = process.argv }) {
  if (!isExtendedMode(argv)) return index
  const fileMap = listFilesByBasename(dir)

  const files = {}
  for (const [key, filename] of Object.entries(index.artifacts || {})) {
    const fullPath = fileMap.get(filename)
    if (!fullPath) {
      throw new Error(`[index] artifact '${filename}' for ${key} not found under ${dir}`)
    }
    const { size, sha256 } = fileInfo(fullPath)
    files[key] = { file: filename, size, sha256 }
  }
  index.files = files

  const apkName = findApkBasename(fileMap, dir)
  if (apkName) {
    const { size, sha256 } = fileInfo(fileMap.get(apkName))
    index.android = {
      versionName: index.version,
      versionCode: deriveVersionCode(index.version),
      url: apkName,
      sha256,
      size,
    }
  }

  return index
}
