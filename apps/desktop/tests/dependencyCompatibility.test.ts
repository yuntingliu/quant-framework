import assert from 'node:assert/strict'
import { createReadStream } from 'node:fs'
import { mkdtemp, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { pipeline } from 'node:stream/promises'
import test from 'node:test'
import { createGzip } from 'node:zlib'

const require = createRequire(import.meta.url)

test('Electron packaging tools can exchange Info.plist XML through CommonJS', () => {
  const info = {
    CFBundleDisplayName: 'AlphaLab & 研究',
    CFBundleURLTypes: [{ CFBundleURLSchemes: ['alphalab'] }],
    NSHighResolutionCapable: true,
  }
  const builder = createRequire(require.resolve('app-builder-lib'))('plist')
  const xml = builder.build(info)
  for (const consumer of ['@electron/universal', '@electron/osx-sign']) {
    const plist = createRequire(require.resolve(consumer))('plist')
    assert.deepEqual(plist.parse(xml), info, consumer)
    assert.deepEqual(builder.parse(plist.build(info)), info, consumer)
  }
})

test('desktop packaging and node-gyp can create and extract header archives', async (t) => {
  const builderTar = createRequire(require.resolve('app-builder-lib'))('tar')
  const gypTar = createRequire(require.resolve('node-gyp'))('tar')
  const dir = await mkdtemp(path.join(tmpdir(), 'alphalab-tar-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const source = path.join(dir, 'source')
  const unpacked = path.join(dir, 'unpacked')
  const localHeaders = path.join(dir, 'local-headers')
  const headers = path.join(dir, 'headers')
  const file = path.join(dir, 'headers.tar')
  for (const destination of [source, unpacked, localHeaders, headers]) await mkdir(destination)
  await writeFile(path.join(source, 'node.h'), 'header')
  await writeFile(path.join(source, 'notes.txt'), 'notes')
  await builderTar.create({ cwd: source, file, prefix: 'node', portable: true }, ['.'])
  await builderTar.extract({ file, cwd: unpacked, strip: 1 })
  assert.equal(await readFile(path.join(unpacked, 'notes.txt'), 'utf8'), 'notes')

  const options = {
    strip: 1, filter: (name: string) => name.endsWith('.h'),
    onwarn: (code: string, message: string) => assert.fail(`${code}: ${message}`),
  }
  await gypTar.extract({ ...options, cwd: localHeaders, file })
  assert.deepEqual(await readdir(localHeaders), ['node.h'])
  await pipeline(createReadStream(file), createGzip(), gypTar.extract({ ...options, cwd: headers }))
  assert.deepEqual(await readdir(headers), ['node.h'])
  assert.equal(await readFile(path.join(headers, 'node.h'), 'utf8'), 'header')
})

test('patched matcher supports legacy CommonJS and modern ESM consumers', async () => {
  const legacy = require('minimatch')
  const modern = await import('minimatch')
  assert.equal(legacy('src/main.ts', '**/*.ts'), true)
  assert.equal(legacy('src/main.js', '**/*.ts'), false)
  assert.equal(modern.minimatch('src/main.ts', '**/*.ts'), true)
  assert.equal(new modern.Minimatch('**/*.ts').match('src/main.ts'), true)
  assert.deepEqual(legacy.match(['a.ts', 'a.js'], '*.ts'), ['a.ts'])

  // Resolve from actual consumers, so a broken nested override cannot silently
  // pass just because importing the root dependency works.
  for (const consumer of [
    '@electron/asar', 'dir-compare', 'glob', 'filelist',
    'eslint', '@eslint/config-array', '@eslint/eslintrc',
    'vscode-languageclient', '@electron/universal', 'app-builder-lib',
  ]) {
    const fromConsumer = createRequire(require.resolve(consumer))
    const matcher = fromConsumer('minimatch')
    assert.equal(matcher('src/main.ts', '**/*.ts'), true, consumer)
    assert.equal(new matcher.Minimatch('**/*.ts').match('src/main.js'), false, consumer)
  }
})

test('ASAR discovery, archive extraction and native-file unpacking work', async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), 'alphalab-asar-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const source = path.join(dir, 'source')
  await mkdir(path.join(source, 'nested'), { recursive: true })
  await writeFile(path.join(source, 'nested', 'main.js'), 'export const value = 42')
  await writeFile(path.join(source, 'addon.node'), 'native fixture')
  await writeFile(path.join(source, '.config'), 'hidden fixture')
  const glob = require('glob')
  assert.deepEqual(glob.sync('**/*.js', { cwd: source }), ['nested/main.js'])
  assert.deepEqual(glob.sync('nested/@(main|other).js', { cwd: source }), ['nested/main.js'])
  assert.equal(glob.sync('*', { cwd: source }).includes('.config'), false)
  assert.equal(glob.sync('*', { cwd: source, dot: true }).includes('.config'), true)
  const asar = require('@electron/asar')
  const archive = path.join(dir, 'app.asar')
  await asar.createPackageWithOptions(source, archive, { unpack: '*.node' })
  assert.equal(asar.extractFile(archive, path.join('nested', 'main.js')).toString(), 'export const value = 42')
  assert.equal(asar.extractFile(archive, '.config').toString(), 'hidden fixture')
  assert.equal(asar.statFile(archive, 'addon.node').unpacked, true)
  assert.equal(await readFile(path.join(`${archive}.unpacked`, 'addon.node'), 'utf8'), 'native fixture')
})

test('directory comparison honors include and exclude globs', async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), 'alphalab-compare-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const left = path.join(dir, 'left')
  const right = path.join(dir, 'right')
  for (const side of [left, right]) {
    await mkdir(side)
    await writeFile(path.join(side, 'main.js'), 'same')
    await writeFile(path.join(side, 'skip.js'), side)
    await writeFile(path.join(side, 'notes.txt'), side)
  }
  const { compare } = require('dir-compare')
  assert.equal((await compare(left, right, { compareContent: true })).same, false)
  const filtered = await compare(left, right, {
    compareContent: true, includeFilter: '*.js', excludeFilter: 'skip.*',
  })
  assert.equal(filtered.same, true)
  assert.equal(filtered.equal, 1)
})
