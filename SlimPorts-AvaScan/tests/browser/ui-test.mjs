// Real-browser test: drives headless Chrome over CDP (Node 22, no dependencies).
// Needs: a server started with fake chronyc/ip/journalctl on PATH and AVANTP_ALLOW_HTTP=1 on 127.0.0.1:8765, user admin / "correct horse battery".
//   export AVANTP_DIR=<dir with users.json> PATH=tests/browser/fakebin:$PATH
//   python3 -m avantp apply --fake --watch &        # development helper: records instead of touching the system
//   AVANTP_TC_DEST=127.0.0.1,127.0.0.1,16454,16504 python3 -m avantp timecode &   # the sender (Art-Net to :16454, MTC session on :16504)
//   python3 -m avantp software --fake --watch &    # the update helper with a fake GitHub (AVANTP_DIR/fake-github.json)
//   AVANTP_ALLOW_HTTP=1 python3 -m avantp web 127.0.0.1 8765
//   CHROME=<path to chrome> node tests/browser/ui-test.mjs <screenshot-dir>
// When the server runs elsewhere (another machine, a WSL distro): TEST_URL=http://<host>:8765/, TC_BOX and TC_TO = the
// first two addresses of AVANTP_TC_DEST (where the sender listens for MTC, where it sends Art-Net), UDP_BIND=0.0.0.0,
// and AVANTP_DIR pointing at the server's directory.
import { spawn } from 'node:child_process'
import dgram from 'node:dgram'
import { writeFileSync, readFileSync, mkdtempSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const S = process.argv[2], URL = process.env.TEST_URL || 'http://127.0.0.1:8765/'
const BOX = process.env.TC_BOX || '127.0.0.1', TO = process.env.TC_TO || BOX, UDP_BIND = process.env.UDP_BIND || '127.0.0.1'
const prof = mkdtempSync(join(tmpdir(), 'chrome-'))
const chrome = spawn(process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ['--headless=new', '--remote-debugging-port=9333', `--user-data-dir=${prof}`, '--window-size=1400,1000', '--no-first-run', 'about:blank'], {stdio: 'ignore'})
const sleep = ms => new Promise(r => setTimeout(r, ms))
const D = process.env.AVANTP_DIR
const fakeGithub = o => writeFileSync(`${D}/fake-github.json`, JSON.stringify(o))
mkdirSync(`${D}/sysroot/opt/avantp`, {recursive: true}); writeFileSync(`${D}/sysroot/opt/avantp/VERSION`, 'abc1234')
const NEW = 'fff0001' + '0'.repeat(33)
fakeGithub({history: [{sha: NEW, commit: {message: 'Smoother pulse\n\nbody', committer: {date: '2026-10-23T22:00:00Z'}}}, {sha: 'aaa0001'}, {sha: 'aaa0002'}, {sha: 'abc1234'}]})
let targets
for (let i = 0; i < 50; i++) { try { targets = await (await fetch('http://127.0.0.1:9333/json')).json(); if (targets.find(t => t.type === 'page')) break } catch (_) {} await sleep(200) }
const ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl)
await new Promise(r => ws.onopen = r)
let id = 0; const pend = new Map(); const errors = []
ws.onmessage = e => {
  const m = JSON.parse(e.data)
  if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id) }
  if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text)
  if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') errors.push('console.error: ' + m.params.args.map(a => a.value || a.description).join(' '))
  if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') errors.push('log: ' + m.params.entry.text + ' ' + (m.params.entry.url || ''))
}
const send = (method, params = {}) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({id: i, method, params})) })
const ev = async js => { const r = await send('Runtime.evaluate', {expression: js, awaitPromise: true, returnByValue: true}); if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails)); return r.result.result.value }
const shot = async name => { const r = await send('Page.captureScreenshot', {format: 'png'}); writeFileSync(`${S}/shot-${name}.png`, Buffer.from(r.result.data, 'base64')) }
const text = () => ev('document.body.innerText')
const results = []
// a minimal AppleMIDI initiator (what a Mac or rtpMIDI does): joins the box's MTC session and collects the RTP packets
const u32 = n => { const b = Buffer.alloc(4); b.writeUInt32BE(n >>> 0); return b }
const appleInv = (cmd, token, ssrc, name) => Buffer.concat([Buffer.from([0xff, 0xff]), Buffer.from(cmd), u32(2), u32(token), u32(ssrc), Buffer.from(name + '\0')])
const mtcPeer = {ok: [], rtp: [], ctrl: dgram.createSocket('udp4'), data: dgram.createSocket('udp4')}
for (const [k, tag] of [['ctrl', 'c'], ['data', 'd']]) mtcPeer[k].on('message', m => { if (m[0] === 0xff && m[2] === 0x4f && m[3] === 0x4b) mtcPeer.ok.push(tag); else if (m[0] === 0x80) mtcPeer.rtp.push(m) })
mtcPeer.ctrl.bind(0, UDP_BIND); mtcPeer.data.bind(0, UDP_BIND)
const joinMtc = async () => {
  mtcPeer.ctrl.send(appleInv('IN', 31337, 0xC0FFEE, 'Node Mac'), 16504, BOX); await sleep(300)
  mtcPeer.data.send(appleInv('IN', 31337, 0xC0FFEE, 'Node Mac'), 16505, BOX); await sleep(300)
}
const artnet = []                                   // what the Art-Net sender really transmits
const udp = dgram.createSocket('udp4'); udp.on('message', m => artnet.push(m)); udp.bind(16454, UDP_BIND)
const check = (name, ok, extra = '') => { results.push(ok); console.log((ok ? 'PASS ' : 'FAIL ') + name + (ok ? '' : '  -> ' + extra)) }
const setVal = (sel, v) => ev(`(()=>{const e=document.querySelector(${JSON.stringify(sel)});e.value=${JSON.stringify(v)};e.dispatchEvent(new Event(e.tagName==='SELECT'?'change':'input'));return true})()`)
const click = sel => ev(`document.querySelector(${JSON.stringify(sel)}).click()`)
const tab = name => ev(`[...document.querySelectorAll('.tab-btn')].find(b=>b.textContent.trim()==='${name}').click()`)
const waitText = async re => { for (let i = 0; i < 20 && !re.test(await text()); i++) await sleep(400); return text() }
const pending = () => ev(`fetch('/api/config').then(r => r.json()).then(d => d.pending)`)

