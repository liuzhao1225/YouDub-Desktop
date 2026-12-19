/** Package the YouDub Electron desktop application using electron-builder. */
import { execFileSync, spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, readdirSync, rmSync } from 'node:fs'
import { access, chmod, copyFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join, relative, resolve } from 'node:path'
import { appVersion } from './release-version.mjs'
import { desktopUpdateConfig, hashFile, writeUpdateFeed } from './desktop-update-feed.mjs'

const root = resolve(import.meta.dirname, '..')
const desktopDir = join(root, 'apps/desktop')
const output = join(root, 'dist')
const cacheDir = join(root, '.cache/package')

const desktopPkg = JSON.parse(await readFile(join(desktopDir, 'package.json'), 'utf8'))
if (desktopPkg.version !== appVersion) {
  throw new Error(`apps/desktop/package.json version (${desktopPkg.version}) differs from root version (${appVersion})`)
}

const desktopRequire = createRequire(join(desktopDir, 'package.json'))
const { build, Platform, Arch } = desktopRequire('electron-builder')

async function generateWindowsIco() {
  const sharp = createRequire(join(root, 'apps/web/package.json'))('sharp')
  const sizes = [16, 32, 48, 64, 128, 256]
  const images = await Promise.all(
    sizes.map((size) => sharp(join(desktopDir, 'icon.svg')).resize(size, size).png().toBuffer()),
  )
  const header = Buffer.alloc(6 + images.length * 16)
  header.writeUInt16LE(1, 2)
  header.writeUInt16LE(images.length, 4)
  let offset = header.length
  for (const [index, png] of images.entries()) {
    const at = 6 + index * 16
    const size = sizes[index]
    header[at] = header[at + 1] = size === 256 ? 0 : size
    header.writeUInt16LE(1, at + 4)
    header.writeUInt16LE(32, at + 6)
    header.writeUInt32LE(png.length, at + 8)
    header.writeUInt32LE(offset, at + 12)
    offset += png.length
  }
  const winCache = join(root, '.cache/windows')
  await mkdir(winCache, { recursive: true })
  const icoPath = join(winCache, 'YouDub.ico')
  await writeFile(icoPath, Buffer.concat([header, ...images]))
  return icoPath
}

async function downloadVerified(urls, dest, expectedSha256) {
  let lastErr
  for (const url of urls) {
    try {
      const res = await fetch(url)
      if (!res.ok) throw new Error(`HTTP ${res.status} downloading ${url}`)
      const buf = Buffer.from(await res.arrayBuffer())
      if (expectedSha256) {
        const digest = createHash('sha256').update(buf).digest('hex')
        if (digest !== expectedSha256) {
          throw new Error(`SHA-256 mismatch for ${url}: expected ${expectedSha256}, got ${digest}`)
        }
      }
      await writeFile(dest, buf)
      return
    } catch (err) {
      lastErr = err
    }
  }
  throw lastErr ?? new Error('Download failed')
}

function findFileRecursive(dir, targetName) {
  if (!existsSync(dir)) return null
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory() && !entry.name.startsWith('.')) {
      const hit = findFileRecursive(full, targetName)
      if (hit) return hit
    } else if (entry.isFile() && entry.name === targetName) {
      return full
    }
  }
  return null
}

function extractTarGz(archivePath, destDir) {
  const tarBin =
    process.platform === 'win32' &&
    existsSync(join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'tar.exe'))
      ? join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'tar.exe')
      : 'tar'
  execFileSync(
    tarBin,
    [
      '-xzf',
      relative(cacheDir, archivePath).replace(/\\/g, '/'),
      '--strip-components=1',
      '-C',
      relative(cacheDir, destDir).replace(/\\/g, '/'),
    ],
    { cwd: cacheDir, stdio: 'inherit' },
  )
}

const win = process.platform === 'win32'
const targetArch = win || process.arch !== 'arm64' ? Arch.x64 : Arch.arm64
const platformKey = `${process.platform}-${Arch[targetArch]}`
const uvTargets = {
  'darwin-arm64': 'aarch64-apple-darwin',
  'darwin-x64': 'x86_64-apple-darwin',
  'win32-x64': 'x86_64-pc-windows-msvc',
  'linux-arm64': 'aarch64-unknown-linux-gnu',
  'linux-x64': 'x86_64-unknown-linux-gnu',
}

function matchesUv(bin, version) {
  if (!bin || !existsSync(bin)) return false
  const result = spawnSync(bin, ['--version'], { encoding: 'utf8' })
  return result.status === 0 && result.stdout.trim().split(/\s+/)[1] === version
}

