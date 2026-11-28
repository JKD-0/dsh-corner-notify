/**
 * Host half of dsh-notify-ai: watches every live DSH session and publishes a
 * small state file that the always-on-top corner window reads.
 *
 * The window is a separate Python/tkinter process because "always on top" and
 * "second monitor" are Windows concepts the browser page cannot reach. This
 * half owns the truth: it listens to the Host events that already describe a
 * session (running / waiting for an answer / finished), folds them into a
 * plain list, and writes that list atomically. The window only draws.
 *
 * State file: <dsh home>/notify_ai/state.json
 */

import { spawn, execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** Cordis function-plugin name. */
export const name = 'dsh-notify'

/** The browser HTTP carrier this plugin answers the "which session is open" post on. */
export const inject = ['webServer']

/** Route the browser half posts the open session to. */
export const ACTIVE_PATH = '/dsh-notify/active'

const HERE = dirname(fileURLToPath(import.meta.url))
const DSH_HOME = process.env.DSH_HOME || join(homedir(), '.dsh')
const STATE_DIR = join(DSH_HOME, 'notify_ai')
const STATE_FILE = join(STATE_DIR, 'state.json')
const WINDOW_PID_FILE = join(STATE_DIR, 'window.pid')
const WINDOW_SCRIPT = join(HERE, '通知窗_ai.pyw')

/** A finished dot stays until the user acked it or this much time passed. */
const DONE_TTL_MS = 30 * 60 * 1000
/** Heartbeat: the window hides itself when this stops arriving. */
const HEARTBEAT_MS = 5_000
/** How often to check that the corner window is still alive. */
const WINDOW_WATCH_MS = 4_000
/** Coalesce bursts of status events into one write. */
const PUBLISH_DEBOUNCE_MS = 60

/**
 * One visible session.
 * @typedef {{
 *   id: string,
 *   title: string,
 *   cwd: string,
 *   status: 'running' | 'waiting' | 'done',
 *   kind: 'question' | 'approval' | null,
 *   since: number,
 *   order: number,
 * }} SessionDot
 */

/** @type {Map<string, SessionDot>} */
const sessions = new Map()
let nextOrder = 0
let publishTimer

/** The session the page last reported as open, and when. */
let activeSession = { id: '', at: 0 }

/** How long a reported open session still counts as "the user is looking at it". */
const LOOKING_AT_MS = 30_000

/** Whether the page is currently showing this session. */
function isLookingAt(id) {
  return activeSession.id === id && Date.now() - activeSession.at < LOOKING_AT_MS
}

/**
 * Record the open session and drop its finished dot: opening the conversation
 * is the acknowledgement, so no corner click is needed.
 * @param {string} id - session id the page reports.
 */
function markActive(id) {
  activeSession = { id, at: Date.now() }
  const dot = sessions.get(id)
  if (dot !== undefined && dot.status === 'done') {
    sessions.delete(id)
    publish()
  }
}

/** Write the current state; the window tolerates a half-written read. */
function publishNow() {
  const now = Date.now()
  for (const [id, dot] of sessions) {
    if (dot.status === 'done' && now - dot.since > DONE_TTL_MS) sessions.delete(id)
  }
  const list = [...sessions.values()].sort((left, right) => left.order - right.order)
  const payload = {
    version: 2,
    plugin: 'dsh-notify-ai',
    updatedAt: now,
    heartbeat: now,
    sessions: list.map(dot => ({
      id: dot.id,
      title: dot.title,
      cwd: dot.cwd,
      status: dot.status,
      kind: dot.kind,
      since: dot.since,
    })),
  }
  try {
    mkdirSync(STATE_DIR, { recursive: true })
    writeFileSync(STATE_FILE, JSON.stringify(payload))
  } catch {
    // A failed write must never disturb a session; the next heartbeat retries.
  }
}

/** Schedule one coalesced publish. */
function publish() {
  if (publishTimer !== undefined) return
  publishTimer = setTimeout(() => {
    publishTimer = undefined
    publishNow()
  }, PUBLISH_DEBOUNCE_MS)
  publishTimer.unref?.()
}

/**
 * Insert or update one dot and publish.
 * @param {string} id - session id.
 * @param {Partial<SessionDot>} patch - fields to change.
 */
function upsert(id, patch) {
  const existing = sessions.get(id)
  if (existing === undefined) {
    sessions.set(id, {
      id,
      title: '',
      cwd: '',
      status: 'running',
      kind: null,
      since: Date.now(),
      order: nextOrder++,
      ...patch,
    })
  } else {
    Object.assign(existing, patch)
  }
  publish()
}

/** Drop a session and publish. */
function remove(id) {
  if (!sessions.delete(id)) return
  publish()
}

/** Resolve an executable through `where`, or null. */
function which(candidate) {
  if (!candidate) return null
  try {
    const found = execFileSync('where', [candidate], { encoding: 'utf8', windowsHide: true })
      .split(/\r?\n/).map(line => line.trim()).find(line => line !== '')
    return found ?? null
  } catch {
    return null
  }
}

/** Absolute fallbacks for a GUI process whose PATH may lack the Python shims. */
function pythonFallbacks() {
  const local = process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local')
  return [
    join(local, 'Python', 'bin', 'pythonw.exe'),
    join(local, 'Programs', 'Python', 'Python314', 'pythonw.exe'),
    join(local, 'Programs', 'Python', 'Python313', 'pythonw.exe'),
  ]
}

/** Find a windowless Python interpreter, or null. */
function findPython() {
  if (process.env.DSH_NOTIFY_PYTHONW && existsSync(process.env.DSH_NOTIFY_PYTHONW)) {
    return process.env.DSH_NOTIFY_PYTHONW
  }
  // Known real interpreters first: the WindowsApps `pythonw.exe` is an
  // execution alias that leaves a launcher process behind for every start.
  for (const candidate of pythonFallbacks()) {
    try {
      if (existsSync(candidate)) return candidate
    } catch {
      // Keep trying.
    }
  }
  for (const candidate of ['pythonw.exe', 'pyw.exe']) {
    const found = which(candidate)
    if (found !== null) return found
  }
  return null
}

/** Start the corner window if it is not already running (it holds a named mutex). */
function startWindow() {
  if (process.platform !== 'win32') return
  const python = findPython()
  if (python === null) return
  try {
    const child = spawn(python, [WINDOW_SCRIPT, STATE_FILE], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    })
    child.on('error', () => {})
    child.unref()
  } catch {
    // No window is not fatal: the session bookkeeping still runs.
  }
}