await send('Runtime.enable'); await send('Log.enable'); await send('Page.enable')
await send('Page.navigate', {url: URL}); await sleep(1200)
let t = await text()
check('login screen shown, with the app name', t.includes('LOGIN') && !t.includes('MONITOR') && /AvaNTPServerPorts/i.test(t), t.slice(0, 80))
await shot('1-login')

await setVal('#u', 'admin'); await setVal('#p', 'wrong password!!')
await click('form .btn'); await sleep(900)
t = await text(); check('wrong password rejected with message', t.includes('wrong user or password'), t.slice(0, 120))
await setVal('#p', 'correct horse battery'); await click('form .btn')
for (let i = 0; i < 20 && !(await text()).includes('ntp1.example.org'); i++) await sleep(400)   // names arrive on the second poll
t = await text(); check('login works, monitor shown', t.includes('MONITOR') && t.includes('SYNCED'), t.slice(0, 160))
check('live pill', t.includes('LIVE'))
check('tracking data shown (offset 12 us, stratum 3)', t.includes('12') && t.includes('Stratum 3'), t.slice(0, 300))
check('tabs: MONITOR, INTERFACES, NTP, LOG, SYSTEM (no network, VLAN or firewall tab: the Enzo WebUI does that)',
  JSON.stringify(await ev(`[...document.querySelectorAll('.tab-btn')].map(b => b.textContent.trim())`)) === JSON.stringify(['MONITOR', 'INTERFACES', 'NTP', 'LOG', 'SYSTEM']))
// no internet: the watchdog's status file says so, and the page must say it too (red, infinity) until the internet is back
const wan = up => { mkdirSync(`${D}/run-heal`, {recursive: true}); writeFileSync(`${D}/run-heal/status.json`, JSON.stringify({t: Date.now() / 1000, route: up, connected: up, server: up ? 'ntp1.example.org' : null, serving: true, stop_at: null})) }
const accuracyColor = () => ev(`getComputedStyle([...document.querySelectorAll('.card')].find(c => c.querySelector('.lbl')?.textContent === 'Accuracy').querySelector('.big')).color`)
const isRed = c => { const [r, g, b] = c.match(/\d+/g).map(Number); return r > 180 && g < 120 && b < 120 }
const bluish = await accuracyColor()
wan(false); t = await waitText(/NO CONNECTION/)
check('no internet: the sync card says NO CONNECTION and no longer SYNCED', t.includes('NO CONNECTION') && !/\bSYNCED\b/.test(t), t.slice(0, 300))
check('no internet: accuracy is infinity, in red', t.includes('∞') && isRed(await accuracyColor()), await accuracyColor())
await shot('1b-no-connection')
wan(true); t = await waitText(/\bSYNCED\b/)
check('internet back: SYNCED again, accuracy a number in its normal colour', t.includes('SYNCED') && !t.includes('NO CONNECTION') && (await accuracyColor()) === bluish, await accuracyColor())
// the Upstream sources card starts folded, with a summary; unfold it to look at the servers
const srcShown = () => ev(`[...document.querySelectorAll('.card')].some(c => c.textContent.includes('Upstream sources') && c.querySelector('table'))`)
check('upstream sources: folded by default', !(await srcShown()) && !t.includes('time.cloudflare.com'), t.slice(t.indexOf('UPSTREAM'), t.indexOf('UPSTREAM') + 120))
check('upstream sources: the folded header already says how many servers and which one is used', /Upstream sources\s*·\s*3 servers, synced to ntp1\.example\.org/i.test(t))
await click('.lbl.fold'); await sleep(300); t = await text()
check('sources shown by host name (reverse DNS), address beside it', t.includes('ntp1.example.org') && t.includes('time.cloudflare.com') && t.includes('91.206.8.70') && t.includes('162.159.200.1'), t.slice(0, 600))
check('a source without a PTR record falls back to its address', t.includes('203.0.113.9'))
check('the reference line uses the host name', t.includes('Stratum 3 · ntp1.example.org'), t.slice(0, 300))
check('interfaces listed with their live addresses', t.includes('lan1 · 10.1.1.24/24') && t.includes('lan2.20 · 10.20.0.77/24') && t.includes('lan2.30 · down'), t.slice(t.indexOf('INTERFACES\n'), t.indexOf('INTERFACES\n') + 300))
check('monitor before any config: no interfaces chosen yet', t.includes('No interfaces chosen yet'))
await shot('2-monitor')