async function stageUv(dir, bin, version) {
  rmSync(dir, { recursive: true, force: true })
  await mkdir(dir, { recursive: true })
  const override = process.env.YOUDUB_UV_BIN
  if (override) {
    if (!matchesUv(override, version)) throw new Error(`YOUDUB_UV_BIN must provide uv ${version}`)
    await copyFile(override, bin)
  } else {
    const triple = uvTargets[platformKey]
    const file = `uv-${triple}.${win ? 'zip' : 'tar.gz'}`
    const archive = join(cacheDir, file)
    await downloadVerified([`https://github.com/astral-sh/uv/releases/download/${version}/${file}`], archive)
    if (win) {
      execFileSync('powershell', ['-NoProfile', '-Command', `Expand-Archive -Path '${archive}' -DestinationPath '${dir}' -Force`], { stdio: 'inherit' })
      const extracted = findFileRecursive(dir, 'uv.exe')
      if (extracted && extracted !== bin) await copyFile(extracted, bin)
    } else {
      extractTarGz(archive, dir)
    }
  }
  if (!win) await chmod(bin, 0o755)
  if (!matchesUv(bin, version)) throw new Error(`Expected bundled uv ${version} for ${platformKey}`)
}

async function prepareBundledRuntime() {
  const manifest = JSON.parse(await readFile(join(root, 'backend/app/manifests/setup-runtime.json'), 'utf8'))
  const pySpec = manifest.python?.[platformKey]
  const pythonVersion = pySpec?.path.match(/^cpython-(\d+\.\d+\.\d+)\+/)?.[1]
  const uvVersion = manifest.uv?.version
  if (!pythonVersion || !pySpec.sha256 || !uvVersion || !uvTargets[platformKey]) {
    throw new Error(`Incomplete runtime manifest for ${platformKey}`)
  }
  const reqBase = join(root, 'backend/requirements/base.txt')
  const fingerprint = JSON.stringify({
    platformKey, uvVersion, python: pySpec.path, pythonSha256: pySpec.sha256,
    requirementsSha256: await hashFile(reqBase, 'sha256', 'hex'),
  })
  const stamp = join(cacheDir, 'runtime-inputs.json')
  const stagedUvDir = join(cacheDir, 'uv-runtime')
  const stagedUvBin = join(stagedUvDir, win ? 'uv.exe' : 'uv')
  const stagedPythonDir = join(cacheDir, 'python-runtime')
  const stagedPythonBin = join(stagedPythonDir, win ? 'python.exe' : 'bin/python3')
  const expectedMachine = {
    'darwin-arm64': 'arm64',
    'darwin-x64': 'x86_64',
    'linux-arm64': 'aarch64',
    'linux-x64': 'x86_64',
    'win32-x64': 'amd64',
  }[platformKey]
  const check = ['-I', '-c', [
    'import sys, platform',
    'import fastapi, uvicorn, httpx, pydantic, multipart, sentencex, PIL, dotenv, packaging',
    'actual = (sys.platform, platform.machine().lower(), platform.python_version())',
    'expected = (sys.argv[1], sys.argv[2], sys.argv[3])',
    'if actual != expected: raise RuntimeError(f"Expected {expected}, got {actual}")',
  ].join('\n'), process.platform, expectedMachine, pythonVersion]
  const staged = { stagedPythonDir, stagedUvDir }
  if (existsSync(stamp) && await readFile(stamp, 'utf8') === fingerprint &&
      matchesUv(stagedUvBin, uvVersion) && spawnSync(stagedPythonBin, check, { stdio: 'ignore' }).status === 0) {
    return staged
  }

  // Never publish a cache hit for an interrupted staging run.
  rmSync(stamp, { force: true })
  await stageUv(stagedUvDir, stagedUvBin, uvVersion)
  const archive = join(cacheDir, pySpec.path)
  if (!existsSync(archive) || await hashFile(archive, 'sha256', 'hex') !== pySpec.sha256) {
    await downloadVerified([pySpec.url, ...(pySpec.mirrors || [])], archive, pySpec.sha256)
  }
  rmSync(stagedPythonDir, { recursive: true, force: true })
  await mkdir(stagedPythonDir, { recursive: true })
  extractTarGz(archive, stagedPythonDir)
  if (!win) execFileSync('chmod', ['-R', 'u+rwX,go+rX', stagedPythonDir], { stdio: 'inherit' })

  const pipArgs = ['pip', 'install', '--python', stagedPythonBin, '--system', '--break-system-packages', '-r', reqBase]
  let installed = spawnSync(stagedUvBin, pipArgs, { cwd: root, stdio: 'inherit' })
  if (installed.status !== 0) {
    installed = spawnSync(stagedUvBin, [...pipArgs, '--index-url', 'https://pypi.tuna.tsinghua.edu.cn/simple'], { cwd: root, stdio: 'inherit' })
  }
  if (installed.status !== 0) throw installed.error ?? new Error('Failed to install base Python dependencies into bundled runtime')
  execFileSync(stagedPythonBin, check, { stdio: 'inherit' })
  await writeFile(stamp, fingerprint)
  return staged
}