/** Whether the pid the window recorded still names a live process. */
function windowAlive() {
  try {
    const raw = readFileSync(WINDOW_PID_FILE, 'utf8').trim()
    const pid = Number(raw)
    if (!Number.isInteger(pid) || pid <= 0) return false
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

/** Relaunch the corner window if the user closed it or it crashed. */
function ensureWindow() {
  if (windowAlive()) return
  startWindow()
}

/**
 * Host plugin body: fold session events into the state file and make sure the
 * corner window exists.
 * @param ctx - Host context.
 */
export function apply(ctx) {
  // Seed from the sessions that are already working: a plugin installed while a
  // turn is running has missed that turn's `api-session/added`, and a restarted
  // DSH may announce the running state before the session title exists.
  ctx.effect(() => {
    const agents = ctx.get('agents')
    if (agents === undefined) return () => {}
    let attempts = 0
    let stopped = false

    const run = async () => {
      if (stopped) return
      attempts += 1
      // Titles are projection values; the list endpoint computes them for every
      // session, including the ones that were already open.
      const titles = new Map()
      const controller = ctx.get('sessionController')
      try {
        const value = await controller?.list?.({}, new AbortController().signal)
        const items = Array.isArray(value) ? value : value?.items ?? []
        for (const item of items) {
          const title = item?.projections?.values?.title
          if (typeof title === 'string' && title !== '') titles.set(String(item.sessionId), title)
        }
      } catch {
        // Titles are cosmetic; the dots work without them.
      }
      for (const agent of agents.list()) {
        if (agent.status !== 'running') continue
        const session = agent.session
        if (session === undefined) continue
        if (session.header?.origin === 'subagent') continue
        const id = String(session.id)
        const title = titles.get(id)
        const cwd = session.header?.cwd ?? ''
        const existing = sessions.get(id)
        if (existing === undefined) {
          upsert(id, {
            cwd,
            status: 'running',
            kind: null,
            since: Date.now(),
            ...(title === undefined ? {} : { title }),
          })
        } else {
          const patch = {
            ...(title === undefined || existing.title === title ? {} : { title }),
            ...(cwd === '' || existing.cwd === cwd ? {} : { cwd }),
          }
          if (Object.keys(patch).length > 0) upsert(id, patch)
        }
      }
      const incomplete = [...sessions.values()].some(dot => dot.title === '' || dot.cwd === '')
      if (!incomplete || attempts >= 10) {
        stopped = true
        clearInterval(timer)
      }
    }

    let timer
    const kick = setTimeout(() => {
      run()
      timer = setInterval(run, 2_000)
      timer.unref?.()
    }, 600)
    return () => {
      stopped = true
      clearTimeout(kick)
      if (timer !== undefined) clearInterval(timer)
    }
  }, 'dsh-notify: seed running sessions')

  ctx.effect(() => {
    // Give the own window a moment to settle before covering part of the monitor.
    const kick = setTimeout(ensureWindow, 1_200)
    const watch = setInterval(ensureWindow, WINDOW_WATCH_MS)
    watch.unref?.()
    return () => {
      clearTimeout(kick)
      clearInterval(watch)
    }
  }, 'dsh-notify: corner window')

  ctx.effect(() => {
    publishNow()
    const beat = setInterval(publishNow, HEARTBEAT_MS)
    beat.unref?.()
    return () => clearInterval(beat)
  }, 'dsh-notify: heartbeat')

  ctx.effect(() => ctx.on('session/event', (session, event) => {
    // Titles are generated a message or two in; adopt the latest one cheaply.
    if (event.type !== 'session/title') return
    const id = String(session.id)
    if (!sessions.has(id)) return
    const title = event.data?.title
    if (typeof title === 'string' && title !== '') upsert(id, { title })
  }), 'dsh-notify: session titles')

  ctx.effect(() => ctx.on('api-session/added', (summary) => {
    // Subagents are an implementation detail of their parent session.
    if (summary.origin === 'subagent' || summary.parentSessionId !== undefined) return
    const id = String(summary.sessionId)
    const title = summary.projections?.values?.title ?? ''
    const cwd = summary.cwd ?? ''
    if (!sessions.has(id)) {
      // Only a session that is actually working deserves a dot at boot.
      if (summary.running !== true) return
      upsert(id, { title, cwd, status: 'running', kind: null, since: Date.now() })
      return
    }
    upsert(id, { ...(title ? { title } : {}), ...(cwd ? { cwd } : {}) })
  }), 'dsh-notify: session added')

  ctx.effect(() => ctx.on('api-session/status', (sessionId, running) => {
    const id = String(sessionId)
    const dot = sessions.get(id)
    if (dot === undefined) {
      if (running === true) upsert(id, { status: 'running', kind: null, since: Date.now() })
      return
    }
    if (running === true) {
      if (dot.status === 'done') upsert(id, { status: 'running', kind: null, since: Date.now() })
      return
    }
    // A turn closed. Waiting-for-answer also ends here, so keep the dot visible
    // as finished instead of silently dropping it — unless the page is showing
    // that very conversation, where a dot would tell the user what they see.
    if (isLookingAt(id)) {
      if (sessions.delete(id)) publish()
      return
    }
    if (dot.status !== 'done') upsert(id, { status: 'done', kind: null, since: Date.now() })
  }), 'dsh-notify: session status')

  ctx.effect(() => ctx.on('api-session/removed', (sessionId) => {
    remove(String(sessionId))
  }), 'dsh-notify: session removed')

  // A pending human interaction keeps the session `running` on the Host, so the
  // only way to tell "working" from "blocked on me" is these two waterfalls.
  const watchInteraction = (eventName, kind) => ctx.effect(() => ctx.on(eventName, async (request, next) => {
    const id = request?.agent?.id === undefined ? undefined : String(request.agent.id)
    const dot = id === undefined ? undefined : sessions.get(id)
    if (dot === undefined) return next()
    upsert(id, { status: 'waiting', kind, since: Date.now() })
    try {
      return await next()
    } finally {
      const current = sessions.get(id)
      if (current !== undefined && current.status === 'waiting' && current.kind === kind) {
        upsert(id, { status: 'running', kind: null, since: Date.now() })
      }
    }
  }), `dsh-notify: ${kind} watch`)

  watchInteraction('user-questions/request', 'question')
  watchInteraction('approval/request', 'approval')

  // The browser half reports the conversation it is showing; opening it is the
  // acknowledgement, so the finished dot never needs a corner click.
  ctx.effect(() => ctx.webServer.register({
    kind: 'exact',
    auth: 'required',
    path: ACTIVE_PATH,
    handler: (req, res, peer) => {
      if (peer?.principal.kind !== 'owner') {
        res.statusCode = 403
        res.end()
        return
      }
      if (req.method !== 'POST') {
        res.statusCode = 405
        res.setHeader('allow', 'POST')
        res.end()
        return
      }
      // String(undefined) never matches, so a missing query stays a bad request.
      const url = new URL(String(req.url), 'http://localhost')
      const session = url.searchParams.get('session')
      if (session === null || session === '') {
        res.statusCode = 400
        res.end()
        return
      }
      markActive(session)
      res.statusCode = 204
      res.end()
    },
  }), `dsh-notify: POST ${ACTIVE_PATH}`)
}