// INTERFACES: choose existing interfaces (the Enzo WebUI made them), name them, zone, NTP and timecode per interface
await tab('INTERFACES'); await sleep(400)
t = await text()
check('interfaces tab: empty at first, says the Enzo WebUI owns ports, VLANs and the firewall', t.includes('INTERFACES (0 / 20)') && t.includes('Enzo WebUI') && t.includes('udp 123') && t.includes('tcp 8443'), t.slice(0, 400))
const add = () => ev(`[...document.querySelectorAll('.btn.ghost')].find(b => b.textContent.includes('ADD INTERFACE')).click()`)
await add(); await sleep(200); await add(); await sleep(200); await add(); await sleep(200)
const rows = () => ev(`[...document.querySelectorAll('tbody tr')].filter(r => r.querySelector('td select')).map(r => ({iface: r.querySelector('td:nth-child(1) select').value,
  name: r.querySelector('td:nth-child(2) input').value, ip: r.querySelector('td:nth-child(3)').textContent.trim(),
  options: [...r.querySelectorAll('td:nth-child(1) option')].map(o => o.value)}))`)
let rs = await rows()
check('three rows: each new row takes the next free interface (lan1, lan2, lan2.10), named after it', JSON.stringify(rs.map(r => [r.iface, r.name])) === JSON.stringify([['lan1', 'lan1'], ['lan2', 'lan2'], ['lan2.10', 'lan2.10']]), JSON.stringify(rs))
check('the picker never offers lo, end0 or tunnels', rs.every(r => !r.options.some(o => o === 'lo' || o === 'end0' || o.startsWith('sit'))), JSON.stringify(rs.map(r => r.options)))
check('the picker of a row does not offer what another row already uses', JSON.stringify(rs[0].options) === JSON.stringify(['lan1', 'lan2.20', 'lan2.30']), JSON.stringify(rs[0].options))
check('the live address is shown, or why there is none', rs[0].ip === '10.1.1.24/24' && rs[1].ip === 'no IPv4 address' && rs[2].ip === '10.10.10.2/24', JSON.stringify(rs.map(r => r.ip)))
check('zone dropdown is grouped by region and labelled by city', await ev(`(()=>{const g=[...document.querySelectorAll('optgroup')].map(o=>o.label);return g.includes('Europe')&&g.includes('America')&&g.includes('Asia')&&[...document.querySelectorAll('option')].some(o=>/^Tokyo \\(UTC\\+09:00\\)$/.test(o.textContent))})()`))
check('unsaved banner appears', (await text()).includes('Unsaved changes'))
const row = i => `[...document.querySelectorAll('tbody tr')].filter(r => r.querySelector('td select'))[${i}]`
const setIn = (i, n, v, sel = 'input,select') => ev(`(() => { const e = ${row(i)}.querySelector('td:nth-child(${n}) ' + ${JSON.stringify(sel)}.split(',').join(', td:nth-child(${n}) '));
  if (e.type === 'checkbox') { if (e.checked !== ${JSON.stringify(v)}) e.click() } else { e.value = ${JSON.stringify(v)}; e.dispatchEvent(new Event(e.tagName === 'SELECT' ? 'change' : 'input')) } return 1 })()`)
// row 2: lan2 -> lan2.20 (the name follows, since it was just the interface's name); row 3: lan2.10 -> lan2.30, which is down
await setIn(1, 1, 'lan2.20'); await setIn(2, 1, 'lan2.30'); await sleep(300)
rs = await rows()
check('changing the interface: an untouched name follows it, the address is the new one', rs[1].iface === 'lan2.20' && rs[1].name === 'lan2.20' && rs[1].ip === '10.20.0.77/24', JSON.stringify(rs[1]))
check('an interface whose link is down says so', rs[2].ip === 'link down', JSON.stringify(rs[2]))
await setIn(0, 2, 'Control (A–B)'); await setIn(0, 4, 'Europe/Berlin', 'select'); await setIn(0, 8, true, 'input')
await setIn(1, 2, 'show'); await setIn(1, 4, 'America/New_York', 'select'); await setIn(1, 6, true, 'input')
await setIn(2, 2, 'show'); await setIn(2, 5, false, 'input')
await sleep(300)
await click('.actions .btn'); await sleep(800)
t = await text(); check('a name used twice is refused by the server, with its message', t.includes("duplicate name 'show'"), t.slice(-200))
await setIn(2, 2, 'Spare'); await sleep(200)
// Art-Net destination: broadcast, or unicast to one receiver on the interface's network
const destOf = i => ev(`(() => { const c = ${row(i)}.querySelector('td:nth-child(7)'); return {sel: !!c.querySelector('select'), ip: !!c.querySelector('input'), text: c.textContent.trim()} })()`)
let d1 = await destOf(1), d0 = await destOf(0)
check('Art-Net to: the broadcast/unicast choice appears once Art-Net TC is ticked, and not where it is off', d1.sel && !d1.ip && d0.text === '–', JSON.stringify([d0, d1]))
await ev(`(() => { const s = ${row(1)}.querySelector('td:nth-child(7) select'); s.value = 'unicast'; s.dispatchEvent(new Event('change')) })()`); await sleep(250)
d1 = await destOf(1)
check('... choosing unicast shows the receiver address field', d1.ip === true, JSON.stringify(d1))
const setIp = v => ev(`(() => { const i = ${row(1)}.querySelector('td:nth-child(7) input'); i.value = ${JSON.stringify(v)}; i.dispatchEvent(new Event('input')) })()`)
await setIp('not-an-ip'); await click('.actions .btn'); await sleep(800)
check('... a wrong address is refused with a clear message', (await text()).includes('not an IPv4 address'), (await text()).slice(-200))
check('... and it was not saved', JSON.stringify(await pending() || {}).includes('not-an-ip') === false)
await setIp('10.20.0.50')
const fit = await ev(`(() => { const r = ${row(1)}; const box = e => e.getBoundingClientRect();
  const cell = box(r.querySelector('td:nth-child(7)')), sel = box(r.querySelector('td:nth-child(7) select')), inp = box(r.querySelector('td:nth-child(7) input'));
  const next = box(r.querySelector('td:nth-child(8) input')), after = box(r.querySelector('td:nth-child(9) select'));
  const hit = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
  return {inside: sel.right <= cell.right + 1 && inp.right <= cell.right + 1 && sel.left >= cell.left - 1, overlapsMtc: hit(inp, next) || hit(sel, next), overlapsFps: hit(inp, after) || hit(sel, after)} })()`)