if (process.argv.includes('--installers-only')) {
  if (process.platform !== 'win32') {
    throw new Error('macOS distribution uses the signed and notarized release step.')
  }
  const builderConfig = JSON.parse(await readFile(join(cacheDir, 'builder.json'), 'utf8'))
  await build({
    projectDir: desktopDir,
    prepackaged: join(output, 'win-unpacked'),
    targets: Platform.WINDOWS.createTarget(['zip'], Arch.x64),
    config: builderConfig,
  })
  await generateWindowsIco()
  const compiler =
    process.env.YOUDUB_ISCC ||
    join(process.env['ProgramFiles(x86)'] || 'C:/Program Files (x86)', 'Inno Setup 6/ISCC.exe')
  await access(compiler)
  execFileSync(
    compiler,
    [`/DAppVersion=${appVersion}`, `/DRepoRoot=${root}`, join(desktopDir, 'windows/installer.iss')],
    { stdio: 'inherit' },
  )
  await writeUpdateFeed(output, appVersion, 'win32')
} else {
  if (!process.argv.includes('--skip-build')) {
    const npmCmd = win ? 'npm.cmd' : 'npm'
    for (const args of [
      ['--prefix', 'apps/web', 'run', 'build'],
      ['--prefix', 'apps/desktop', 'run', 'build'],
    ]) {
      const res = spawnSync(npmCmd, args, { cwd: root, stdio: 'inherit', shell: win })
      if (res.status !== 0) process.exit(res.status ?? 1)
    }
  }

  for (const required of [
    join(root, 'apps/web/dist/index.html'),
    join(desktopDir, 'dist/main.js'),
    join(desktopDir, 'dist/preload.cjs'),
  ]) {
    if (!existsSync(required)) {
      throw new Error(`Required build output missing: ${required}`)
    }
  }

  await mkdir(cacheDir, { recursive: true })
  const { stagedPythonDir, stagedUvDir } = await prepareBundledRuntime()
  const sharp = createRequire(join(root, 'apps/web/package.json'))('sharp')
  const iconPng = join(cacheDir, 'youdub-icon.png')
  await sharp(join(desktopDir, 'icon.svg')).resize(1024, 1024).png().toFile(iconPng)
  const winIcon = process.platform === 'win32' ? await generateWindowsIco() : iconPng

  const baseCommit =
    process.env.GITHUB_SHA ||
    execFileSync('git', ['rev-parse', 'HEAD'], { cwd: root, encoding: 'utf8' }).trim()
  const buildMetaPath = join(cacheDir, 'build.json')
  await writeFile(buildMetaPath, JSON.stringify({ version: appVersion, baseCommit }, null, 2) + '\n')

  const updateConfigPath = join(cacheDir, 'app-update.yml')
  await writeFile(updateConfigPath, JSON.stringify(desktopUpdateConfig, null, 2) + '\n')

  const extraResources = [
    {
      from: join(root, 'backend'),
      to: 'backend',
      filter: ['**/*', '!**/__pycache__/**', '!**/.pytest_cache/**', '!tests/**'],
    },
    { from: join(root, 'apps/web/dist'), to: 'web-dist' },
    {
      from: stagedPythonDir,
      to: 'python',
      filter: ['**/*', '!**/__pycache__/**', '!**/*.pyc'],
    },
    { from: stagedUvDir, to: 'uv' },
    { from: buildMetaPath, to: 'build.json' },
    { from: updateConfigPath, to: 'app-update.yml' },
  ]
  if (existsSync(join(root, 'submodule'))) {
    extraResources.push({
      from: join(root, 'submodule'),
      to: 'submodule',
      filter: ['**/*', '!**/.git/**', '!**/__pycache__/**'],
    })
  }
  for (const [srcName, destName] of [
    ['pyproject.toml', 'pyproject.toml'],
    ['requirements.txt', 'requirements.txt'],
    ['LICENSE', 'LICENSE-YouDub.txt'],
    ['THIRD_PARTY_NOTICES.md', 'THIRD_PARTY_NOTICES.md'],
  ]) {
    const srcPath = join(root, srcName)
    if (existsSync(srcPath)) extraResources.push({ from: srcPath, to: destName })
  }

  const targetPlatform =
    process.platform === 'darwin'
      ? Platform.MAC
      : process.platform === 'win32'
        ? Platform.WINDOWS
        : Platform.LINUX
  const config = {
    appId: 'com.youdub.desktop',
    productName: 'YouDub',
    directories: { app: desktopDir, output },
    electronVersion: desktopRequire('electron/package.json').version,
    asar: false,
    npmRebuild: false,
    electronLanguages: ['en', 'en-US', 'zh-CN', 'ja'],
    files: ['package.json', 'dist/**/*', '!**/*.map'],
    extraResources,
    mac: {
      category: 'public.app-category.video',
      minimumSystemVersion: '14.0',
      identity: '-',
      icon: iconPng,
      artifactName: 'YouDub-${version}-macOS-${arch}.${ext}',
    },
    win: {
      icon: winIcon,
      artifactName: 'YouDub-${version}-windows-${arch}.${ext}',
    },
    publish: null,
  }

  await writeFile(join(cacheDir, 'builder.json'), JSON.stringify(config, null, 2) + '\n')
  await build({
    projectDir: desktopDir,
    targets: targetPlatform.createTarget(['dir'], targetArch),
    config,
  })
}
