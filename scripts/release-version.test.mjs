import test from 'node:test'
import assert from 'node:assert/strict'
import { parseReleaseTag, resolveRelease, validateReleaseVersion } from './release-version.mjs'

test('parseReleaseTag classifies stable and prerelease tags', () => {
  assert.deepEqual(parseReleaseTag('v0.1.4'), {
    tag: 'v0.1.4',
    version: '0.1.4',
    channel: 'stable',
  })
  assert.deepEqual(parseReleaseTag('v0.1.4-rc.1'), {
    tag: 'v0.1.4-rc.1',
    version: '0.1.4',
    channel: 'prerelease',
  })
  assert.deepEqual(parseReleaseTag('v1.2.0-beta.12'), {
    tag: 'v1.2.0-beta.12',
    version: '1.2.0',
    channel: 'prerelease',
  })
  assert.deepEqual(parseReleaseTag('v0.1.4-alpha.3'), {
    tag: 'v0.1.4-alpha.3',
    version: '0.1.4',
    channel: 'prerelease',
  })
})

test('parseReleaseTag rejects malformed or unsupported tags', () => {
  for (const invalid of ['', '0.1.4', 'v0.1.4-rc.0', 'v0.1.4-nightly', 'v01.1.4', 'v0.1.4-rc1', 'v0.1']) {
    assert.throws(() => parseReleaseTag(invalid))
  }
})

test('resolveRelease and validateReleaseVersion enforce base version and channel alignment', () => {
  assert.equal(validateReleaseVersion('0.1.4'), '0.1.4')
  assert.deepEqual(resolveRelease('0.1.4', 'v0.1.4', { channel: 'stable' }), {
    tag: 'v0.1.4',
    version: '0.1.4',
    channel: 'stable',
  })
  assert.deepEqual(resolveRelease('0.1.4', 'v0.1.4-rc.1', { channel: 'prerelease' }), {
    tag: 'v0.1.4-rc.1',
    version: '0.1.4',
    channel: 'prerelease',
  })
  assert.equal(validateReleaseVersion('0.1.4', 'v0.1.4'), '0.1.4')
  assert.equal(validateReleaseVersion('0.1.4', 'v0.1.4-rc.1'), '0.1.4')

  assert.throws(() => validateReleaseVersion('0.1.4-rc.1'), /stable major\.minor\.patch/)
  assert.throws(() => validateReleaseVersion('0.1.4', 'v0.1.5'), /must match package\.json version/)
  assert.throws(() => validateReleaseVersion('0.1.4', 'v0.1.5-rc.1'), /must match package\.json version/)
  assert.throws(() => validateReleaseVersion('0.1.4', 'v0.1.4', { channel: 'prerelease' }), /belongs to channel "stable"/)
  assert.throws(() => validateReleaseVersion('0.1.4', 'v0.1.4-rc.1', { channel: 'stable' }), /belongs to channel "prerelease"/)
  assert.throws(() => validateReleaseVersion('0.1.4', 'v0.1.4', { channel: 'nightly' }), /Unsupported release channel/)
})