check('Art-Net to: dropdown and address field stay inside their column and cover no neighbouring control', fit.inside && !fit.overlapsMtc && !fit.overlapsFps, JSON.stringify(fit))
await shot('3-interfaces')
await click('.actions .btn'); await sleep(900)
t = await text()
check('save OK message', t.includes('Saved. Press APPLY TO SYSTEM'), t.slice(-200))
let p = await pending()
check('saved as listed: interface, name, zone, NTP, timecode (names with spaces and dashes are fine)',
  JSON.stringify(p.interfaces.map(v => [v.iface, v.name, v.timezone, v.ntp, v.timecode.artnet, v.timecode.mtc_rtp])) ===
  JSON.stringify([['lan1', 'Control (A–B)', 'Europe/Berlin', true, false, true], ['lan2.20', 'show', 'America/New_York', true, true, false], ['lan2.30', 'Spare', 'UTC', false, false, false]]), JSON.stringify(p.interfaces))
check('the unicast destination was saved as that one address', p.interfaces[1].timecode.artnet_dest === '10.20.0.50')
check('no network, VLAN or firewall settings are stored', JSON.stringify(Object.keys(p).sort()) === JSON.stringify(['interfaces', 'upstream', 'webui']), JSON.stringify(Object.keys(p)))
check('saved-but-not-active banner with APPLY button', t.includes('not active on the system yet') && t.includes('APPLY TO SYSTEM'))

// apply: no confirm window any more (nothing here can cut the box off the network)
await ev(`[...document.querySelectorAll('.banner .btn')].find(b=>b.textContent.includes('APPLY TO SYSTEM')).click()`)
t = await waitText(/Applied\./)
check('after APPLY the change is shown as applied, without a confirm countdown', t.includes('Applied.') && !t.includes('Confirm within'), t.slice(0, 300))
let gone = false
for (let i = 0; i < 20 && !gone; i++) { await sleep(300); gone = await ev(`![...document.querySelectorAll('.banner .btn')].some(b=>b.textContent.includes('APPLY'))`) }
check('apply banner gone once active == saved', gone, (await text()).slice(0, 200))
const chronyConf = () => { try { return readFileSync(`${D}/sysroot/etc/chrony/chrony.conf`, 'utf8') } catch (_) { return '' } }
const cc = chronyConf()
check('chrony.conf answers NTP to the live networks of the serving interfaces only (lan2.30 is off and down)',
  cc.includes('allow 10.1.1.0/24') && cc.includes('allow 10.20.0.0/24') && (cc.match(/^allow /gm) || []).length === 2, cc)

await tab('NTP'); await sleep(300)
check('NTP defaults loaded', await ev(`document.querySelectorAll('textarea')[0].value`) === 'pool.ntp.org')
await tab('MONITOR'); await sleep(2500)
t = await text()
check('interface clocks table shows the names with city time zones and current offsets', t.includes('Control (A–B)') && t.includes('show') && /Berlin \(UTC\+0[12]:00\)/.test(t) && /New York \(UTC−0[45]:00\)/.test(t), t.slice(300, 900))
check('interface clocks table: live addresses, and NTP serving or off', t.includes('10.1.1.24/24') && t.includes('10.20.0.77/24') && /Spare[^\n]*link down[^\n]*off/.test(t), t.slice(300, 900))
// layout of the top row: Sync state | Current time | Accuracy, each a third of the width
const top = await ev(`(() => { const cs = [...document.querySelectorAll('.grid > .card')].slice(0, 3); const w = document.querySelector('.grid').clientWidth;
  return {titles: cs.map(c => c.querySelector('.lbl').textContent.trim()), x: cs.map(c => Math.round(c.getBoundingClientRect().left)), w: cs.map(c => Math.round(c.getBoundingClientRect().width)), total: w, y: cs.map(c => Math.round(c.getBoundingClientRect().top))} })()`)
check('top row order: Sync state (left), Current time (centre), Accuracy (right)', JSON.stringify(top.titles) === JSON.stringify(['Sync state', 'Current time', 'Accuracy']) && top.x[0] < top.x[1] && top.x[1] < top.x[2] && new Set(top.y).size === 1, JSON.stringify(top))
check('... each box is a third of the width', top.w.every(x => Math.abs(x - (top.total - 32 - 24) / 3) < 6) && Math.max(...top.w) - Math.min(...top.w) <= 2, JSON.stringify(top))
// the SYNCED icon breathes once every 2 seconds, on the clock, with a smooth curve, and stays still for "reduce motion"
await ev(`window.__beats = []; new MutationObserver(ms => ms.forEach(m => { if (m.target.classList.contains('beat') && !(m.oldValue || '').split(' ').includes('beat')) window.__beats.push(Date.now() % 2000) }))
  .observe(document.querySelector('.ring'), {attributes: true, attributeFilter: ['class'], attributeOldValue: true})`)
