const {createApp, ref, reactive, computed, watch, onMounted, onUnmounted, nextTick} = Vue

createApp({setup() {
  const tabs = ['monitor', 'interfaces', 'ntp', 'log', 'system']
  const tab = ref('monitor')
  const user = ref(null), csrf = ref(''), needsSetup = ref(false), version = ref('')
  const lu = ref(''), lp = ref(''), loginErr = ref(''), busy = ref(false)
  const connected = ref(false), status = ref(null), skew = ref(0), now = ref(Date.now())
  const cfg = ref({active: null, pending: null}), ap = ref({state: 'idle'}), sw = ref({state: 'idle'}), tc = ref({running: false, interfaces: []})
  const draft = ref(null), up = reactive({default: '', backup: '', custom: ''}), baseline = ref('')
  const msg = ref(''), msgCls = ref('ok'), pw = reactive({old: '', new: ''})
  let timers = []

  async function api(method, path, body) {
    const h = {'Content-Type': 'application/json'}
    if (method !== 'GET') h['X-CSRF'] = csrf.value
    const r = await fetch(path, {method, headers: h, body: body === undefined ? undefined : JSON.stringify(body)})
    const d = await r.json().catch(() => ({}))
    if (r.status === 401 && path !== '/api/login') { stop(); user.value = null }
    if (!r.ok) throw new Error(d.error || 'HTTP ' + r.status)
    return d
  }

  // ---- session
  async function start() {
    const s = await fetch('/api/session').then(r => r.json())
    user.value = s.user; csrf.value = s.csrf || ''; needsSetup.value = !!s.needs_setup; version.value = s.version || ''
    if (user.value) await afterLogin()
  }
  async function afterLogin() {
    await poll()
    await loadConfig()
    timers = [setInterval(poll, 2000), setInterval(() => now.value = Date.now(), 1000)]
    if (tab.value === 'monitor') startLive()
    startBeat()
    loadBoots()
  }
  // ---- dismissing messages: remembered per event (its time), so a NEW error shows up again
  const dismissedEvents = reactive({})
  try { Object.assign(dismissedEvents, JSON.parse(localStorage.getItem('avantp-dismissedEvents') || '{}')) } catch (_) {}
  const dis = (k, t) => t !== undefined && dismissedEvents[k] === String(t)
  function dismiss(k, t) {
    dismissedEvents[k] = String(t)
    try { localStorage.setItem('avantp-dismissedEvents', JSON.stringify(dismissedEvents)) } catch (_) {}
  }
  // ---- log window
  const logSel = reactive({source: 'all', level: 'all', boot: 0, lines: 200, auto: true})
  const logLines = ref([]), logErr = ref(''), logLoaded = ref(false), logbox = ref(null)
  const boots = ref([]), bootsErr = ref(''), dismissed = ref('')
  try { dismissed.value = localStorage.getItem('avantp-restart-dismissed') || '' } catch (_) {}
  const logSince = ref(0)                                      // CLEAR hides what was logged before this moment (this window only)
  try { logSince.value = +localStorage.getItem('avantp-log-since') || 0 } catch (_) {}
  const keepSince = () => { try { localStorage.setItem('avantp-log-since', String(logSince.value)) } catch (_) {} }
  function clearLog() { logSince.value = utcMs.value / 1000; keepSince(); logLines.value = []; loadLog() }
  function showAllLog() { logSince.value = 0; keepSince(); loadLog() }
  let logTimer = null
  const dt = t => t ? new Date(t * 1000).toISOString().replace('T', ' ').slice(0, 19) + ' UTC' : ''
  function logCls(l) {
    if (/traceback|exception|error|fail|panic|segfault|oom|crit|killed|unhandled/i.test(l) && !/error: 0|no error/i.test(l)) return 'bad'
    if (/warn|degraded|timed out|link is down|downgraded|denied|refused/i.test(l)) return 'warn'
    return ''
  }
  async function loadLog() {
    try {
      const q = new URLSearchParams({source: logSel.source, level: logSel.level, boot: logSel.boot, lines: logSel.lines})
      if (logSince.value > 0) q.set('since', logSince.value.toFixed(3))
      const d = await api('GET', '/api/logs?' + q)
      const box = logbox.value
      const atEnd = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 40
      logLines.value = d.lines; logErr.value = d.error || ''; logLoaded.value = true
      if (atEnd) nextTick(() => { if (logbox.value) logbox.value.scrollTop = logbox.value.scrollHeight })
    } catch (e) { logErr.value = e.message }
  }
  async function loadBoots() {
    try { const d = await api('GET', '/api/boots'); boots.value = d.boots; bootsErr.value = d.error || '' } catch (e) { bootsErr.value = e.message }
  }
  async function copyLog() {
    try { await navigator.clipboard.writeText(logLines.value.join('\n')); msg.value = 'Log copied to the clipboard.'; msgCls.value = 'ok' }
    catch (_) { msg.value = 'Copy is not allowed in this browser: select the text and copy it by hand.'; msgCls.value = 'err' }
  }
  const restartNotice = computed(() => {
    const prev = boots.value.filter(b => b.ended !== 'running').slice(-1)[0]
    if (!prev || prev.ended !== 'abrupt' || String(prev.last) === dismissed.value) return null
    return {at: dt(prev.last), key: String(prev.last)}
  })
  function dismissRestart() {
    dismissed.value = restartNotice.value.key
    try { localStorage.setItem('avantp-restart-dismissed', dismissed.value) } catch (_) {}
  }
  function startLog() {
    stopLog(); loadLog(); loadBoots()
    logTimer = setInterval(() => { if (logSel.auto && !document.hidden) loadLog() }, 3000)
  }
  function stopLog() { clearInterval(logTimer); logTimer = null }
  // ---- the SYNCED icon breathes once every 2 seconds. The cycle is restarted on every odd second of the (server-corrected)
  // clock, so the glow peaks one second later, on the even second. It is restarted rather than left running forever
  // because a long-running CSS animation starts at the next drawn frame and then keeps that lag.
  const BEAT_PERIOD = 2000, BEAT_PHASE = 1000
  let beatTimer = null
  const reduceMotion = () => { try { return matchMedia('(prefers-reduced-motion: reduce)').matches } catch (_) { return false } }
  function scheduleBeat() {
    const t = Date.now() + skew.value
    let wait = (((BEAT_PHASE - t) % BEAT_PERIOD) + BEAT_PERIOD) % BEAT_PERIOD
    if (wait < 20) wait += BEAT_PERIOD                                  // never fire twice for the same boundary
    beatTimer = setTimeout(beat, wait + 2)
  }
  function beat() {
    const r = document.querySelector('.ring.ok')
    if (r && !document.hidden && !reduceMotion()) { r.classList.remove('beat'); void r.offsetWidth; r.classList.add('beat') }
    scheduleBeat()
  }
  function startBeat() { if (!beatTimer) scheduleBeat() }
  function stopBeat() { clearTimeout(beatTimer); beatTimer = null }
  function stop() { timers.forEach(clearInterval); timers = []; stopLive(); stopBeat(); stopLog() }
  async function doLogin() {
    busy.value = true; loginErr.value = ''
    try {
      const d = await api('POST', '/api/login', {user: lu.value, password: lp.value})
      user.value = d.user; csrf.value = d.csrf; version.value = d.version || ''; lp.value = ''
      await afterLogin()
    } catch (e) { loginErr.value = e.message } finally { busy.value = false }
  }
  async function doLogout() {
    try { await api('POST', '/api/logout', {}) } catch (_) {}
    stop(); user.value = null; draft.value = null
  }

  // ---- status
  async function poll() {
    try {
      const s = await api('GET', '/api/status')
      status.value = s; skew.value = s.utc * 1000 - Date.now(); connected.value = true
      ap.value = await api('GET', '/api/apply')
      tc.value = await api('GET', '/api/timecode')
      const was = sw.value.state
      sw.value = await api('GET', '/api/software')
      // an update restarts the WebUI: the page that saw it 'updating' must reload to get the new program (and log in again)
      if (was === 'updating' && sw.value.state === 'done') setTimeout(() => location.reload(), 3500)
    } catch (_) { connected.value = false }
  }
  const tr = computed(() => status.value && status.value.chrony.tracking)
  const chronyRunning = computed(() => !!(status.value && status.value.chrony.running))
  const sources = computed(() => status.value ? status.value.chrony.sources : [])
  const ifaces = computed(() => status.value ? status.value.interfaces : [])
  // what the picker offers: the interfaces that exist now (the Enzo WebUI creates them), minus loopback, end0 and tunnels
  const pickable = computed(() => ifaces.value.filter(i => i.selectable).map(i => i.name))
  // for one row: what exists, not used by another row, and the row's own choice even if that interface is gone now
  function pickFor(v) {
    const used = new Set(draft.value.interfaces.filter(x => x !== v).map(x => x.iface))
    const n = pickable.value.filter(x => !used.has(x))
    if (v.iface && !n.includes(v.iface)) n.push(v.iface)
    return n
  }
  // the verdict comes from the server (status.sync_state): chrony's tracking alone says "synced" for days after the last source went silent
  const sync = computed(() => status.value && status.value.chrony.sync)
  const synced = computed(() => !!sync.value && sync.value.state === 'synced')
  const offline = computed(() => !!sync.value && sync.value.state === 'offline')     // no connection to any upstream server
  const localClock = computed(() => !!sync.value && sync.value.state === 'local')
  const clockText = computed(() => !chronyRunning.value ? 'chrony stopped' : synced.value ? 'synchronised' : localClock.value ? 'free-running (no upstream)' : 'not synchronised')
  const syncCls = computed(() => !chronyRunning.value || offline.value ? 'bad' : synced.value ? 'ok' : 'warn')
  const syncTxt = computed(() => !chronyRunning.value || offline.value ? 'badc' : synced.value ? 'good' : 'warnc')
  const syncIcon = computed(() => !chronyRunning.value || offline.value ? '✕' : synced.value ? '✓' : '…')
  const syncName = computed(() => !chronyRunning.value ? 'STOPPED' : offline.value ? 'NO CONNECTION' : synced.value ? 'SYNCED' : localClock.value ? 'LOCAL CLOCK' : 'NOT SYNCED')
  const refName = t => t.ref_host || t.ref_name || t.ref_id
  const selectedSource = computed(() => synced.value ? sources.value.find(x => x.state === '*') : null)
  const syncMeta = computed(() => {
    if (!tr.value || !sync.value) return '—'
    if (synced.value) return 'Stratum ' + tr.value.stratum + ' · ' + refName(tr.value)
    if (offline.value) return 'Internet not reachable · last sync ' + lastUpdate.value
    return sync.value.reachable + ' of ' + sync.value.total + ' servers reachable · no upstream selected' + (localClock.value ? '' : ' · last: ' + refName(tr.value))
  })
  function fmtS(s) {
    const a = Math.abs(s)
    if (a < 1e-6) return (s * 1e9).toFixed(0) + ' ns'
    if (a < 1e-3) return (s * 1e6).toFixed(1) + ' µs'
    if (a < 1) return (s * 1e3).toFixed(2) + ' ms'
    return s.toFixed(2) + ' s'
  }
  const off = computed(() => {
    if (!tr.value) return {val: '—', unit: ''}
    if (offline.value) return {val: '∞', unit: ''}                       // no connection: nothing bounds the error
    const [v, u] = fmtS(tr.value.offset_s).split(' ')
    return {val: v, unit: u}
  })
  // what the sync and accuracy cards print besides the offset: with no connection, what describes the upstream is
  // either not measurable (—) or unbounded (∞); frequency and skew describe the local oscillator and stay true
  const trkView = computed(() => {
    const t = tr.value
    if (!t) return {leap: '—', interval: '—', freq: '—', rms: '—', skew: '—', delay: '—', disp: '—'}
    const gone = offline.value
    return {leap: gone ? '—' : t.leap, interval: gone ? '—' : t.update_interval_s.toFixed(0) + ' s', freq: t.freq_ppm.toFixed(3) + ' ppm',
      rms: gone ? '∞' : fmtS(t.rms_offset_s), skew: t.skew_ppm.toFixed(3) + ' ppm',
      delay: gone ? '—' : fmtS(t.root_delay_s), disp: gone ? '∞' : fmtS(t.root_dispersion_s)}
  })
  // the hold time without an upstream (settings: NTP tab): counts down on the sync card, then NTP, Art-Net and MTC stop
  const holdText = computed(() => {
    const y = sync.value
    if (!y || synced.value || !chronyRunning.value) return ''
    if (!y.serving) return 'Hold time used up: NTP, Art-Net and MTC are stopped'
    if (!y.stop_at) return ''
    const m = Math.max(0, Math.ceil((y.stop_at - utcMs.value / 1000) / 60))
    return 'NTP, Art-Net and MTC stop in ' + (m >= 90 ? Math.round(m / 60) + ' h' : m + ' min')
  })
  const offText = computed(() => synced.value ? 'system offset to upstream NTP' : offline.value ? 'no upstream: the error is unbounded' : 'offset when last synchronised, not current')
  const offCls = computed(() => !tr.value || !synced.value ? '' : Math.abs(tr.value.offset_s) < 1e-3 ? 'good' : Math.abs(tr.value.offset_s) < 0.05 ? 'warnc' : 'badc')

  // ---- time helpers
  const utcMs = computed(() => now.value + skew.value)
  const utcNow = computed(() => new Date(utcMs.value).toISOString().slice(11, 19))
  // time zones are IANA names (Europe/Berlin), shown by city with the current UTC offset
  function zoneOffset(tz, ms) {
    try {
      const p = new Intl.DateTimeFormat('en-US', {timeZone: tz, timeZoneName: 'longOffset'}).formatToParts(ms).find(x => x.type === 'timeZoneName')
      const o = p.value.replace('GMT', '')
      return 'UTC' + (o || '+00:00').replace('-', '−')
    } catch (_) { return '' }
  }
  const cityOf = tz => tz === 'UTC' ? 'UTC' : tz.split('/').pop().replace(/_/g, ' ')
  function tzLabel(tz) { return tz ? cityOf(tz) + ' (' + zoneOffset(tz, utcMs.value) + ')' : '—' }
  const tzGroups = computed(() => {
    let ids = []
    try { ids = Intl.supportedValuesOf('timeZone') } catch (_) {}
    if (!ids.includes('UTC')) ids = ['UTC', ...ids]
    const g = {}
    for (const id of ids) {
      const region = id.includes('/') ? id.split('/')[0] : 'UTC'
      if (region === 'Etc') continue
      ;(g[region] = g[region] || []).push({id, label: cityOf(id) + ' (' + zoneOffset(id, Date.now()) + ')'})
    }
    for (const r in g) g[r].sort((a, b) => a.label.localeCompare(b.label))
    return Object.keys(g).sort((a, b) => a === 'UTC' ? -1 : b === 'UTC' ? 1 : a.localeCompare(b)).map(region => ({region, zones: g[region]}))
  })
  function localTime(tz) {
    try { return new Intl.DateTimeFormat('sv-SE', {timeZone: tz || 'UTC', dateStyle: 'short', timeStyle: 'medium'}).format(utcMs.value) }
    catch (_) { return '—' }
  }
  // the address the interface really has right now: the Enzo WebUI sets it (static or DHCP), this app only reads it
  function ifAddr(v) {
    const nic = ifaces.value.find(i => i.name === v.iface)
    if (!nic) return {live: false, cls: 'warnc', text: 'not present', hint: 'This interface does not exist right now: create it in the Enzo WebUI, or choose another one.'}
    if (!nic.up) return {live: false, cls: 'warnc', text: 'link down', hint: 'The interface exists but its link is down (cable, switch port, or switched off in the Enzo WebUI).'}
    if (nic.addrs.length) return {live: true, cls: 'good', text: nic.addrs.join(', '), hint: 'Set in the Enzo WebUI (static or DHCP).'}
    return {live: false, cls: 'warnc', text: 'no IPv4 address', hint: 'The link is up but the interface has no IPv4 address yet (waiting for DHCP?).'}
  }
  // folded unless this browser was told to keep it open; without browser storage it simply starts folded
  const collapsed = reactive({sources: true})
  try { collapsed.sources = localStorage.getItem('avantp-collapse-sources') !== '0' } catch (_) {}
  function toggleCard(name) {
    collapsed[name] = !collapsed[name]
    try { localStorage.setItem('avantp-collapse-' + name, collapsed[name] ? '1' : '0') } catch (_) {}
  }
  // ---- live timecode: the time of day in the interface's zone as HH:MM:SS:FF, the same arithmetic the sender uses
  const liveMs = ref(Date.now())
  let liveTimer = null
  const zoneFmt = {}
  const pad = n => String(n).padStart(2, '0')
  function dropFrame(n) {                       // 29.97 fps: frames 0 and 1 are skipped each minute except every tenth
    const d = Math.floor(n / 17982), m = n % 17982
    n += 18 * d + (m >= 2 ? 2 * Math.floor((m - 2) / 1798) : 0)
    return [Math.floor(n / 108000) % 24, Math.floor(n / 1800) % 60, Math.floor(n / 30) % 60, n % 30]
  }
  function liveTc(v) {
    const fps = (v.timecode || {}).fps || 25, tz = v.timezone || 'UTC', ms = liveMs.value
    try {
      const f = zoneFmt[tz] = zoneFmt[tz] || new Intl.DateTimeFormat('en-GB', {timeZone: tz, hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit'})
      const part = t => +f.formatToParts(ms).find(x => x.type === t).value
      const h = part('hour'), m = part('minute'), s = part('second'), frac = (ms - Math.floor(ms / 1000) * 1000) / 1000
      if (fps === 29.97) { const t = dropFrame(Math.floor((h * 3600 + m * 60 + s + frac) * 30000 / 1001)); return `${pad(t[0])}:${pad(t[1])}:${pad(t[2])};${pad(t[3])}` }
      const rate = Math.floor(fps)
      return `${pad(h)}:${pad(m)}:${pad(s)}:${pad(Math.min(rate - 1, Math.floor(frac * rate)))}`
    } catch (_) { return '--:--:--:--' }
  }
  function startLive() { if (!liveTimer) liveTimer = setInterval(() => { liveMs.value = Date.now() + skew.value }, 100) }
  function stopLive() { clearInterval(liveTimer); liveTimer = null }
  const lastUpdate = computed(() => {
    if (!tr.value || !tr.value.ref_time) return '—'
    const t = Math.max(0, Math.round(utcMs.value / 1000 - tr.value.ref_time))
    return t < 90 ? t + ' s ago' : t < 5400 ? Math.round(t / 60) + ' min ago' : t < 172800 ? Math.round(t / 3600) + ' h ago' : Math.round(t / 86400) + ' d ago'
  })
  const utcDate = computed(() => new Date(utcMs.value).toISOString().slice(0, 10))
  const NOT = {state: 'off'}
  // what the sender really reports; with the toggle on but no report, the service is not running
  const tcStat = v => {
    const e = (tc.value.interfaces || []).find(x => x.iface === v.iface)
    return e || {artnet: NOT, mtc_rtp: NOT}
  }
  const WAITING = {missing: 'interface not present', 'link-down': 'link down', 'no-address': 'waiting for an IP address'}
  function tcText(v) {
    const t = v.timecode || {}, r = tcStat(v)
    const a = r.artnet || NOT
    let artnet = 'off', mtc = 'off'
    if (t.artnet) {
      artnet = !tc.value.running ? 'service not running' :
        a.state === 'sending' ? 'sending ' + (t.fps || 25) + ' fps \u2192 ' + a.dest :
        WAITING[a.state] ? WAITING[a.state] :
        a.state === 'held' ? 'stopped: no upstream for too long' :
        a.state === 'error' ? 'error: ' + a.error : 'starting\u2026'
    }
    const m = tcStat(v).mtc_rtp || NOT
    if (t.mtc_rtp) {
      mtc = !tc.value.running ? 'service not running' :
        m.state === 'sending' ? 'sending ' + (m.fps || t.fps) + ' fps to ' + m.peers.length + ' receiver' + (m.peers.length === 1 ? '' : 's') + ': ' + m.peers.map(p => p.ip).join(', ') :
        m.state === 'listening' ? 'ready on ' + m.listen + ' (session "' + m.name + '"): connect a receiver to this address' :
        WAITING[m.state] ? WAITING[m.state] :
        m.state === 'held' ? 'stopped: no upstream for too long' :
        m.state === 'error' ? 'error: ' + m.error : 'starting…'
    }
    return {artnet, mtc}
  }
  function tcCls(v) {
    const t = v.timecode || {}, a = tcStat(v).artnet || NOT
    return {artnet: !t.artnet ? '' : (tc.value.running && a.state === 'sending') ? 'good' : a.state === 'error' || a.state === 'held' ? 'badc' : 'warnc',
            mtc: !t.mtc_rtp ? '' : (tc.value.running && (tcStat(v).mtc_rtp || NOT).state === 'sending') ? 'good' :
                 ['error', 'held'].includes((tcStat(v).mtc_rtp || NOT).state) ? 'badc' : (tcStat(v).mtc_rtp || NOT).state === 'listening' ? '' : 'warnc'}
  }

  // ---- config
  async function loadConfig() {
    cfg.value = await api('GET', '/api/config')
    if (!draft.value || !draftDirty.value) initDraft()   // never throw away edits the user is still typing
  }
  const shown = computed(() => cfg.value.active || cfg.value.pending || {})   // what the system runs; before the first apply, what is saved
  const cfgIfaces = computed(() => shown.value.interfaces || [])
  const canon = o => JSON.stringify(o, (k, v) => v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort()) : v)
  const hasPending = computed(() => !!cfg.value.pending && canon(cfg.value.pending) !== canon(cfg.value.active))
  const recent = (a, secs = 600) => a.time && utcMs.value / 1000 - a.time < secs
  // ---- software update
  const swBusy = computed(() => ['checking', 'updating'].includes(sw.value.state))
  const applyBusy = computed(() => ap.value.state === 'applying')
  const swFresh = computed(() => sw.value.time && utcMs.value / 1000 - sw.value.time < 120)
  const swCls = computed(() => { const c = (sw.value.check || {}).state; return c === 'uptodate' ? 'good' : c === 'newer' ? 'warnc' : '' })
  const swText = computed(() => {
    const s = sw.value, c = s.check || {}
    if (s.state === 'checking') return 'Asking GitHub for the latest version…'
    if (s.state === 'updating') return 'Updating: ' + (s.step || 'working') + '…'
    if (s.state === 'done') return 'Updated from ' + (s.from_version || '?') + ' to ' + (s.installed || '?') + '. The page reloads in a moment; log in again.'
    if (s.state === 'error' && !dis('sw', s.time)) return s.error || 'Something went wrong.'
    if (s.state === 'uptodate' || c.state === 'uptodate') return 'You are up to date.'
    if (c.state === 'newer') return (c.ahead_by > 1 ? c.ahead_by + ' newer commits' : 'A newer version') + ' on GitHub: "' + c.message + '"'
    if (c.state === 'local-newer') return 'This box runs a version that is newer than GitHub (a local build).'
    if (c.state) return 'The installed version is not on GitHub (a local build). UPDATE NOW replaces it with the latest: "' + c.message + '"'
    return 'Not checked yet. UPDATE NOW checks first and installs only when there is something newer.'
  })
  async function swAsk(action) {
    busy.value = true
    try { await api('POST', '/api/software', {action}); sw.value = {...sw.value, state: action === 'check' ? 'checking' : 'updating', step: 'Starting', log: []} }
    catch (e) { msg.value = e.message; msgCls.value = 'err' } finally { busy.value = false }
  }
  async function applyNow() {
    busy.value = true
    try { await api('POST', '/api/apply', {}); ap.value = {state: 'applying'} } catch (e) { msg.value = e.message; msgCls.value = 'err' } finally { busy.value = false }
  }
  function blank() {
    return {upstream: {default: ['pool.ntp.org'], backup: ['time.cloudflare.com'], custom: [], local_fallback: false, holdover_hours: null}, interfaces: []}
  }
  // what the wall clock page (/clock/<interface>) can show; the server fills in the same defaults
  const clockFlags = [['seconds', 'Seconds'], ['weekday', 'Weekday'], ['day', 'Day'], ['month', 'Month'], ['year', 'Year'], ['zone', 'Time zone'],
                      ['name', 'Name'], ['sync', 'Warn when there is no upstream'], ['hours12', '12-hour clock'], ['blink', 'Blinking colons']]
  const clockDefaults = () => ({seconds: true, weekday: true, day: true, month: true, year: true, zone: true, name: false, sync: true,
                                hours12: false, blink: true, month_style: 'long', lang: 'en', font: 'ds-digital', fg: '#00ee88', bg: '#000000'})
  function normIface(v) {
    v.name = v.name || v.iface || ''; v.timezone = v.timezone || 'UTC'; v.ntp = v.ntp !== false
    v.timecode = Object.assign({artnet: false, mtc_rtp: false, fps: 25}, v.timecode || {})
    v.clock = Object.assign(clockDefaults(), v.clock || {})
    const to = v.timecode.artnet_dest || 'broadcast'                 // the server stores one value; the form edits it as mode + address
    v.timecode.dest_mode = to === 'broadcast' ? 'broadcast' : 'unicast'
    v.timecode.dest_ip = to === 'broadcast' ? '' : to
    return v
  }
  function initDraft() {
    const src = cfg.value.pending || cfg.value.active || blank()
    const d = JSON.parse(JSON.stringify(src))
    d.upstream = Object.assign({default: [], backup: [], custom: [], local_fallback: false, holdover_hours: null}, d.upstream)
    d.interfaces = (d.interfaces || []).map(normIface)
    for (const k of ['default', 'backup', 'custom']) up[k] = d.upstream[k].join('\n')
    draft.value = d
    baseline.value = snapshot()
  }
  function payload() {
    const d = JSON.parse(JSON.stringify(draft.value))
    for (const k of ['default', 'backup', 'custom']) d.upstream[k] = up[k].split('\n').map(s => s.trim()).filter(Boolean)
    const h = d.upstream.holdover_hours
    d.upstream.holdover_hours = h === '' || h === null || Number.isNaN(Number(h)) ? null : Math.trunc(Number(h))   // an emptied field means never stop
    for (const v of d.interfaces) {
      const t = v.timecode
      t.artnet_dest = t.dest_mode === 'unicast' ? (t.dest_ip || '').trim() : 'broadcast'
      delete t.dest_mode; delete t.dest_ip
    }
    return d
  }
  function snapshot() { return draft.value ? JSON.stringify(payload()) : '' }
  const draftDirty = computed(() => draft.value && snapshot() !== baseline.value)
  // a new row takes the first interface that exists and is not used yet
  const freeIfaces = computed(() => draft.value ? pickable.value.filter(n => !draft.value.interfaces.some(v => v.iface === n)) : [])
  function addIface() {
    const iface = freeIfaces.value[0]
    if (iface) draft.value.interfaces.push(normIface({iface, name: iface}))
  }
  // a row whose interface changes keeps a name the user typed, but follows the interface while the name was just its name
  function pickIface(v, iface) {
    if (!v.name || v.name === v.iface) v.name = iface
    v.iface = iface
  }
  async function save() {
    busy.value = true; msg.value = ''
    try {
      const d = await api('PUT', '/api/config', payload())
      cfg.value.pending = d.pending
      initDraft()
      msg.value = 'Saved. Press APPLY TO SYSTEM at the top to activate it.'; msgCls.value = 'ok'
    } catch (e) { msg.value = e.message; msgCls.value = 'err' } finally { busy.value = false }
  }
  async function changePw() {
    busy.value = true; msg.value = ''
    try {
      await api('POST', '/api/password', {old: pw.old, new: pw.new})
      pw.old = pw.new = ''; msg.value = 'Password changed. Other sessions were logged out.'; msgCls.value = 'ok'
    } catch (e) { msg.value = e.message; msgCls.value = 'err' } finally { busy.value = false }
  }
  watch(tab, t => { msg.value = ''; t === 'monitor' ? startLive() : stopLive(); t === 'log' ? startLog() : stopLog() })
  watch(() => ap.value.state, (n, o) => { if (o && n !== o && ['applied', 'error'].includes(n)) loadConfig().catch(() => {}) })

  onMounted(start)
  onUnmounted(stop)
  return {dis, dismiss, logSince, clearLog, showAllLog, sw, swBusy, applyBusy, swFresh, swCls, swText, swAsk, logSel, logLines, logErr, logLoaded, logbox, boots, bootsErr, dt, logCls, loadLog, loadBoots, copyLog, restartNotice, dismissRestart, lastUpdate, collapsed, toggleCard, liveTc, synced, version, tabs, tab, user, needsSetup, lu, lp, loginErr, busy, connected, doLogin, doLogout, draft, up, msg, msgCls, pw,
    ap, recent, applyNow, cfg, shown, tr, chronyRunning, sources, ifaces, pickFor, freeIfaces, pickIface, syncCls, syncTxt, syncIcon, syncName, syncMeta, clockText, offline, selectedSource, offText, trkView, holdText, fmtS, off, offCls, utcNow,
    tzLabel, tzGroups, localTime, tcText, tcCls, tcStat, tc, utcDate, ifAddr, cfgIfaces, hasPending, draftDirty, addIface, save, changePw, clockFlags}
}}).mount('#app')
