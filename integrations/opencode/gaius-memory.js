// Generic OpenCode memory plugin for Gaius (OSS).
//
// Calls the local `gaius-hook` and `gaius opencode-scope` CLIs so OpenCode gets
// session-start and per-prompt memory strictly for sessions allowed by
// `retire.exclude_dirs.opencode` and strictly for model endpoints listed in
// `opencode.memory_servers` in `~/.gaius/config.yaml` (empty by default).
//
// Memory text never sits inline in stored session history: the plugin writes a
// short placeholder into the message and substitutes the note text only inside
// `http.request` when the outbound URL matches an approved server prefix.
import { execFile } from "node:child_process"
import { existsSync } from "node:fs"
import { randomBytes } from "node:crypto"

const HOME = process.env.HOME || ""
const GAIUS_BIN = process.env.GAIUS_BIN || "gaius"
const HOOK_BIN = process.env.GAIUS_HOOK_BIN || "gaius-hook"
const OFF_FLAG = `${HOME}/.gaius/opencode-inject-disabled`
const HELD_RE = /\[gaius memory ([0-9a-f]{32}): withheld for this model\]/g
const held = (id) => `[gaius memory ${id}: withheld for this model]`

function under(address, list) {
  try {
    const url = new URL(address)
    return list.some((prefix) => {
      const allowed = new URL(prefix)
      return url.origin === allowed.origin
        && !url.username && !url.password
        && `${url.pathname}/`.startsWith(allowed.pathname.replace(/\/*$/, "/"))
    })
  } catch {
    return false
  }
}

const runCmd = (bin, args, stdin = "", timeout = 15000) => new Promise((resolve) => {
  try {
    const child = execFile(bin, args, { timeout, cwd: HOME || undefined, maxBuffer: 2 ** 24 }, (err, out) => {
      resolve({ ok: !err, out: String(out || "") })
    })
    child.stdin?.on("error", () => {})
    child.stdin?.end(stdin)
  } catch {
    resolve({ ok: false, out: "" })
  }
})

async function allowedServers() {
  const res = await runCmd(GAIUS_BIN, ["opencode-scope", "--servers"], "", 5000)
  if (!res.ok || !res.out.trim()) return []
  try {
    const parsed = JSON.parse(res.out)
    return Array.isArray(parsed) ? parsed.filter((x) => typeof x === "string") : []
  } catch {
    return []
  }
}

async function fetchContext(event, payload) {
  const res = await runCmd(HOOK_BIN, [event, "--harness", "opencode"], JSON.stringify(payload), 15000)
  if (!res.ok || !res.out.trim()) return ""
  try {
    const obj = JSON.parse(res.out)
    const text = obj?.hookSpecificOutput?.additionalContext
    return typeof text === "string" ? text : ""
  } catch {
    return ""
  }
}

export async function setup(ctx) {
  const safe = (name, fn) => async (e) => {
    try { await fn(e) } catch (err) { console.error(`gaius-opencode: ${name}:`, err) }
  }
  const notes = new Map()
  const sessions = new Map()
  const stateOf = (id) => {
    if (!sessions.has(id)) sessions.set(id, { prompts: [], startId: "", servers: null })
    return sessions.get(id)
  }
  const keep = (text) => {
    if (!text) return ""
    const id = randomBytes(16).toString("hex")
    notes.set(id, text)
    return id
  }
  const maySend = async (url, s) => under(url, await (s.servers ??= allowedServers()))
  const worthLookup = async (sessionID, model) => {
    const info = await ctx.session.get({ sessionID })
    model ??= info.model ?? (await ctx.model.default()).data
    const provider = await ctx.provider.get({ providerID: model.providerID })
    return maySend(provider.data.settings?.baseURL, stateOf(sessionID))
  }

  await ctx.session.hook("prompt", safe("prompt", async (e) => {
    if (existsSync(OFF_FLAG)) return
    const info = await ctx.session.get({ sessionID: e.sessionID })
    if (info.parentID || e.metadata?.sessionOrigin) return
    const s = stateOf(e.sessionID)
    s.servers = null
    if (!(await worthLookup(e.sessionID).catch(() => false))) return
    const cwd = info.location?.directory || ""
    if (!s.startId) {
      const startText = await fetchContext("SessionStart", {
        hook_event_name: "SessionStart",
        session_id: e.sessionID,
        cwd,
        source: "startup",
      })
      s.startId = keep(startText)
    }
    const promptText = await fetchContext("UserPromptSubmit", {
      hook_event_name: "UserPromptSubmit",
      session_id: e.sessionID,
      cwd,
      prompt: e.prompt?.text || "",
    })
    const noteId = keep(promptText)
    if (noteId) s.prompts.push({ queued: e.delivery === "queue", id: noteId })
  }))

  await ctx.session.hook("context", safe("context", async (e) => {
    if (existsSync(OFF_FLAG) || !(await worthLookup(e.sessionID, e.model))) return
    const s = stateOf(e.sessionID)
    if (s.startId && notes.has(s.startId)) {
      e.system.push({ type: "text", text: held(s.startId) })
    }
  }))

  await ctx.session.hook("experimental.step", safe("step", async (e) => {
    if (existsSync(OFF_FLAG)) return
    const s = stateOf(e.sessionID)
    const now = s.prompts.filter((p) => e.first || !p.queued)
    s.prompts = s.prompts.filter((p) => !now.includes(p))
    for (const p of now) {
      if (notes.has(p.id)) {
        e.messages.push({ text: held(p.id), description: "Gaius memory", metadata: { source: "gaius" } })
      }
    }
  }))

  await ctx.session.hook("http.request", safe("http.request", async (e) => {
    if (e.kind !== "primary" || existsSync(OFF_FLAG)) return
    const body = await e.request.clone().text()
    if (!HELD_RE.test(body)) return
    HELD_RE.lastIndex = 0
    const s = stateOf(e.sessionID)
    if (!(await maySend(e.request.url, s))) return
    const replaced = body.replace(HELD_RE, (full, id) => {
      const text = notes.get(id)
      return text ? JSON.stringify(text).slice(1, -1) : full
    })
    e.request = new Request(e.request, { body: replaced })
  }))
}
