import { existsSync } from 'node:fs'
import { createRequire } from 'node:module'

// Keep the executor and schema validator on the same local build. PR #55
// packages the same core under member-2 instead of the original directory.
const standard = new URL('../../../build/conexus/', import.meta.url)
const member2 = new URL('../../../build/member-2/conexus-runtime/', import.meta.url)
const entry = 'packages/runtime-core/dist/index.js'
const root = existsSync(new URL(entry, standard)) || !existsSync(new URL(entry, member2))
  ? standard : member2

export const runtimeEntry = new URL(entry, root)
export const Ajv2020 = createRequire(new URL('package.json', root))('ajv/dist/2020')
