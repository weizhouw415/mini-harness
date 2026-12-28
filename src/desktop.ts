import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'
import { check, atomic, uid, type Row } from './runtime.js'
import { scroll } from './browser.js'
const run = promisify(execFile)
// Fixed scripts receive data as arguments, never as executable source.
const mac = String.raw`
ObjC.import('Cocoa')
ObjC.import('CoreGraphics')
function run(argv){
 const a=JSON.parse(argv[0]),cmd=a.action,sys=Application('System Events')
 const screen=$.NSScreen.mainScreen.frame.size
 const out={ok:true,width:screen.width,height:screen.height}
 if(cmd==='screen_info')return JSON.stringify(out)
 if(cmd==='apps')return JSON.stringify({apps:sys.applicationProcesses.whose({backgroundOnly:false})().map(p=>({name:p.name(),bundle_id:p.bundleIdentifier()}))})
 if(cmd==='open_app'){Application(a.app).activate();return '{}'}
 if(cmd==='state'||cmd==='fill'||cmd==='click_ref'){
   const p=sys.applicationProcesses.whose({frontmost:true})()[0]
   const key=p.unixId()+'|'+p.name()
   const rows=[],targets={},start=Date.now()
   let count=0,partial=false
   function visit(e,path,d){
    if(++count>800||Date.now()-start>1600||d>20){partial=true;return}
    let role='',name=''
    try{role=e.role()||'';name=e.name()||e.description()||''}catch(_){}
    if(/Text|Secure|ComboBox/.test(role))name=''
    const ref='m'+count
    if(/Button|Text|Link|CheckBox|Radio|PopUp|ComboBox|MenuItem|Row|Tab/.test(role)){
     const box=[e.position(),e.size()]
     targets[ref]=JSON.stringify([key,path,role,name,box])
    }
    rows.push(' '.repeat(d)+(targets[ref]?ref+' ':'')+role+' '+String(name).slice(0,100))
    let children=[]
    try{children=e.uiElements()}catch(_){}
    for(let i=0;i<children.length&&!partial;i++)visit(children[i],path.concat([i]),d+1)
   }
   const win=p.windows()[0]
   visit(win,[],0)
   if(cmd==='state')return JSON.stringify({app:p.name(),state:rows.join('\n').slice(0,12000),state_partial:partial,targets:targets})
   if(!a.identity||targets[a.ref]!==a.identity)throw Error('Stale control')
   let el=win
   for(const n of JSON.parse(a.identity)[1])el=el.uiElements()[n]
   if(cmd==='click_ref')el.actions.byName('AXPress').perform()
   else{if(!/Text|ComboBox/.test(el.role()))throw Error('Not a text control');el.value=a.text;return JSON.stringify({value_matches:el.value()===a.text})}
   return '{}'
 }
 const pos=$.CGEventGetLocation($.CGEventCreate(null))
 if((pos.x<=0||pos.x>=screen.width-1)&&(pos.y<=0||pos.y>=screen.height-1))return '{"pause":true}'
 function post(evt){$.CGEventPost(0,evt)}
 function mouse(code,x,y,button,taps){
  const evt=$.CGEventCreateMouseEvent(null,code,$.CGPointMake(x,y),button||0)
  if(taps)$.CGEventSetIntegerValueField(evt,1,taps)
  post(evt)
 }
 if(cmd==='key'){
   const parts=a.key.toLowerCase().split('+'),k=parts.pop()
   const modifiers=parts.map(p=>({ctrl:'control',cmd:'command',alt:'option',meta:'command'}[p]||p)+' down')
   const n={enter:36,return:36,tab:48,escape:53,esc:53,space:49,backspace:51,delete:117,arrowleft:123,arrowright:124,arrowdown:125,arrowup:126,left:123,right:124,down:125,up:126,home:115,end:119,pageup:116,pagedown:121}[k]
   if(n)sys.keyCode(n,{using:modifiers});else sys.keystroke(k,{using:modifiers})
 }else{
   mouse(5,a.x,a.y)
   if(cmd==='drag'){mouse(1,a.x,a.y);mouse(6,a.end_x,a.end_y);mouse(2,a.end_x,a.end_y)}
   if(['click','double_click','right_click'].includes(cmd)){
     const b=cmd==='right_click'?1:0
     for(let n=1;n<=(cmd==='double_click'?2:1);n++){mouse(b?3:1,a.x,a.y,b,n);mouse(b?4:2,a.x,a.y,b,n)}
   }
 }
 return '{"ok":true}'
}`
const windows = String.raw`
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition 'using System.Runtime.InteropServices;public static class Mouse{[DllImport("user32.dll")]public static extern void mouse_event(uint flags,int x,int y,int data,int extra);}'
$a=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:ACTION_JSON)) | ConvertFrom-Json
$screen=[Windows.Forms.Screen]::PrimaryScreen.Bounds
if ($a.action -eq 'screen_info') { @{width=$screen.Width;height=$screen.Height}|ConvertTo-Json;exit }
if ($a.action -in 'screenshot','observe'){
 $b=New-Object Drawing.Bitmap($screen.Width,$screen.Height)
 $g=[Drawing.Graphics]::FromImage($b)
 $g.CopyFromScreen($screen.Location,[Drawing.Point]::Empty,$screen.Size)
 $s=New-Object IO.MemoryStream
 $b.Save($s,[Drawing.Imaging.ImageFormat]::Png)
 @{png=[Convert]::ToBase64String($s.ToArray())}|ConvertTo-Json -Compress;exit
}
$p=[Windows.Forms.Cursor]::Position
if(($p.X -le 0 -or $p.X -ge $screen.Width-1) -and ($p.Y -le 0 -or $p.Y -ge $screen.Height-1)){'{"pause":true}';exit}
if ($null -ne $a.x){[Windows.Forms.Cursor]::Position=New-Object Drawing.Point($a.x,$a.y)}
switch($a.action){
 'click' {[Mouse]::mouse_event(6,0,0,0,0)}
 'double_click' {[Mouse]::mouse_event(6,0,0,0,0);[Mouse]::mouse_event(6,0,0,0,0)}
 'right_click' {[Mouse]::mouse_event(24,0,0,0,0)}
 'drag' {[Mouse]::mouse_event(2,0,0,0,0);[Windows.Forms.Cursor]::Position=New-Object Drawing.Point($a.end_x,$a.end_y);[Mouse]::mouse_event(4,0,0,0,0)}
 'scroll' {if($a.dy){[Mouse]::mouse_event(2048,0,0,-$a.dy,0)}else{[Mouse]::mouse_event(4096,0,0,$a.dx,0)}}
 'type' {foreach($c in $a.text.ToCharArray()){[Windows.Forms.SendKeys]::SendWait(('{' + $c + '}'))}}
 'key' {$k=$a.key -replace 'Control\+|Ctrl\+','^' -replace 'Shift\+','+' -replace 'Alt\+','%';if($k -match '^[a-z]{2,}$'){$k='{'+$k+'}'};[Windows.Forms.SendKeys]::SendWait($k)}
}
'{}'`
export class Desktop {
  targets: Row = {}
  constructor(public pauseFile: string) {}
  async act(action: Row): Promise<Row> {
    check(!existsSync(this.pauseFile), 'Desktop is paused')
    const a: Row = { ...action }
    if (a.action === 'scroll') Object.assign(a, scroll(a))
    if (a.action === 'open_app')
      check(
        typeof a.app === 'string' && /^[^\/\\:\x00-\x1f-][^\/\\:\x00-\x1f]{0,159}$/.test(a.app),
        'Invalid app name',
      )
    if (a.ref) {
      check(this.targets[a.ref], 'Stale control')
      a.identity = this.targets[a.ref]
    }
    // CGEventPost can silently drop input when the hosting process has no
    // permission. Report this before the worker marks a pointer action as done.
    if (
      process.platform === 'darwin' &&
      ['click', 'double_click', 'right_click', 'move', 'drag', 'scroll', 'type'].includes(a.action)
    ) {
      const { desktopPermissions } = await import('./macos.js')
      check(
        desktopPermissions().post_events,
        '请在 macOS 隐私与安全性中为桌面 Worker 开启辅助功能，重启服务后重试。',
      )
    }
    let result: Row
    try {
      const opts = { timeout: 20000, maxBuffer: 12 * 1024 ** 2 }
      if (process.platform === 'darwin') {
        const { nativeAction, dimensions } = await import('./macos.js')
        if (['screenshot', 'observe'].includes(a.action)) {
          const dir = mkdtempSync(join(tmpdir(), 'mini-screen-'))
          try {
            const file = join(dir, 'capture.png')
            await run('/usr/sbin/screencapture', ['-x', '-m', '-t', 'png', file], opts)
            const { width, height } = dimensions()
            const image = await sharp(readFileSync(file)).resize(width, height).png().toBuffer()
            return { ok: true, image, mime_type: 'image/png', width, height }
          } finally {
            rmSync(dir, { recursive: true, force: true })
          }
        }
        if (['screen_info', 'scroll', 'type'].includes(a.action)) result = nativeAction(a)
        else
          result = JSON.parse(
            (await run('/usr/bin/osascript', ['-l', 'JavaScript', '-e', mac, '--', JSON.stringify(a)], opts))
              .stdout,
          )
      } else {
        result = JSON.parse(
          (
            await run('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', windows], {
              ...opts,
              env: { ...process.env, ACTION_JSON: Buffer.from(JSON.stringify(a)).toString('base64') },
            })
          ).stdout,
        )
        if (result.png) return { image: Buffer.from(result.png, 'base64'), mime_type: 'image/png' }
      }
    } catch {
      throw new Error(
        'Desktop operation failed. Check the active window, control references and OS permissions.',
      )
    }
    if (result.pause) {
      atomic(this.pauseFile, '')
      throw new Error('Desktop paused by mouse failsafe')
    }
    if (result.targets) {
      this.targets = result.targets
      delete result.targets
      result.state_id = uid()
    }
    return { ok: true, ...result }
  }
}
