#!/usr/bin/env node
import { homedir } from 'node:os'
import { join } from 'node:path'

// Resolve preview storage before loading any module that reads the environment.
// A preview cannot accidentally inherit live workers, integrations or model keys.
if (process.argv[2] === '--preview') {
  process.argv.splice(2, 1)
  for (const k of Object.keys(process.env))
    if (/^HARNESS_|^MINI_WORKER_|^MINI_DESKTOP_/i.test(k)) delete process.env[k]
  process.env.MINI_HARNESS_HOME = join(homedir(), '.mini-harness-node-preview')
  process.env.HARNESS_PORT = '8010'
  process.argv.push('--headless')
}
const [major, minor] = process.versions.node.split('.').map(Number)
if (major < 22 || (major === 22 && minor < 16)) {
  console.error('Mini Harness requires Node.js 22.16 or newer. Node.js 24 is recommended.')
  process.exitCode = 1
} else {
  await import('./main.js')
}
