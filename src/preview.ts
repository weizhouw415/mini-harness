import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { join, extname, basename, posix } from 'node:path'
import { pathToFileURL } from 'node:url'
import { tmpdir } from 'node:os'
import { unzipSync } from 'fflate'
import sharp from 'sharp'
import { launch } from './browser.js'
import { check, type Row } from './runtime.js'
const exec = promisify(execFile)
const text = (s: string) => ({ type: 'text', text: s.slice(0, 8000) })
function image(name: string, data: Buffer) {
  const chars = Array.from(name)
  // Preserve the page/frame suffix on long, multibyte filenames.
  if (chars.length > 55) chars.splice(42, chars.length - 54, '…')
  return { type: 'image', name: chars.join('') + '.png', mime_type: 'image/png', data }
}
const maxPixels = 40_000_000
function pages(spec?: string) {
  const result = new Set<number>()
  for (const pair of (spec || '1').split(',')) {
    check(/^[1-9]\d{0,3}(-[1-9]\d{0,3})?$/.test(pair), 'Invalid page range')
    const [first, end = first] = pair.split('-').map(Number)
    check(end >= first && end - first < 8, 'Preview at most eight pages at once')
    for (let n = first; n <= end; n++) result.add(n)
  }
  check(result.size <= 8, 'Preview at most eight pages at once')
  return [...result]
}
function decode(s: string) {
  return s
    .replace(/<[^>]*>/g, '')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&')
}
function office(data: Buffer, ext: string, o: Row) {
  // Only read the XML used for text. Never extract paths to disk or evaluate formulas.
  let available = 16 * 1024 ** 2
  const files = unzipSync(data, {
    filter: (f) => {
      if (
        !/^(?:word\/document|ppt\/slides\/slide[0-9]+|xl\/(?:_rels\/workbook\.xml\.rels|workbook|sharedStrings|worksheets\/sheet[0-9]+))(?:\.xml)?$/.test(
          f.name,
        )
      )
        return false
      check(f.originalSize <= available && f.originalSize >= 0, 'Office preview exceeds size limit')
      available -= f.originalSize
      return true
    },
  })
  const xml = (path: string) => Buffer.from(files[path] || []).toString()
  if (ext === '.docx')
    return decode(
      xml('word/document.xml')
        .replace(/<\/w:p>/g, '\n')
        .replace(/<w:tab\/>/g, '\t'),
    )
  if (ext === '.pptx') {
    const selected = o.pages
      ? pages(o.pages)
      : Object.keys(files)
          .map((s) => Number(s.match(/(\d+)\.xml$/)?.[1]))
          .sort((a, b) => a - b)
          .slice(0, 20)
    return selected
      .map(
        (i) => 'Slide ' + i + '\n' + decode(xml('ppt/slides/slide' + i + '.xml').replace(/<\/a:p>/g, '\n')),
      )
      .join('\n')
  }
  const attr = (s: string, k: string) => new RegExp('\\s' + k + '="([^"]+)"').exec(s)?.[1] || ''
  const strings = Array.from(xml('xl/sharedStrings.xml').matchAll(/<si\b[^>]*>([\s\S]*?)<\/si>/g), (m) =>
    decode(m[1]),
  )
  const sheets = Array.from(xml('xl/workbook.xml').matchAll(/<sheet\b[^>]*>/g), (m) => ({
    name: decode(attr(m[0], 'name')),
    id: attr(m[0], 'r:id'),
  }))
  const rels = Array.from(xml('xl/_rels/workbook.xml.rels').matchAll(/<Relationship\b[^>]*>/g), (m) => [
    attr(m[0], 'Id'),
    attr(m[0], 'Target'),
  ])
  const sheet = o.sheet ? sheets.find((s) => s.name === o.sheet) : sheets[0]
  check(sheet, 'Worksheet unavailable')
  const target = rels.find(([id]) => id === sheet.id)?.[1] || 'worksheets/sheet1.xml'
  const doc = xml(posix.resolve('/xl', target).slice(1))
  const lines = ['Worksheets: ' + sheets.map((s) => s.name).join(', '), 'Selected: ' + sheet.name]
  for (const row of doc.matchAll(/<row\b[^>]*>([\s\S]*?)<\/row>/g)) {
    const values = []
    for (const cell of row[1].matchAll(/<c\b([^>]*?)>([\s\S]*?)<\/c>/g)) {
      const raw = /<v>([^<]*)<\/v>/.exec(cell[2])?.[1] ?? decode(cell[2])
      values.push(attr(cell[1], 't') === 's' ? (strings[Number(raw)] ?? '') : raw)
      if (values.length >= 80) break
    }
    lines.push(values.join('\t'))
    if (lines.length > 100) break
  }
  return lines.join('\n')
}
// PDFKit runs in a child process with the same timeout and isolated working
// directory as Poppler. The script is fixed, filenames are passed as arguments.
const pdfKit = `
ObjC.import('Cocoa')
ObjC.import('PDFKit')
function run(argv) {
  const pdf = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(argv[0]))
  const size = Number(argv[2])
  for (const n of JSON.parse(argv[1])) {
    if (n > pdf.pageCount) continue
    const page = pdf.pageAtIndex(n - 1)
    const thumb = page.thumbnailOfSizeForBox($.NSMakeSize(size, size), 0)
    const bitmap = $.NSBitmapImageRep.imageRepWithData(thumb.TIFFRepresentation)
    const bytes = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}))
    bytes.writeToFileAtomically(argv[3] + '/page-' + n + '.png', true)
  }
}
`

