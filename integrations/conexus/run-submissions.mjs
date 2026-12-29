import { mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'
import { createHash, timingSafeEqual } from 'node:crypto'

const KEY = /^[A-Za-z0-9._:~-]{1,420}$/
const digest = value => createHash('sha256').update(value).digest()
const authorized = (request, token) =>
  timingSafeEqual(digest(request.headers.authorization ?? ''), digest(`Bearer ${token}`))
const moment = value => {
  const parsed = Date.parse(value ?? '')
  return Number.isFinite(parsed) ? parsed : null
}

/**
 * Make Run creation idempotent without changing the pinned core.
 *
 * The Host returns a Run's access token exactly once, so an acknowledgement lost
 * after acceptance would otherwise strand a billed Run with nobody able to read it.
 * A repeated key gets the original reply. The file outlives a Host restart because a
 * key forgotten there would let the same message start a second Run.
 *
 * "Never seen" is only said when the ledger can vouch for it: it has been kept
 * continuously since before the caller's attempt, and nothing it evicted since then
 * could have been that attempt. Otherwise the answer is not authoritative.
 */
export async function installRunSubmissions(app, { slug, token, path, limit = 200 }) {
  const route = `/api/public/harnesses/${slug}/runs`
  const accepted = new Map()
  // Written before a request reaches the Host, so a crash mid-acceptance leaves a trace.
  const intents = new Map()
  const inFlight = new Set()
  let since = Date.now()
  let evictedThrough = null
  try {
    const saved = JSON.parse(await readFile(path, 'utf8'))
    if (saved?.version === 2) {
      since = moment(saved.since) ?? since
      evictedThrough = moment(saved.evictedThrough)
      for (const [key, record] of Object.entries(saved.records ?? {})) accepted.set(key, record)
      for (const [key, at] of Object.entries(saved.intents ?? {})) intents.set(key, at)
    } else {
      // The first format kept replies only. They still replay, but vouch for nothing before now.
      for (const [key, reply] of Object.entries(saved ?? {})) accepted.set(key, { at: since, reply })
    }
  } catch (problem) {
    // Records that cannot be read vouch for nothing before now.
    if (problem.code !== 'ENOENT') app.log.warn('Run submission records could not be read')
  }
  function evict(map) {
    const [key, value] = map.entries().next().value
    map.delete(key)
    evictedThrough = Math.max(evictedThrough ?? 0, value.at ?? value)
  }
  async function write() {
    while (accepted.size > limit) evict(accepted)
    while (intents.size > limit) evict(intents)
    await mkdir(dirname(path), { recursive: true })
    const records = {
      version: 2, since: new Date(since).toISOString(),
      evictedThrough: evictedThrough === null ? null : new Date(evictedThrough).toISOString(),
      records: Object.fromEntries(accepted), intents: Object.fromEntries(intents),
    }
    // Holds live Run credentials, so it has the same protection as the model provider secrets beside it.
    await writeFile(`${path}.tmp`, JSON.stringify(records), { mode: 0o600 })
    await rename(`${path}.tmp`, path)
  }
  // One write at a time, each of the whole current state, so a later file never loses an earlier record.
  let writing = Promise.resolve()
  const persist = () => (writing = writing.catch(() => undefined).then(write))
  const submissionKey = request => {
    const key = request.headers['idempotency-key']
    return request.method === 'POST' && request.routeOptions.url === route && typeof key === 'string' && KEY.test(key)
      ? key : null
  }
  app.addHook('preHandler', async (request, reply) => {
    const key = submissionKey(request)
    // An unauthorized caller falls through to the Host's own refusal and learns nothing here.
    if (!key || !authorized(request, token)) return
    if (accepted.has(key)) return reply.code(202).send(accepted.get(key).reply)
    if (inFlight.has(key)) return reply.code(409).send({ error: { code: 'submission_in_progress', message: 'This submission is already being accepted.' } })
    // An attempt that never finished may have started a Run, so it is not tried again.
    if (intents.has(key)) return reply.code(409).send({ error: { code: 'submission_unconfirmed', message: 'An earlier attempt with this key did not finish.' } })
    inFlight.add(key)
    intents.set(key, Date.now())
    try {
      await persist()
    } catch {
      intents.delete(key)
      inFlight.delete(key)
      return reply.code(503).send({ error: { code: 'local_host_error', message: 'The submission could not be recorded, so it was not started.' } })
    }
    request.submissionKey = key
  })
  // Recorded before the reply leaves, so the acknowledgement can never outrun the record.
  app.addHook('onSend', async (request, reply, payload) => {
    const key = request.submissionKey
    if (!key) return payload
    if (reply.statusCode === 202 && !accepted.has(key)) {
      // Known in memory at once, so a failed write cannot make an accepted Run look unseen.
      accepted.set(key, { at: Date.now(), reply: JSON.parse(payload) })
      intents.delete(key)
      await persist()
    } else if (reply.statusCode !== 202 && !accepted.has(key) && intents.has(key)) {
      // The Host refused it before creating anything, so the key may be used again.
      intents.delete(key)
      await persist()
    }
    return payload
  })
  app.addHook('onResponse', async request => {
    if (request.submissionKey) inFlight.delete(request.submissionKey)
  })
  app.get('/api/alphalab/submissions/:key', async (request, reply) => {
    if (!authorized(request, token)) return reply.code(401).send({ error: { code: 'local_host_error', message: 'Authentication required.' } })
    const key = request.params.key
    if (accepted.has(key)) return { known: true, state: 'accepted', ...accepted.get(key).reply }
    if (inFlight.has(key)) return { known: true, state: 'in_flight' }
    if (intents.has(key)) return { known: true, state: 'undetermined' }
    // The caller says when its attempt began; any record of it would be from then on.
    const attempted = moment(request.query?.since)
    const authoritative = attempted !== null && since <= attempted && (evictedThrough === null || evictedThrough < attempted)
    return { known: false, authoritative }
  })
}