await sleep(6300)
const beats = await ev(`window.__beats`)
const circ = (a, b, m) => { const d = Math.abs(a - b) % m; return Math.min(d, m - d) }
check('SYNCED icon: one pulse every 2 seconds (3 in 6.3 s)', beats.length >= 2 && beats.length <= 4, JSON.stringify(beats))
check('... each cycle starts on an odd second, so the glow peaks on the even second (within 60 ms)', beats.length >= 2 && beats.every(b => circ(b, 1000, 2000) < 60), JSON.stringify(beats))
check('... the animation is 2 s long, runs once per restart, with ease-in-out', await ev(`(() => { const cs = getComputedStyle(document.querySelector('.ring')); return cs.animationName === 'ringBeat' && cs.animationDuration === '2s' && cs.animationIterationCount === '1' && cs.animationTimingFunction === 'ease-in-out' })()`))
await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]}); await sleep(300)
await ev(`window.__beats = []`); await sleep(4300)
check('... and does not pulse when the user asked for reduced motion', (await ev(`window.__beats`)).length === 0 && (await ev(`getComputedStyle(document.querySelector('.ring')).animationName`)) === 'none')
await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'no-preference'}]}); await sleep(300)
check('current time card agrees with the sync state card (synchronised, not "not synchronised")', /Clock\s+synchronised/.test(t) && !/not synchronised/.test(t), t.slice(0, 300))
check('current time card shows a UTC clock', /Current time[\s\S]*\d\d:\d\d:\d\d[\s\S]*UTC/i.test(t) && /\d{4}-\d\d-\d\d/.test(t), t.slice(0, 200))
const tcCard = x => x.slice(x.indexOf('TIMECODE'), x.indexOf('TIMECODE') + 700)
let tcSeen = false
for (let i = 0; i < 25 && !tcSeen; i++) { await sleep(400); tcSeen = (await text()).includes(`sending 25 fps → ${TO}:16454`) }
t = await text()
check('timecode card: lan2.20 is reported as really sending (from the sender service)', tcSeen, tcCard(t))
let mtcSeen = false
for (let i = 0; i < 25 && !mtcSeen; i++) { await sleep(400); mtcSeen = (await text()).includes(`ready on ${BOX}:16504`) }
t = await text()
check('MTC over RTP-MIDI: the sender listens and the card says where to connect a receiver', mtcSeen && t.includes('session "AvaNTPServerPorts Control (A\u2013B)"') && t.includes('connect a receiver to this address'), tcCard(t))
check('... interfaces with a toggle off say off', /Spare[^\n]*off[^\n]*off/.test(t), tcCard(t))
await joinMtc()
check('... a receiver completes the session handshake (control OK, data OK)', JSON.stringify(mtcPeer.ok) === '["c","d"]', JSON.stringify(mtcPeer.ok))
let joined = false
for (let i = 0; i < 25 && !joined; i++) { await sleep(300); joined = /sending 25 fps to 1 receiver: \d/.test(await text()) }
check('... and the card shows MTC sending to that receiver', joined, tcCard(await text()))
await sleep(500)
const qf = mtcPeer.rtp.filter(m => m[12] === 2 && m[13] === 0xf1)
check('... the receiver gets MIDI Timecode quarter frames (about 100 per second) after a full-frame message', mtcPeer.rtp.length > 40 && qf.length > 30 && mtcPeer.rtp[0][12] === 10 && mtcPeer.rtp[0][13] === 0xf0, `${mtcPeer.rtp.length} packets, ${qf.length} quarter frames`)
check('the sender really transmits ArtTimeCode packets', artnet.length > 5 && artnet[0].subarray(0, 8).toString('latin1') === 'Art-Net\0' && artnet[0][9] === 0x97 && artnet[0].length === 19, `packets: ${artnet.length}`)
const tcs = async () => ev(`[...document.querySelectorAll('.tcnow')].map(e => e.textContent.trim())`)
const tc1 = await tcs(); await sleep(450); const tc2 = await tcs()
check('live timecode is shown for every interface as HH:MM:SS:FF, also where the sender is off', tc1.length === 3 && tc1.every(x => /^\d\d:\d\d:\d\d:\d\d$/.test(x)), JSON.stringify(tc1))
check('... and it is running (changes within half a second)', tc1[0] !== tc2[0] && tc1[1] !== tc2[1], JSON.stringify([tc1, tc2]))
const hourIn = tz => +new Intl.DateTimeFormat('en-GB', {timeZone: tz, hourCycle: 'h23', hour: '2-digit'}).format(new Date())
const h1 = +tc2[0].slice(0, 2), h2 = +tc2[1].slice(0, 2)
check('... each interface in its own zone (Berlin, New York)', [hourIn('Europe/Berlin'), (hourIn('Europe/Berlin') + 23) % 24].includes(h1) && [hourIn('America/New_York'), (hourIn('America/New_York') + 23) % 24].includes(h2), JSON.stringify([tc2, hourIn('Europe/Berlin'), hourIn('America/New_York')]))
check('lan1 (Art-Net off) is labelled not sending, lan2.20 (sending) is not', await ev(`(() => { const r = [...document.querySelectorAll('.card')].find(c => c.textContent.includes('Timecode now')).querySelectorAll('tbody tr'); return r[0].textContent.includes('not sending') && !r[1].textContent.includes('not sending') })()`))
await shot('4-monitor-interfaces')