// Use a new, offline page with only the supplied file. Never navigate to the
// file or interpret its contents as HTML.
async function browserFrames(path: string, name: string, o: Row) {
  const browser = await launch()
  const timeout = setTimeout(() => void browser.close().catch(() => {}), 15000)
  try {
    const page = await browser.newPage({ serviceWorkers: 'block', offline: true })
    await page.setContent('<input type="file">')
    await page.locator('input').setInputFiles(path)
    const times: number[] = []
    for (let i = 0; i < o.frames; i++) {
      const time = o.start + i / o.fps
      if (time >= o.end) break
      times.push(time)
    }
    const frames = await page.evaluate(async (points) => {
      const file = document.querySelector('input')!.files![0]
      const video = document.createElement('video')
      video.muted = true
      video.preload = 'auto'
      function wait(event: string) {
        return new Promise<void>((resolve, reject) => {
          video.addEventListener(event, () => resolve(), { once: true })
          video.onerror = () => reject(new Error('Unsupported video'))
        })
      }
      const source = new Blob([await file.arrayBuffer()], { type: file.type })
      const ready = wait('loadeddata')
      video.src = URL.createObjectURL(source)
      await ready
      const canvas = document.createElement('canvas')
      const scale = Math.min(1, 720 / Math.max(video.videoWidth, video.videoHeight))
      canvas.width = Math.max(1, Math.round(video.videoWidth * scale))
      canvas.height = Math.max(1, Math.round(video.videoHeight * scale))
      const ctx = canvas.getContext('2d', { willReadFrequently: true })!
      const frames = []
      for (const point of points) {
        if (point >= video.duration) break
        // A recording can have no duration metadata until the first seek.
        const seek = wait('seeked')
        video.currentTime = point
        await seek
        if (Math.abs(video.currentTime - point) > 0.01) break
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height)
        frames.push(canvas.toDataURL().split(',')[1])
      }
      return frames
    }, times)
    check(frames.length, 'Video frames unavailable')
    return frames.map((raw, i) => image(name + '-frame-' + (i + 1), Buffer.from(raw, 'base64')))
  } finally {
    clearTimeout(timeout)
    await browser.close()
  }
}
async function converted(name: string, ext: string, data: Buffer, o: Row): Promise<Row[]> {
  const dir = mkdtempSync(join(tmpdir(), 'harness-preview-'))
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([k]) =>
      /^(PATH|LANG|TMPDIR|TMP|TEMP|SystemRoot|PROGRAMFILES|LOCALAPPDATA)$/i.test(k),
    ),
  )
  const options = {
    cwd: dir,
    env: { ...env, HOME: dir },
    timeout: 15000,
    maxBuffer: 8 * 1024 ** 2,
    windowsHide: true,
  }
  try {
    const input = join(dir, 'input' + ext)
    writeFileSync(input, data, { mode: 0o600 })
    if (['.docx', '.pptx'].includes(ext)) {
      try {
        await exec(
          'soffice',
          [
            '-env:UserInstallation=' + pathToFileURL(join(dir, 'profile')).href,
            '--headless',
            '--convert-to',
            'pdf',
            '--outdir',
            dir,
            input,
          ],
          options,
        )
      } catch {
        return [text(office(data, ext, o))]
      }
    }
    if (['.pdf', '.docx', '.pptx'].includes(ext)) {
      const images = []
      const selected = pages(o.pages)
      for (const n of selected) {
        try {
          const result = await exec(
            'pdftoppm',
            [
              '-png',
              '-singlefile',
              '-scale-to',
              o.overview ? '640' : '1350',
              '-f',
              String(n),
              '-l',
              String(n),
              join(dir, 'input.pdf'),
            ],
            { ...options, encoding: 'buffer' },
          )
          check(result.stdout.length, 'Page unavailable')
          images.push(image(name + '-' + n, result.stdout))
        } catch (err: any) {
          if (process.platform === 'darwin' && err.code === 'ENOENT') {
            await exec(
              '/usr/bin/osascript',
              [
                '-l',
                'JavaScript',
                '-e',
                pdfKit,
                '--',
                join(dir, 'input.pdf'),
                JSON.stringify(selected),
                o.overview ? '640' : '1350',
                dir,
              ],
              options,
            )
            const files = readdirSync(dir)
            for (const page of selected) {
              const filename = 'page-' + page + '.png'
              if (files.includes(filename))
                images.push(image(name + '-' + page, readFileSync(join(dir, filename))))
            }
            check(images.length, 'Page unavailable')
            break
          }
          if (ext !== '.pdf') return [text(office(data, ext, o))]
          throw err
        }
      }
      return images
    }
    const start = Number(o.start ?? 0),
      end = Number(o.end ?? start + 10),
      fps = Number(o.fps ?? 0.5)
    check(start >= 0 && end > start && end <= 86400 && fps > 0 && fps <= 60, 'Invalid video range')
    try {
      await exec(
        'ffmpeg',
        [
          '-nostdin',
          '-v',
          'error',
          '-protocol_whitelist',
          'file,pipe',
          '-ss',
          String(start),
          '-t',
          String(end - start),
          '-i',
          input,
          '-vf',
          'fps=' + fps + ',scale=720:-2',
          '-frames:v',
          String(o.frames || 3),
          'frame-%02d.png',
        ],
        options,
      )
    } catch (err: any) {
      if (err.code !== 'ENOENT') throw err
      return await browserFrames(input, name, { start, end, fps, frames: Number(o.frames || 3) })
    }
    return readdirSync(dir)
      .filter((n) => /^frame-\d+\.png$/.test(n))
      .sort()
      .map((n) => image(name + '-' + basename(n, '.png'), readFileSync(join(dir, n))))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}
