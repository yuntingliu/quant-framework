import { readFile } from 'node:fs/promises'
import vm from 'node:vm'

const [, , toolPath, inputJson] = process.argv
const tool = JSON.parse(await readFile(toolPath, 'utf8'))
const input = JSON.parse(inputJson)

const context = vm.createContext({
  process: { env: process.env },
  AbortSignal,
  URLSearchParams,
  fetch,
  console,
})
vm.runInContext(tool.code, context)
const result = await context.run(input)
process.stdout.write(JSON.stringify(result))