// SYSTEM tab: Software card: check for updates, update, progress, reload
await tab('SYSTEM'); await sleep(500)
t = await text()
const sysTitles = await ev(`[...document.querySelectorAll('.sform > .card > .lbl')].map(e => e.textContent.trim())`)
check('the SYSTEM tab has Software and the password box, nothing else', JSON.stringify(sysTitles) === JSON.stringify(['Software', 'Change password (admin)']), JSON.stringify(sysTitles))
check('Software card: version, latest, two buttons; no update mode, no re-apply', t.includes('SOFTWARE') && t.includes('Latest on GitHub') && t.includes('not checked yet') && t.includes('CHECK FOR UPDATES') && t.includes('UPDATE NOW') && !t.includes('UPDATE MODE') && !t.includes('RE-APPLY'), t.slice(0, 300))
const btn = label => `[...document.querySelectorAll('.card .btn')].find(b => b.textContent.includes('${label}'))`
await ev(`window.__marker = 1; ${btn('CHECK FOR UPDATES')}.click()`)
let done = false
for (let i = 0; i < 40 && !done; i++) { await sleep(250); done = (await text()).includes('newer commits on GitHub') }
t = await text()
await shot('5-software')
check('CHECK shows the latest version and what is new', done && t.includes('fff0001') && t.includes('3 newer commits on GitHub: "Smoother pulse"') && t.includes('2026-10-23'), t.slice(t.indexOf('SOFTWARE'), t.indexOf('SOFTWARE') + 420))
await ev(`${btn('UPDATE NOW')}.click()`)
let finished = false, bothDisabled = false, sawStep = false
for (let i = 0; i < 80 && !finished; i++) {
  await sleep(150); const x = await text()
  sawStep = sawStep || (x.includes('Step') && x.includes('…'))
  bothDisabled = bothDisabled || await ev(`${btn('UPDATE NOW')}.disabled && ${btn('CHECK FOR UPDATES')}.disabled`)
  finished = x.includes('Updated from abc1234 to fff0001')
}
check('UPDATE NOW shows live progress while it runs', sawStep)
check('... both buttons are disabled while it runs', bothDisabled)
check('... and it ends with "Updated from abc1234 to fff0001"', finished)
check('... a banner announces the update while it runs and the result afterwards', (await text()).includes('Updated to'))
await sleep(4500)
check('... and the page reloads by itself afterwards (to run the new program)', await ev(`window.__marker === undefined`))
await tab('SYSTEM'); await sleep(400)
check('after the reload the card shows the new latest version', (await text()).includes('fff0001'), (await text()).slice(0, 200))
// GitHub unreachable: a clear message, and the box is left as it was
fakeGithub({error: 'timed out'})
await ev(`${btn('CHECK FOR UPDATES')}.click()`)
let errSeen = false
for (let i = 0; i < 40 && !errSeen; i++) { await sleep(250); errSeen = (await text()).includes('Could not reach GitHub') }
check('with no connection to GitHub the card says so', errSeen, (await text()).slice(0, 200))
await ev(`[...document.querySelectorAll('.card .smeta .xbtn')].find(b => b.parentElement.textContent.includes('Could not reach GitHub')).click()`); await sleep(400)
check('... it can be dismissed, and the card falls back to the normal status text', !(await text()).includes('Could not reach GitHub') && (await text()).includes('You are up to date'), (await text()).slice(0, 200))
fakeGithub({history: [{sha: NEW, commit: {message: 'Smoother pulse', committer: {date: '2026-10-23T22:00:00Z'}}}]})
await ev(`(()=>{const i=document.querySelectorAll('input[type=password]');const set=(e,v)=>{e.value=v;e.dispatchEvent(new Event('input'))};set(i[0],'correct horse battery');set(i[1],'short')})()`)
await click('form .btn'); await sleep(700)
check('short new password rejected', (await text()).includes('at least 10 characters'))

// reload keeps session and shows saved config
await send('Page.reload'); await sleep(2500)
t = await text(); check('reload: still logged in', t.includes('MONITOR'))
check('reload: saved interfaces persisted', t.includes('show') && t.includes('Control (A–B)'))
await tab('INTERFACES'); await sleep(500)
t = await text()
check('INTERFACES tab: every interface has its clock display settings and a link to its clock', t.toLowerCase().includes('clock displays') && await ev(`(() => { const b = document.querySelector('.cset'); const l = b.querySelector('a')
  return b.querySelectorAll('input[type=checkbox]').length === 10 && b.querySelectorAll('select').length === 3 && b.querySelectorAll('input[type=color]').length === 2 && l.getAttribute('href') === '/clock/lan1' && l.target === '_blank' })()`))
p = await pending()
check('the clock settings were saved with the interfaces (server accepted the UI payload)', p.interfaces.every(v => v.clock && v.clock.font === 'ds-digital' && v.clock.seconds === true), JSON.stringify(p.interfaces[0]))
check('ADD INTERFACE still offers the interfaces nobody uses yet (lan2, lan2.10)', await ev(`!${'[...document.querySelectorAll(".btn.ghost")].find(b => b.textContent.includes("ADD INTERFACE"))'}.disabled`))
await tab('MONITOR'); await sleep(400)

