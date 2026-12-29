import assert from 'node:assert/strict'
import { test } from 'node:test'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { installRunSubmissions } from '../integrations/conexus/run-submissions.mjs'

const { default: Fastify } = await import(new URL('../build/conexus/node_modules/fastify/fastify.js', import.meta.url))
const slug = 'alphalab-research-agent'
const token = 'workspace-secret'
const auth = { authorization: `Bearer ${token}` }
const pause = ms => new Promise(resolve => setTimeout(resolve, ms))

/** The production hooks around a stand-in for the Host's own create route. */
async function host(path, { limit, respond } = {}) {
  const app = Fastify({ logger: false })
  const created = []
  app.post(`/api/public/harnesses/${slug}/runs`, async (request, reply) => {
    if (request.headers.authorization !== `Bearer ${token}`) return reply.code(401).send({ error: { code: 'local_host_error' } })
    const id = `run-${created.length + 1}`
    created.push(id)
    if (respond) return respond(reply, id)
    await pause(1)
    return reply.code(202).send({ run: { id, status: 'queued' }, accessToken: `${id}-token` })
  })
  await installRunSubmissions(app, { slug, token, path, limit })
  await app.ready()
  const submit = key => app.inject({ method: 'POST', url: `/api/public/harnesses/${slug}/runs`, headers: { ...auth, 'idempotency-key': key }, payload: {} })
  const lookup = async (key, since) => (await app.inject({
    method: 'GET', url: `/api/alphalab/submissions/${key}${since ? `?since=${encodeURIComponent(since)}` : ''}`, headers: auth,
  })).json()
  return { app, created, submit, lookup }
}

async function ledger() {
  const directory = await mkdtemp(join(tmpdir(), 'run-submissions-'))
  return { path: join(directory, 'secrets', 'run-submissions.json'), done: () => rm(directory, { recursive: true, force: true }) }
}

test('concurrent submissions are all acknowledged and all survive a restart', async () => {
  const { path, done } = await ledger()
  try {
    const first = await host(path)
    const keys = Array.from({ length: 8 }, (_, index) => `key-${index}`)
    const responses = await Promise.all(keys.map(first.submit))
    assert.deepEqual(responses.map(response => response.statusCode), keys.map(() => 202))
    await first.app.close()
    const restarted = await host(path)
    for (const [index, key] of keys.entries()) {
      const answer = await restarted.lookup(key)
      assert.equal(answer.state, 'accepted', key)
      assert.equal(answer.run.id, responses[index].json().run.id)
    }
    assert.equal(restarted.created.length, 0)
    await restarted.app.close()
  } finally { await done() }
})

// An API only makes an attempt while the Host is running, so each attempt time follows its start.
test('a key evicted from the ledger is never reported as unseen', async () => {
  const { path, done } = await ledger()
  try {
    const first = await host(path, { limit: 3 })
    await pause(2)
    const attempted = new Date().toISOString()
    await first.submit('oldest')
    for (const key of ['b', 'c', 'd']) { await pause(2); await first.submit(key) }
    await first.app.close()
    const restarted = await host(path, { limit: 3 })
    assert.deepEqual(await restarted.lookup('oldest', attempted), { known: false, authoritative: false })
    await pause(2)
    // An attempt that began after every eviction could not have been evicted.
    assert.deepEqual(await restarted.lookup('fresh', new Date().toISOString()), { known: false, authoritative: true })
    assert.deepEqual(await restarted.lookup('fresh'), { known: false, authoritative: false }, 'no attempt time, no vouching')
    await restarted.app.close()
  } finally { await done() }
})

test('lost or legacy records vouch for nothing before the Host started keeping them', async () => {
  const { path, done } = await ledger()
  try {
    const first = await host(path)
    await pause(2)
    const attempted = new Date().toISOString()
    await first.submit('accepted-then-lost')
    await first.app.close()
    await rm(path)
    await pause(2)
    const restarted = await host(path)
    assert.deepEqual(await restarted.lookup('accepted-then-lost', attempted), { known: false, authoritative: false })
    await restarted.app.close()

    await writeFile(path, JSON.stringify({ legacy: { run: { id: 'run-legacy' }, accessToken: 't' } }))
    const upgraded = await host(path)
    assert.equal((await upgraded.lookup('legacy')).run.id, 'run-legacy', 'old replies still replay')
    assert.equal((await upgraded.lookup('other', attempted)).authoritative, false)
    await upgraded.app.close()
  } finally { await done() }
})

test('a refusal leaves the key free, and an interrupted acceptance blocks it', async () => {
  const { path, done } = await ledger()
  try {
    const refusing = await host(path, { respond: reply => reply.code(429).send({ error: { code: 'local_host_error' } }) })
    await pause(2)
    const attempted = new Date().toISOString()
    assert.equal((await refusing.submit('refused')).statusCode, 429)
    await pause(2)
    assert.deepEqual(await refusing.lookup('refused', attempted), { known: false, authoritative: true })
    await refusing.app.close()

    let release
    const stalled = await host(path, { respond: () => new Promise(resolve => { release = resolve }) })
    const pending = stalled.submit('interrupted')
    while (!(await readFile(path, 'utf8')).includes('interrupted')) await pause(2)
    // The Host dies here. Whether it created the Run is unknown, so the key stays blocked.
    const restarted = await host(path)
    assert.deepEqual(await restarted.lookup('interrupted', attempted), { known: true, state: 'undetermined' })
    const again = await restarted.submit('interrupted')
    assert.equal(again.statusCode, 409)
    assert.equal(again.json().error.code, 'submission_unconfirmed')
    assert.equal(restarted.created.length, 0)
    release()
    await pending.catch(() => undefined)
    await Promise.all([stalled.app.close(), restarted.app.close()])
  } finally { await done() }
})

test('the ledger stays readable only by its owner', { skip: process.platform === 'win32' }, async () => {
  const { path, done } = await ledger()
  try {
    const first = await host(path)
    await first.submit('k')
    const { stat } = await import('node:fs/promises')
    assert.equal((await stat(path)).mode & 0o077, 0)
    await first.app.close()
  } finally { await done() }
})