export async function previewFile(path: string, mime: string, data: Buffer, o: Row) {
  const name = basename(path),
    ext = extname(name).toLowerCase(),
    frames = Number(o.frames ?? 1)
  check(Number.isInteger(frames) && frames >= 1 && frames <= 8, 'Choose one to eight frames')
  if (mime.startsWith('image/') || ['.tif', '.tiff', '.avif', '.heic'].includes(ext)) {
    const limit =
      o.overview || o.detail === 'low' ? 640 : o.detail === 'high' ? 2048 : o.automatic ? 1536 : 1280
    const opts = { limitInputPixels: maxPixels }
    const meta = await sharp(data, opts).metadata()
    const result = []
    for (let i = 0; i < Math.min(frames, meta.pages ?? 1); i++) {
      const input = sharp(data, { ...opts, page: i })
      if (o.crop) {
        const box = o.crop.split(',').map(Number)
        check(
          box.length === 4 &&
            box.every((n: number, i: number) => Number.isSafeInteger(n) && n >= (i > 1 ? 1 : 0)),
          'Expected X,Y,WIDTH,HEIGHT',
        )
        input.extract({ left: box[0], top: box[1], width: box[2], height: box[3] })
      }
      result.push(
        image(
          name + (frames > 1 ? '-' + i : ''),
          await input
            .resize({ width: limit, height: limit, fit: 'inside', withoutEnlargement: true })
            .png()
            .toBuffer(),
        ),
      )
    }
    return result
  }
  if (o.automatic && ['.docx', '.pptx'].includes(ext)) return [text(office(data, ext, o))]
  if (mime === 'text/html' && !o.automatic) {
    const browser = await launch().catch(() => null)
    if (browser)
      try {
        const page = await browser.newPage({ javaScriptEnabled: false, serviceWorkers: 'block' })
        await page.route('**/*', (r) => r.abort())
        await page.setContent(data.toString(), { timeout: 5000 })
        return [image(name, await page.screenshot())]
      } finally {
        await browser.close()
      }
  }
  if (ext === '.xlsx') return [text(office(data, ext, o))]
  if (['.docx', '.pptx', '.pdf', '.mp4', '.mov', '.avi', '.webm', '.mkv'].includes(ext)) {
    try {
      return await converted(name, ext, data, o)
    } catch {
      return [
        text(
          name + ' preview unavailable. Check page range, file format and installed Poppler or FFmpeg tools.',
        ),
      ]
    }
  }
  return [text(data.includes(0) ? 'No preview for ' + name : data.toString('utf8', 0, 24000))]
}