// LOG tab: the journal in the browser, and a warning after an unclean restart
t = await text()
check('unclean restart is announced after login (the previous boot ended without a shutdown)', t.includes('The box restarted unexpectedly') && /previous boot ended at/.test(t), t.slice(0, 200))
await tab('LOG'); await sleep(900)
t = await text()
check('LOG tab shows the app services log', t.includes('timecode sender started') && t.includes('Art-Net sending 25 fps'), t.slice(0, 300))
check('the source list has no network-manager or firewall sources of this app', await ev(`[...document.querySelector('.logbar select').options].map(o => o.value).join() `).then(s => !/nft|update/.test(s)))
check('errors are red and warnings yellow', await ev(`(() => { const l = [...document.querySelectorAll('.logbox .ln')]; const c = k => l.filter(x => x.textContent.includes(k)); return c('unexpected error')[0].classList.contains('bad') && c('Traceback')[0].classList.contains('bad') && c('chronyd refused')[0].classList.contains('warn') && !c('sender started')[0].classList.contains('bad') })()`))
const logLinesShown = () => ev(`document.querySelectorAll('.logbox .ln:not(.dim)').length`)
check('before CLEAR the log window has entries', (await logLinesShown()) > 3)
await ev(`[...document.querySelectorAll('.logbar .btn')].find(b => b.textContent.includes('CLEAR')).click()`); await sleep(800)
t = await text()
check('CLEAR empties the log window and says what it did (older entries are kept in the journal)', (await logLinesShown()) === 0 && t.includes('Cleared at') && t.includes('SHOW ALL') && t.includes('journal keeps them'), t.slice(t.indexOf('LOG'), t.indexOf('LOG') + 400))
await sleep(3600)
check('... it stays cleared when the window refreshes by itself (every 3 s)', (await logLinesShown()) === 0)
await ev(`[...document.querySelectorAll('a')].find(a => a.textContent.includes('SHOW ALL')).click()`); await sleep(800)
check('SHOW ALL brings everything back', (await logLinesShown()) > 3 && !(await text()).includes('Cleared at'))
await setVal('.logbar select', 'kernel'); await sleep(700)
t = await text()
check('source "kernel" shows NIC link messages (SmartSpeed downgrade is flagged)', t.includes('Link Speed was downgraded by SmartSpeed') && await ev(`[...document.querySelectorAll('.logbox .ln')].some(x => x.textContent.includes('SmartSpeed') && x.classList.contains('warn'))`))
await setVal('.logbar select', 'all'); await sleep(300)
// the level filter: our services' WARNING/ERROR lines are stored by the journal with priority "info" - they must still show
await ev(`(() => { const s = document.querySelectorAll('.logbar select')[1]; s.value = 'warning'; s.dispatchEvent(new Event('change')) })()`); await sleep(800)
t = await text()
check('level "warnings and errors" shows WARNING lines even though the journal stored them as info', t.includes('Art-Net no-address') && t.includes('chronyd refused') && t.includes('unexpected error') && t.includes('Traceback'), t.slice(t.indexOf('LOG'), t.indexOf('LOG') + 500))
check('... and hides plain info lines', !t.includes('sender started') && !t.includes('GET /api/status'))
await setVal('.logbar select', 'kernel'); await sleep(600)
await ev(`(() => { const s = document.querySelectorAll('.logbar select')[1]; s.value = 'warning'; s.dispatchEvent(new Event('change')) })()`); await sleep(800)
t = await text()
check('kernel source + warnings: only the real kernel priority counts (the machine-check error shows, the info lines do not)', t.includes('Hardware Error') && !t.includes('Link is Up'), t.slice(0, 300))
await setVal('.logbar select', 'all'); await sleep(500)
await ev(`(() => { const s = document.querySelectorAll('.logbar select')[1]; s.value = 'error'; s.dispatchEvent(new Event('change')) })()`); await sleep(700)
check('level "errors only" asks for errors and shows them', (await text()).includes('unexpected error') && !(await text()).includes('sender started'))
t = await text()
check('boot history says the previous boot ended abruptly, this one is running', t.includes('ended abruptly') && t.includes('no shutdown was logged') && /this boot[\s\S]*running/i.test(t), t.slice(t.indexOf('BOOT HISTORY'), t.indexOf('BOOT HISTORY') + 400))
await ev(`[...document.querySelectorAll('.banner .btn')].find(b => b.textContent.includes('DISMISS')).click()`); await sleep(300)
check('the restart notice can be dismissed (and stays dismissed)', !(await text()).includes('The box restarted unexpectedly'))
await tab('MONITOR'); await sleep(400)

// the upstream sources card folds, says what it hides, and remembers that across a reload
check('upstream sources: still unfolded, as left earlier in this browser', await srcShown())
await click('.lbl.fold'); await sleep(300)
t = await text()
check('upstream sources: click folds the table away, the header still summarises it', !(await srcShown()) && /Upstream sources\s*·\s*3 servers, synced to ntp1\.example\.org/i.test(t), t.slice(t.indexOf('UPSTREAM'), t.indexOf('UPSTREAM') + 150))
await send('Page.reload'); await sleep(2500)
check('upstream sources: stays folded after a reload (remembered in this browser)', !(await srcShown()) && (await text()).includes('MONITOR'))
await click('.lbl.fold'); await sleep(300)

