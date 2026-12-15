import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process"
import { createInterface, type Interface } from "node:readline"

import type {
  IndexingProgressCallback,
  IngestOptions,
  IngestResult,
  Provider,
  ProviderConfig,
  SearchOptions,
} from "../../types/provider"
import type { ConcurrencyConfig } from "../../types/concurrency"
import type { UnifiedSession } from "../../types/unified"

/**
 * gaius provider for memorybench.
 *
 * gaius (github.com/jkubo/gaius) is a local-first ops-memory engine: one SQLite
 * file, a 384-dim all-MiniLM-L6-v2 index, BM25 + TF-IDF, no network and no API
 * key. It has no HTTP surface, so this provider speaks to `gaius memorybench
 * serve` over newline-delimited JSON on stdio.
 *
 * The child is spawned ONCE in initialize() and kept hot for the whole run.
 * That is deliberate: a cold `gaius` invocation pays ~300ms of Python and model
 * import, and billing that per search would report ~300ms where the ranking
 * itself takes single-digit milliseconds. Keeping it warm is also the honest
 * analogue of production, where gaius runs behind a resident embed daemon.
 *
 * Concurrency is pinned to 1. The bridge is a single stdio pipe with strict
 * request/response pairing — there is no request id in the protocol, so two
 * in-flight requests would interleave and mis-attribute replies. A sequential
 * queue is enforced below rather than trusted to the harness.
 */
export class GaiusProvider implements Provider {
  name = "gaius"

  concurrency: ConcurrencyConfig = {
    default: 1,
    // Search is the measured phase; anything above 1 would corrupt the pipe.
    search: 1,
    ingest: 1,
    indexing: 1,
  }

  private proc: ChildProcessWithoutNullStreams | null = null
  private rl: Interface | null = null
  private pending: Array<(line: string) => void> = []
  private queue: Promise<unknown> = Promise.resolve()
  private stderr = ""

  async initialize(config: ProviderConfig): Promise<void> {
    // `apiKey` is required by ProviderConfig but meaningless here — gaius is
    // local and unauthenticated. GAIUS_BIN lets a caller point at a venv python
    // or an installed entrypoint; the default assumes `gaius` is on PATH.
    const bin = (config.gaiusBin as string) || process.env.GAIUS_BIN || "gaius"
    const args = ((config.gaiusArgs as string[]) || []).concat(["memorybench", "serve"])

    const proc = spawn(bin, args, { stdio: ["pipe", "pipe", "pipe"] })
    this.proc = proc
    proc.stderr.on("data", (b: Buffer) => {
      // sentence-transformers writes load diagnostics to stderr. Keep the tail
      // so a spawn failure reports something better than "stream closed".
      this.stderr = (this.stderr + b.toString()).slice(-4000)
    })

    const rl = createInterface({ input: proc.stdout })
    this.rl = rl
    rl.on("line", (line: string) => {
      const resolve = this.pending.shift()
      if (resolve) resolve(line)
    })

    const exited = new Promise<never>((_, reject) => {
      proc.on("exit", (code) =>
        reject(new Error(`gaius exited with code ${code}\n${this.stderr}`)),
      )
      proc.on("error", (err) =>
        reject(new Error(`could not spawn "${bin}": ${err.message}`)),
      )
    })

    // The bridge announces readiness, so wait for the handshake rather than
    // sleeping. Model load makes the first line take a few seconds.
    const hello = (await Promise.race([this.readLine(), exited])) as string
    const parsed = JSON.parse(hello)
    if (!parsed.ok || !parsed.ready) {
      throw new Error(`gaius bridge did not report ready: ${hello}`)
    }
  }

  private readLine(): Promise<string> {
    return new Promise((resolve) => this.pending.push(resolve))
  }

  /** Serialise every request — the stdio protocol has no request ids. */
  private send<T>(payload: Record<string, unknown>): Promise<T> {
    const run = async (): Promise<T> => {
      const proc = this.proc
      if (!proc) throw new Error("gaius provider used before initialize()")
      const reply = this.readLine()
      proc.stdin.write(JSON.stringify(payload) + "\n")
      const parsed = JSON.parse(await reply)
      if (!parsed.ok) {
        throw new Error(`gaius ${String(payload.op)} failed: ${parsed.error}`)
      }
      return parsed as T
    }
    const next = this.queue.then(run, run)
    // Keep the chain alive after a rejection so one bad question does not
    // poison every subsequent request in a 500-question run.
    this.queue = next.catch(() => undefined)
    return next
  }

  async ingest(sessions: UnifiedSession[], options: IngestOptions): Promise<IngestResult> {
    const res = await this.send<{ documentIds: string[] }>({
      op: "ingest",
      containerTag: options.containerTag,
      sessions,
    })
    return { documentIds: res.documentIds }
  }

  async awaitIndexing(
    result: IngestResult,
    _containerTag: string,
    onProgress?: IndexingProgressCallback,
  ): Promise<void> {
    // gaius indexes synchronously inside ingest — embedding is batched and done
    // before that call returns. There is nothing to poll, so this reports
    // completion immediately rather than faking a progress curve.
    onProgress?.({
      completedIds: result.documentIds,
      failedIds: [],
      total: result.documentIds.length,
    })
  }

  async search(query: string, options: SearchOptions): Promise<unknown[]> {
    const res = await this.send<{ results: unknown[] }>({
      op: "search",
      containerTag: options.containerTag,
      query,
      limit: options.limit ?? 10,
    })
    // `threshold` is intentionally not forwarded. gaius's hybrid blend already
    // applies its own 0.3 cosine floor internally, and the composite score it
    // ranks on is not a 0–1 similarity — passing a similarity cutoff through
    // would silently mean something different here than it does for the
    // vector-store providers.
    return res.results
  }

  async clear(containerTag: string): Promise<void> {
    await this.send({ op: "clear", containerTag })
  }

  /** Not part of the Provider interface — used by the harness teardown/tests. */
  async shutdown(): Promise<void> {
    this.rl?.close()
    this.proc?.stdin.end()
    this.proc?.kill()
    this.proc = null
  }
}
