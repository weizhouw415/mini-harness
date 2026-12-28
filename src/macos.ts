import koffi from 'koffi'
import { check, type Row } from './runtime.js'

// Keep native calls local to the macOS worker. CGEvent coordinates are points,
// while screencapture returns backing pixels on Retina displays.
const cg = koffi.load('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
const cf = koffi.load('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
const point = koffi.struct('HarnessCGPoint', { x: 'double', y: 'double' })
const event = cg.func('void *CGEventCreate(void *)')
const location = cg.func('CGEventGetLocation', point, ['void *'])
const keyboard = cg.func('void *CGEventCreateKeyboardEvent(void *, uint16_t, bool)')
const unicode = cg.func('void CGEventKeyboardSetUnicodeString(void *, size_t, const uint16_t *)')
const flags = cg.func('void CGEventSetFlags(void *, uint64_t)')
const mouse = cg.func('CGEventCreateMouseEvent', 'void *', ['void *', 'uint32_t', point, 'uint32_t'])
const wheel = cg.func('void *CGEventCreateScrollWheelEvent(void *, int32_t, uint32_t, int32_t, ...)')
const post = cg.func('void CGEventPost(uint32_t, void *)')
const release = cf.func('void CFRelease(void *)')
const mainDisplay = cg.func('uint32_t CGMainDisplayID()')
const width = cg.func('size_t CGDisplayPixelsWide(uint32_t)')
const height = cg.func('size_t CGDisplayPixelsHigh(uint32_t)')
const access = cg.func('bool CGPreflightPostEventAccess()')
const canCapture = cg.func('bool CGPreflightScreenCaptureAccess()')
export function dimensions() {
  const display = mainDisplay()
  return { width: Number(width(display)), height: Number(height(display)) }
}
function send(e: unknown) {
  check(e, 'Unable to create desktop event')
  try {
    post(0, e)
  } finally {
    release(e)
  }
}
export function nativeAction(a: Row) {
  const screen = dimensions()
  if (a.action === 'screen_info') return { ...screen, ok: true }
  check(access(), 'Enable Accessibility permission to control this desktop.')
  const origin = event(null)
  check(origin, 'Desktop unavailable')
  const loc = location(origin)
  release(origin)
  if ((loc.x <= 0 || loc.x >= screen.width - 1) && (loc.y <= 0 || loc.y >= screen.height - 1))
    return { pause: true }
  if (a.action === 'type') {
    check(typeof a.text === 'string' && a.text.length <= 8192, 'Invalid text')
    // Iterate Unicode scalars so no event splits a surrogate pair.
    for (const scalar of a.text) {
      const units = Uint16Array.from({ length: scalar.length }, (_, i) => scalar.charCodeAt(i))
      for (const down of [true, false]) {
        const e = keyboard(null, 0, down)
        check(e, 'Keyboard unavailable')
        flags(e, 0)
        unicode(e, units.length, units)
        send(e)
      }
    }
  } else if (a.action === 'scroll') {
    if (a.x != null) send(mouse(null, 5, { x: a.x, y: a.y }, 0))
    send(wheel(null, 0, 2, -a.dy, 'int32_t', -a.dx))
  } else throw new Error('Invalid native action')
  return { ok: true }
}

// Read-only checks in the actual desktop worker's launch context. Neither API
// requests permission, captures pixels, or sends keyboard/mouse events.
export function desktopPermissions() {
  return { post_events: access(), screen_capture: canCapture() }
}
