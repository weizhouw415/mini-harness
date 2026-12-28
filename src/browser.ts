import { existsSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { createRequire } from 'node:module'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { chromium, type Page, type Browser } from 'playwright'
import { check, inside, uid, type Row } from './runtime.js'

export const pointer = [
  'click',
  'double_click',
  'right_click',
  'move',
  'drag',
  'type',
  'key',
  'scroll',
  'screenshot',
  'screen_info',
  'observe',
]
export const controls = ['state', 'click_ref', 'fill']
export const browserActions = [...pointer, ...controls, 'press', 'navigate', 'download', 'upload']
export const chromeActions = [...pointer, ...controls, 'connect', 'tabs', 'use', 'disconnect'].map(
  (a) => 'chrome_' + a,
)
const viewport = { width: 1280, height: 720 }
export function scroll(a: Row) {
  const n = Number(a.amount)
  check(
    Number.isInteger(n) && n > 0 && n <= 100000 && ['up', 'down', 'left', 'right'].includes(a.direction),
    'Invalid scroll',
  )
  return {
    dx: a.direction === 'left' ? -n : a.direction === 'right' ? n : 0,
    dy: a.direction === 'up' ? -n : a.direction === 'down' ? n : 0,
  }
}
function systemChrome() {
  const candidates = [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium-headless-shell',
    '/usr/bin/chromium',
    '/usr/bin/google-chrome',
    ...[process.env.PROGRAMFILES, process.env.LOCALAPPDATA]
      .filter(Boolean)
      .map((p) => join(p!, 'Google/Chrome/Application/chrome.exe')),
  ]
  return candidates.find((p) => existsSync(p))
}
export async function launch() {
  const env = Object.fromEntries(
    Object.entries(process.env).filter(
      ([k, v]) => !/^HARNESS_|^MINI_|TOKEN|KEY|SECRET|PASSWORD|^npm_/i.test(k) && v !== undefined,
    ),
  ) as Record<string, string>
  const options = {
    headless: true,
    env,
    chromiumSandbox: process.env.MINI_CLOUD_CHROMIUM_SANDBOX !== '0' && process.platform !== 'linux',
  }
  if (process.env.MINI_CLOUD_BROWSER_EXECUTABLE)
    return chromium.launch({ ...options, executablePath: process.env.MINI_CLOUD_BROWSER_EXECUTABLE })
  try {
    return await chromium.launch(options)
  } catch (e) {
    if (!String(e).includes("Executable doesn't exist")) throw e
    const chrome = systemChrome()
    if (chrome) return await chromium.launch({ ...options, executablePath: chrome })
    const cli = join(dirname(createRequire(import.meta.url).resolve('playwright/package.json')), 'cli.js')
    console.error('Downloading Playwright Chromium for this machine…')
    const child = spawn(process.execPath, [cli, 'install', 'chromium', '--only-shell'], {
      env,
      stdio: 'inherit',
    })
    const [status] = await once(child, 'exit')
    check(
      status === 0,
      'Chromium installation failed. Set MINI_CLOUD_BROWSER_EXECUTABLE to a compatible browser.',
    )
    return await chromium.launch(options)
  }
}
export class BrowserSession {
  browser?: Browser
  page?: Page
  tabs = new Map<number, Page>()
  refs = new Map<string, Row>()
  serial = 0
  last = ''
  private disposed = false
  constructor(public shared = false) {}
  async close() {
    this.disposed = true
    await this.disconnect()
  }
  private async disconnect() {
    const browser = this.browser
    this.browser = undefined
    this.page = undefined
    this.refs.clear()
    this.tabs.clear()
    this.last = ''
    await browser?.close().catch(() => {})
  }
  async getPage() {
    if (this.shared)
      check(
        this.page && !this.page.isClosed() && /^https?:\/\//.test(this.page.url()),
        'Use harness chrome connect and select a shared tab first.',
      )
    if (!this.page || this.page.isClosed()) {
      if (!this.browser?.isConnected()) {
        this.browser = await launch()
        if (this.disposed) {
          await this.close()
          throw new Error('Run closed')
        }
      }
      this.page = await this.browser.newPage({ viewport, acceptDownloads: true })
      this.page.setDefaultTimeout(15000)
      this.page.on('framenavigated', (frame) => {
        if (frame === this.page?.mainFrame()) this.refs.clear()
      })
    }
    return this.page
  }
  async sharing(a: Row): Promise<Row> {
    if (a.action === 'chrome_disconnect') {
      await this.disconnect()
      return { ok: true, connected: false }
    }
    if (a.action === 'chrome_connect' && !this.browser?.isConnected()) {
      await this.disconnect()
      const profile = process.env.MINI_CHROME_PROFILE || 'Default'
      check(/^(Default|Profile [0-9]+)$/.test(profile), 'Invalid Chrome profile')
      this.browser = await chromium
        .connectOverCDP('extension://chrome' + (profile === 'Default' ? '' : '/' + profile), {
          timeout: 90000,
          noDefaults: true,
          headers: {
            'x-playwright-extension-client-name': 'Mini Harness',
            'x-playwright-extension-close-tabs-on-disconnect': 'false',
            'x-playwright-extension-tab-group': 'false',
          },
        })
        .catch(() => {
          throw new Error('Chrome sharing requires Playwright Extension and user confirmation.')
        })
      if (this.disposed) {
        await this.close()
        throw new Error('Run closed')
      }
      for (const p of this.browser.contexts().flatMap((c) => c.pages()))
        if (/^https?:/.test(p.url())) {
          this.tabs.set(++this.serial, p)
          p.on('framenavigated', (f) => {
            if (f === p.mainFrame()) this.refs.clear()
          })
        }
      if (this.tabs.size === 1) this.page = [...this.tabs.values()][0]
    }
    const tabs = []
    let selected_tab = null
    for (const [id, p] of this.tabs) {
      if (p.isClosed() || !/^https?:/.test(p.url())) {
        this.tabs.delete(id)
        continue
      }
      if (a.action === 'chrome_use' && id === a.tab) {
        this.page = p
        this.refs.clear()
      }
      if (this.page === p) selected_tab = id
      tabs.push({ id, origin: new URL(p.url()).origin, title: (await p.title()).slice(0, 250) })
    }
    if (a.action === 'chrome_use') check(selected_tab === a.tab, 'Invalid tab')
    return { ok: true, tabs, selected_tab }
  }
  async snapshot(page: Page) {
    const rows: string[] = [],
      next = new Map<string, Row>()
    const stable = new Map(Array.from(this.refs, ([key, v]) => [v.ref, key]))
    const visit = (nodes: Row[], depth: number) => {
      for (const n of nodes) {
        if (rows.length >= 800) return
        const editable = ['textbox', 'searchbox', 'combobox', 'spinbutton'].includes(n.role)
        const name = String(n.name || (!editable && n.text) || '')
          .replace(/\s+/g, ' ')
          .slice(0, 220)
        let key = ''
        if (
          n.ref &&
          !n.disabled &&
          (/^(button|link|switch|tab|radio|slider|checkbox|option|menuitem.*|treeitem)$/.test(n.role) ||
            editable ||
            n.cursor === 'pointer')
        ) {
          key = stable.get(n.ref) ?? (this.shared ? 'c' : 'b') + ++this.serial
          next.set(key, { page, ref: n.ref, name, role: n.role, editable, url: page.url() })
        }
        if (n.role !== 'generic' || name || key)
          rows.push(
            ' '.repeat(Math.min(depth, 12)) +
              [
                key,
                n.role,
                name,
                ...['disabled', 'selected', 'checked', 'expanded', 'active'].filter((k) => n[k] === true),
              ]
                .filter(Boolean)
                .join(' '),
          )
        if (!editable && n.children) visit(n.children, depth + 1)
      }
    }
    visit((await page.ariaSnapshotJSON({ mode: 'ai', timeout: 5000 })) as Row[], 0)
    const full = rows.join('\n'),
      state = full.slice(0, 12000)
    const unchanged = state === this.last
    this.last = state
    this.refs = next
    return { state, state_id: uid(), state_partial: rows.length >= 800 || full.length > 12000, unchanged }
  }
  async frame() {
    if (!this.page || this.page.isClosed() || this.shared) return {}
    return {
      data: (await this.page.screenshot({ type: 'jpeg', quality: 60, timeout: 2000 })).toString('base64'),
    }
  }
  async act(a: Row, root: string): Promise<Row> {
    const name = a.action.replace(/^chrome_/, '')
    if (this.shared) {
      check(
        chromeActions.includes(a.action) && !a.selector && !a.path && !a.url,
        'Unsupported shared Chrome action',
      )
      if (['tabs', 'connect', 'use', 'disconnect'].includes(name)) return this.sharing(a)
    }
    const page = await this.getPage()
    const pos = () => {
      check(Number.isInteger(a.x) && Number.isInteger(a.y), 'Expected a point')
      return { x: a.x, y: a.y }
    }
    const target = a.selector ? page.locator(a.selector) : null
    const click = async () => {
      const options = {
        clickCount: name === 'double_click' ? 2 : 1,
        button: name === 'right_click' ? ('right' as const) : ('left' as const),
      }
      if (target) await target.click(options)
      else await page.mouse.click(pos().x, pos().y, options)
    }
    switch (name) {
      case 'navigate': {
        const url = new URL(a.url)
        check(/^https?:$/.test(url.protocol) && !url.username && !url.password, 'Expected HTTP(S) URL')
        await page.goto(url.href, { waitUntil: 'domcontentloaded', timeout: 25000 })
        return { ok: true, url: page.url(), title: await page.title() }
      }
      case 'state':
        return { ok: true, ...(await this.snapshot(page)) }
      case 'screen_info':
        return { ok: true, ...(page.viewportSize() ?? viewport) }
      case 'screenshot':
      case 'observe':
        return { ok: true, image: await page.screenshot({ type: 'png' }), mime_type: 'image/png' }
      case 'click_ref':
      case 'fill': {
        const old = this.refs.get(a.ref)
        check(old && old.page === page && old.url === page.url(), 'Stale reference. Request state again.')
        await this.snapshot(page)
        const current = this.refs.get(a.ref)
        check(
          current && current.ref === old.ref && old.role === current.role && old.name === current.name,
          'Control changed. Request state again.',
        )
        const el = await page.getByRef(old.ref).elementHandle({ timeout: 2000 })
        try {
          if (name === 'fill') {
            check(old.editable, 'Expected editable field')
            await el.fill(a.text)
            return {
              ok: true,
              value_matches: await el.evaluate(
                (node: any, text: string) => (node.value ?? node.innerText) === text,
                a.text,
              ),
            }
          }
          await el.click({ timeout: 2000 })
        } finally {
          await el.dispose()
        }
        break
      }
      case 'click':
      case 'double_click':
      case 'right_click':
        await click()
        break
      case 'move':
        await page.mouse.move(pos().x, pos().y)
        break
      case 'drag':
        await page.mouse.move(pos().x, pos().y)
        await page.mouse.down()
        try {
          await page.mouse.move(a.end_x, a.end_y, { steps: 12 })
        } finally {
          await page.mouse.up()
        }
        break
      case 'type':
        if (target) await target.focus()
        await page.keyboard.insertText(a.text)
        break
      case 'key':
      case 'press':
        if (target) await target.focus()
        await page.keyboard.press(a.key.replace(/^Ctrl\+/, 'Control+'))
        break
      case 'scroll': {
        const { dx, dy } = scroll(a)
        if (a.x != null) await page.mouse.move(pos().x, pos().y)
        await page.mouse.wheel(dx, dy)
        break
      }
      case 'upload':
        check(target, 'Selector required')
        await target.setInputFiles(inside(root, a.path))
        break
      case 'download': {
        const [download] = await Promise.all([page.waitForEvent('download'), click()])
        const path = a.path || download.suggestedFilename()
        await download.saveAs(inside(root, path, true))
        return { ok: true, path }
      }
      default:
        throw new Error('Unsupported browser action')
    }
    return { ok: true }
  }
}
