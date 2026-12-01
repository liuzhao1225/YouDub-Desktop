import { readFileSync } from 'node:fs'

const STABLE_VERSION_RE = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/
const PRERELEASE_TAG_RE = /^v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))-(?:rc|beta|alpha)\.(?:[1-9]\d*)$/

export function parseReleaseTag(tag) {
  if (typeof tag !== 'string' || !tag.trim()) {
    throw new Error('Release tag is required.')
  }
  if (tag.startsWith('v') && STABLE_VERSION_RE.test(tag.slice(1))) {
    return { tag, version: tag.slice(1), channel: 'stable' }
  }
  const pre = PRERELEASE_TAG_RE.exec(tag)
  if (pre) {
    return { tag, version: pre[1], channel: 'prerelease' }
  }
  throw new Error(
    `Invalid release tag "${tag}". Expected vX.Y.Z for stable or vX.Y.Z-(rc|beta|alpha).N for prerelease.`,
  )
}

export function resolveRelease(version, tag, options = {}) {
  if (typeof version !== 'string' || !STABLE_VERSION_RE.test(version)) {
    throw new Error('Application version must be a stable major.minor.patch version.')
  }
  const parsed = parseReleaseTag(tag)
  if (parsed.version !== version) {
    throw new Error(`Release tag "${tag}" must match package.json version "${version}".`)
  }
  if (options.channel !== undefined) {
    if (options.channel !== 'stable' && options.channel !== 'prerelease') {
      throw new Error(`Unsupported release channel "${options.channel}".`)
    }
    if (parsed.channel !== options.channel) {
      throw new Error(
        `Release tag "${tag}" belongs to channel "${parsed.channel}", not "${options.channel}".`,
      )
    }
  }
  return parsed
}

export function validateReleaseVersion(version, tag, options = {}) {
  if (tag !== undefined) {
    return resolveRelease(version, tag, options).version
  }
  if (typeof version !== 'string' || !STABLE_VERSION_RE.test(version)) {
    throw new Error('Application version must be a stable major.minor.patch version.')
  }
  return version
}

export const appVersion = validateReleaseVersion(
  JSON.parse(readFileSync(new URL('../package.json', import.meta.url))).version,
)