await click('.sub .btn'); await sleep(800)
t = await text(); check('logout returns to login', t.includes('LOGIN') && !t.includes('MONITOR'))
// the wall clock: public (we are logged out), one page per interface, honest about what it knows
const list = (await ev(`fetch('/api/clock').then(r => r.json())`)).interfaces
check('wall clock: the interface list is public', JSON.stringify(list.map(v => v.iface)) === JSON.stringify(['lan1', 'lan2.20', 'lan2.30']), JSON.stringify(list))
const cv = list[1]
const clock = async (query = '', iface = cv.iface) => { await send('Page.navigate', {url: `${URL}clock/${iface}${query}`}); await sleep(1500) }
const clockNow = () => ev(`(() => { const g = id => document.getElementById(id).textContent
  return {time: g('time'), date: g('date'), sub: g('sub'), warn: g('warn'), fg: getComputedStyle(document.getElementById('time')).color,
          fs: !document.getElementById('fs').hidden, w: document.getElementById('time').scrollWidth,
          sizes: ['time', 'date', 'sub', 'warn'].map(id => getComputedStyle(document.getElementById(id)).fontSize).join(' '),
          box: JSON.stringify(document.getElementById('time').getBoundingClientRect())} })()`)
const heal = o => { mkdirSync(`${D}/run-heal`, {recursive: true}); writeFileSync(`${D}/run-heal/status.json`, JSON.stringify(Object.assign({t: Date.now() / 1000, route: true, connected: true, server: 'x', serving: true, stop_at: null}, o))) }
heal({})
await clock('?name=1')
const stable = []                    // the layout must not move: the same font sizes and the same time block for every digit and state
const rec = async () => { const x = await clockNow(); stable.push(x); return x }
let c = await rec()
for (let i = 0; i < 6; i++) { await sleep(700); await rec() }       // the digits change while we watch
check('wall clock: time as HH:MM:SS, without a login', /^\d\d:\d\d:\d\d$/.test(c.time), JSON.stringify(c))
check('wall clock: weekday, day, month and year', /^[A-Za-z]+,? \d{1,2} [A-Za-z]+ \d{4}$/.test(c.date), JSON.stringify(c))
check('wall clock: interface name and zone line (New York)', c.sub.includes(cv.name) && c.sub.includes('\u00b7') && c.sub.includes('New York'), JSON.stringify(c))
check('wall clock: no warning while connected, full-screen button present', c.warn === '' && c.fs, JSON.stringify(c))
check('wall clock: the digits fill most of the screen and fit in it', c.w > 1400 * .7 && c.w <= 1400 * .95, JSON.stringify(c))
await shot('6-wall-clock')
await clock('?seconds=0&weekday=0&month_style=numeric&fg=ff9900&hours12=1')
c = await clockNow()
check('wall clock: URL switches elements off (no seconds, numeric date, no weekday, 12 h)', /^\d\d:\d\d[AP]M$/.test(c.time) && /^\d\d\/\d\d\/\d{4}$/.test(c.date), JSON.stringify(c))
check('wall clock: URL sets the colour', c.fg === 'rgb(255, 153, 0)', c.fg)
await clock('?lang=de&month_style=short')
c = await clockNow()
check('wall clock: German date', /^[A-Za-z]+, \d{1,2}\. [A-Za-z]+\.? \d{4}$/.test(c.date), JSON.stringify(c))
heal({connected: false}); await sleep(3500)
c = await rec()
check('wall clock: no upstream is shown as a warning, the time stays', /NO UPSTREAM/.test(c.warn) && /^\d\d:\d\d:\d\d$/.test(c.time), JSON.stringify(c))
heal({connected: false, serving: false}); await sleep(3500)
c = await rec()
check('wall clock: stopped (hold time used up) shows dashes and no date', c.time === '--:--:--' && c.date === '' && /STOPPED/.test(c.warn), JSON.stringify(c))
heal({}); await sleep(3500)
c = await rec()
check('wall clock: back to the time by itself', /^\d\d:\d\d:\d\d$/.test(c.time) && c.warn === '', JSON.stringify(c))
check('wall clock: font sizes and the time block never change (digits ticking, warning on and off, dashes)',
  new Set(stable.map(x => x.sizes)).size === 1 && new Set(stable.map(x => x.box)).size === 1, JSON.stringify([...new Set(stable.map(x => x.sizes + ' ' + x.box))]))
await clock('', 'lan2.99')
check('wall clock: an interface that is not configured says so', (await clockNow()).warn === 'NO SUCH INTERFACE', JSON.stringify(await clockNow()))
await send('Page.navigate', {url: `${URL}clock`}); await sleep(1200)
t = await text()
check('wall clock: /clock without an interface lists the clocks', /lan1\s+Control \(A–B\)/.test(t) && /lan2\.20\s+show/.test(t), t.slice(0, 100))
const real = errors.filter(e => !/status of 40[0-9]/.test(e)); check('no JS errors (expected 400/401/404 from deliberate bad requests ignored)', real.length === 0, real.join(' | '))
console.log(results.every(Boolean) ? 'ALL PASS' : 'SOME FAILED', `(${results.filter(Boolean).length}/${results.length})`)
udp.close(); mtcPeer.ctrl.close(); mtcPeer.data.close(); ws.close(); chrome.kill()
process.exit(results.every(Boolean) ? 0 : 1)
