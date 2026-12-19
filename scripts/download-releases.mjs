import { readFile, writeFile } from 'node:fs/promises'
import { pathToFileURL } from 'node:url'
import { desktopAssetName, desktopPlatforms, desktopRepository } from './desktop-update-feed.mjs'

function releasePlatforms(item, repository, latest) {
  const assets = item.assets.filter(asset => asset.state === 'uploaded' && asset.size > 0)
  const version = item.tag_name.slice(1)
  const base = `${repository}/releases/download/${item.tag_name}/`
  function pair(name, alias = false) {
    const files = [name, name + '.sha256'].map(file => assets.find(asset => asset.name === file))
    if (files.some(file => !file)) return undefined
    for (const file of files) {
      if (file.browser_download_url !== base + file.name) {
        throw new Error(`Unexpected ${alias ? 'latest ' : ''}asset URL: ${file.name}`)
      }
    }
    const url = (alias ? `${repository}/releases/latest/download/` : base) + name
    return { url, checksum: url + '.sha256' }
  }

  return Object.entries(desktopPlatforms).flatMap(([platform, { id, name, requirements }]) => {
    // Keep the ZIP fields for v0.0.4 Windows clients, which validate their exact filename.
    const file = desktopAssetName(platform, 'download', version)
    const download = pair(file)
    if (!download) return []
    const result = { id, name, requirements, file, ...download }
    if (platform === 'win32') {
      const installer = pair(desktopAssetName(platform, 'update', version))
      if (installer) result.installer = installer
    }
    if (latest) {
      const stable = pair(desktopAssetName(platform, 'download'), true)
      if (stable) {
        result.latest = stable
        if (result.installer) stable.installer = pair(desktopAssetName(platform, 'update'), true)
      }
    }
    return [result]
  })
}

export function downloadReleases(releases, latestTag, repo = desktopRepository) {
  const repository = `https://github.com/${repo}`
  if (!/^v\d+\.\d+\.\d+$/.test(latestTag)) throw new Error('GitHub latest release must be a stable version tag.')
  const published = releases.flat().filter(item => !item.draft && !item.prerelease && /^v\d+\.\d+\.\d+$/.test(item.tag_name))
  const downloads = published.map(item => ({
    version: item.tag_name,
    url: `${repository}/releases/tag/${item.tag_name}`,
    platforms: releasePlatforms(item, repository, item.tag_name === latestTag),
  })).filter(item => item.platforms.length).sort((a, b) => b.version.slice(1).localeCompare(a.version.slice(1), 'en', { numeric: true }))
  const latestIndex = downloads.findIndex(item => item.version === latestTag)
  if (downloads.length && latestIndex < 0) throw new Error(`GitHub latest release has no published desktop assets: ${latestTag}`)
  if (latestIndex > 0) downloads.unshift(...downloads.splice(latestIndex, 1))
  if (downloads.length) downloads[0].isLatest = true
  return downloads
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const latest = JSON.parse(await readFile(process.argv[3], 'utf8'))
  const releases = downloadReleases(JSON.parse(await readFile(process.argv[2], 'utf8')), latest.tag_name, process.env.GITHUB_REPOSITORY || desktopRepository)
  if (!releases.length) throw new Error('No published desktop release with checksums.')
  await writeFile(new URL('../site/releases.json', import.meta.url), JSON.stringify(releases, null, 2) + '\n')
}
