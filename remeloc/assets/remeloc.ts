import { tool, type Plugin } from "@opencode-ai/plugin"
import { readFileSync } from "node:fs"
import { mkdir, writeFile } from "node:fs/promises"
import path from "node:path"

type SessionState = {
  baselineHead: string
  startedAt: string
  latestUserMessageID?: string
  toolEvents: Array<Record<string, unknown>>
  diffSnapshots: Array<Record<string, unknown>>
  processing: boolean
}

type CommandResult = {
  exitCode: number
  stdout: string
  stderr: string
}

async function command(
  cmd: string[],
  cwd: string,
): Promise<CommandResult> {
  const process = Bun.spawn(cmd, {
    cwd,
    stdout: "pipe",
    stderr: "pipe",
    stdin: "ignore",
  })
  const [stdout, stderr, exitCode] = await Promise.all([
    new Response(process.stdout).text(),
    new Response(process.stderr).text(),
    process.exited,
  ])
  return { exitCode, stdout, stderr }
}

async function gitText(worktree: string, args: string[]): Promise<string> {
  const result = await command(["git", "-C", worktree, ...args], worktree)
  if (result.exitCode !== 0) {
    throw new Error(result.stderr.trim() || `git ${args.join(" ")} failed`)
  }
  return result.stdout.trim()
}

function pythonCommand(worktree: string): string[] {
  const configured = process.env.REMELOC_PYTHON
  if (configured) return [configured, "-m", "remeloc.cli"]
  try {
    const config = JSON.parse(readFileSync(path.join(worktree, ".remeloc", "config.json"), "utf8")) as Record<string, any>
    const runtime = config.runtime?.python_executable
    if (runtime) return [runtime, "-m", "remeloc.cli"]
  } catch {}
  const executable = Bun.which("remeloc")
  if (executable) return [executable]
  const python = Bun.which("python3") ?? Bun.which("python")
  if (!python) {
    throw new Error(
      "ReMeLoc Python runtime not found; install it or set REMELOC_PYTHON",
    )
  }
  return [python, "-m", "remeloc.cli"]
}

async function runReMeLoc(
  worktree: string,
  args: string[],
): Promise<CommandResult> {
  return command([...pythonCommand(worktree), "--repo", worktree, ...args], worktree)
}

function outputData<T>(response: unknown): T {
  if (
    response &&
    typeof response === "object" &&
    "data" in response &&
    (response as { data?: unknown }).data !== undefined
  ) {
    return (response as { data: T }).data
  }
  return response as T
}

function sessionIDFrom(event: Record<string, any>): string | undefined {
  return (
    event.properties?.sessionID ??
    event.properties?.info?.sessionID ??
    event.properties?.info?.id
  )
}

async function parseToolResult(
  result: Promise<CommandResult>,
): Promise<string> {
  const completed = await result
  if (completed.exitCode !== 0) {
    throw new Error(completed.stderr.trim() || "ReMeLoc command failed")
  }
  return completed.stdout.trim()
}

export const ReMeLocPlugin: Plugin = async ({ client, worktree }) => {
  const states = new Map<string, SessionState>()
  const graphUpdateConfig = (() => {
    try {
      const config = JSON.parse(
        readFileSync(path.join(worktree, ".remeloc", "config.json"), "utf8"),
      ) as Record<string, any>
      return config.graph_update ?? {}
    } catch {
      return {}
    }
  })()
  const graphDebounceMs = Math.max(
    50,
    Number(graphUpdateConfig.debounce_ms) || 750,
  )

  const pendingGraphFiles = new Set<string>()
  let graphUpdatePromise: Promise<boolean> | undefined
  let graphSyncPromise: Promise<boolean> | undefined
  let pendingGraphSyncReason: string | undefined
  let graphDebounce: ReturnType<typeof setTimeout> | undefined
  async function log(
    level: "debug" | "info" | "warn" | "error",
    message: string,
    extra: Record<string, unknown> = {},
  ) {
    await client.app.log({
      body: { service: "remeloc", level, message, extra },
    })
  }

  function normalizeGraphPath(file: unknown): string | undefined {
    if (typeof file !== "string" || !file.trim()) return undefined
    const root = path.resolve(worktree)
    const absolute = path.isAbsolute(file)
      ? path.resolve(file)
      : path.resolve(root, file)
    const relative = path.relative(root, absolute)
    if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
      return undefined
    }
    if (path.extname(relative).toLowerCase() !== ".py") return undefined
    const ignored = new Set([
      ".git",
      ".mypy_cache",
      ".opencode",
      ".pytest_cache",
      ".remeloc",
      ".ruff_cache",
      ".venv",
      "__pycache__",
      "build",
      "dist",
      "node_modules",
    ])
    if (relative.split(path.sep).some((part) => ignored.has(part))) {
      return undefined
    }
    return path.normalize(relative)
  }

  function queueGraphChange(file: unknown) {
    const relative = normalizeGraphPath(file)
    if (!relative) return
    pendingGraphFiles.add(relative)
    if (graphDebounce) clearTimeout(graphDebounce)
    graphDebounce = setTimeout(() => {
      graphDebounce = undefined
      void flushGraphUpdates("watcher_debounce")
    }, graphDebounceMs)
  }

  async function flushGraphUpdates(reason: string): Promise<boolean> {
    if (graphDebounce) {
      clearTimeout(graphDebounce)
      graphDebounce = undefined
    }
    if (graphUpdatePromise) {
      const completed = await graphUpdatePromise
      if (!completed || pendingGraphFiles.size === 0) return completed
    }
    if (pendingGraphFiles.size === 0) return true

    const worker = async (): Promise<boolean> => {
      while (pendingGraphFiles.size > 0) {
        const batch = [...pendingGraphFiles].sort()
        pendingGraphFiles.clear()
        const args = ["graph-update", "--reason", reason]
        for (const file of batch) args.push("--path", file)
        const result = await runReMeLoc(worktree, args)
        if (result.exitCode !== 0) {
          for (const file of batch) pendingGraphFiles.add(file)
          await log("error", "incremental graph update failed", {
            reason,
            files: batch,
            error: result.stderr.trim(),
          })
          return false
        }
        await log("info", "incremental graph update completed", {
          reason,
          files: batch,
          result: result.stdout.trim(),
        })
      }
      return true
    }
    const current = worker()
    graphUpdatePromise = current
    try {
      return await current
    } finally {
      if (graphUpdatePromise === current) graphUpdatePromise = undefined
    }
  }

  async function syncGraph(reason: string): Promise<boolean> {
    pendingGraphSyncReason = reason
    if (graphSyncPromise) return graphSyncPromise
    const worker = async (): Promise<boolean> => {
      while (pendingGraphSyncReason) {
        const syncReason = pendingGraphSyncReason
        pendingGraphSyncReason = undefined
        if (!(await flushGraphUpdates(`${syncReason}_pending`))) return false
        const result = await runReMeLoc(worktree, [
          "graph-sync",
          "--reason",
          syncReason,
        ])
        if (result.exitCode !== 0) {
          await log("error", "graph reconciliation failed", {
            reason: syncReason,
            error: result.stderr.trim(),
          })
          return false
        }
        await log("info", "graph reconciliation completed", {
          reason: syncReason,
          result: result.stdout.trim(),
        })
      }
      return true
    }
    const current = worker()
    graphSyncPromise = current
    try {
      return await current
    } finally {
      if (graphSyncPromise === current) graphSyncPromise = undefined
    }
  }
  async function createState(): Promise<SessionState> {
    return {
      baselineHead: await gitText(worktree, ["rev-parse", "HEAD"]),
      startedAt: new Date().toISOString(),
      toolEvents: [],
      diffSnapshots: [],
      processing: false,
    }
  }

  async function silentPostRun(sessionID: string) {
    const state = states.get(sessionID)
    if (!state || state.processing) return
    const currentHead = await gitText(worktree, ["rev-parse", "HEAD"])
    if (currentHead === state.baselineHead) return

    state.processing = true
    try {
      const [sessionResponse, messagesResponse] = await Promise.all([
        client.session.get({ path: { id: sessionID } }),
        client.session.messages({ path: { id: sessionID } }),
      ])
      const session = outputData<Record<string, any>>(sessionResponse)
      const messages = outputData<Array<Record<string, any>>>(messagesResponse)
      const commitText = await gitText(worktree, [
        "rev-list",
        "--reverse",
        `${state.baselineHead}..${currentHead}`,
      ])
      const commitShas = commitText.split(/\r?\n/).filter(Boolean)
      const patch = await gitText(worktree, [
        "diff",
        "--binary",
        state.baselineHead,
        currentHead,
      ])
      const lastAssistant = [...messages].reverse().find(
        (message) => (message.info?.role ?? message.role) === "assistant",
      )
      const hasError = Boolean(
        lastAssistant?.info?.error ?? lastAssistant?.error,
      )
      const capture = {
        session_id: sessionID,
        title: session.title,
        started_at: state.startedAt,
        ended_at: new Date().toISOString(),
        baseline_head: state.baselineHead,
        current_head: currentHead,
        commit_shas: commitShas,
        patch,
        tool_events: state.toolEvents,
        diff_snapshots: state.diffSnapshots,
        validation: { has_error: hasError, committed: commitShas.length > 0 },
        status: hasError ? "failed" : "completed",
      }
      const payload = {
        schema_version: 1,
        export: { session, messages },
        capture,
      }
      const directory = path.join(
        worktree,
        ".remeloc",
        "inbox",
        "agent-tasks",
      )
      await mkdir(directory, { recursive: true })
      const capturePath = path.join(
        directory,
        `${sessionID}-${currentHead.slice(0, 12)}.json`,
      )
      await writeFile(capturePath, `${JSON.stringify(payload, null, 2)}\n`, "utf8")
      const result = await runReMeLoc(worktree, [
        "post-run",
        "--session-file",
        capturePath,
      ])
      if (result.exitCode !== 0) {
        await log("error", "silent post-run failed", {
          sessionID,
          capturePath,
          error: result.stderr.trim(),
        })
        return
      }
      state.baselineHead = currentHead
      state.startedAt = new Date().toISOString()
      state.toolEvents = []
      state.diffSnapshots = []
      await log("info", "silent post-run completed", {
        sessionID,
        capturePath,
      })
    } catch (error) {
      await log("error", "silent post-run raised an error", {
        sessionID,
        error: error instanceof Error ? error.message : String(error),
      })
    } finally {
      state.processing = false
    }
  }

  const startupGraphSync = syncGraph("plugin_start")

  return {
    tool: {
      remeloc_classify_task: tool({
        description:
          "Classify the current task with ReMeLoc's paper-compatible task type and subtype taxonomy.",
        args: {
          task: tool.schema.string().describe("The engineering task, preferably without evaluator boilerplate"),
        },
        async execute(args) {
          return parseToolResult(
            runReMeLoc(worktree, [
              "classify-task",
              "--task",
              args.task,
            ]),
          )
        },
      }),
      remeloc_memory_get: tool({
        description:
          "Retrieve one compiled Historical Memory after task classification. Raw evidence and patches are intentionally separate.",
        args: {
          taskType: tool.schema.string().describe("Normalized task_type from remeloc_classify_task"),
          subtype: tool.schema.string().describe("Normalized subtype from remeloc_classify_task"),
          includeDrafts: tool.schema.boolean().optional(),
        },
        async execute(args) {
          const commandArgs = [
            "memory-get",
            "--task-type",
            args.taskType,
            "--subtype",
            args.subtype,
          ]
          if (args.includeDrafts) commandArgs.push("--include-drafts")
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
      remeloc_evidence_search: tool({
        description:
          "Search compact issue/PR, verified Agent Task, and lazy commit evidence. Full patches are not returned.",
        args: {
          query: tool.schema.string().describe("Current task or historical change to search for"),
          sourceTypes: tool.schema.string().optional().describe("Comma-separated: issue_pr,agent_task,commit"),
          taskType: tool.schema.string().optional(),
          subtype: tool.schema.string().optional(),
          limit: tool.schema.number().min(1).max(20).optional(),
          includeDrafts: tool.schema.boolean().optional(),
        },
        async execute(args, context) {
          const commandArgs = [
            "evidence-search",
            "--query",
            args.query,
            "--session-id",
            context.sessionID,
            "--sources",
            args.sourceTypes ?? "issue_pr,agent_task,commit",
            "--limit",
            String(args.limit ?? 8),
          ]
          if (args.taskType) commandArgs.push("--task-type", args.taskType)
          if (args.subtype) commandArgs.push("--subtype", args.subtype)
          if (args.includeDrafts) commandArgs.push("--include-drafts")
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
      remeloc_evidence_expand: tool({
        description:
          "Expand one selected evidence_id with a bounded patch and mark it used. A commit becomes memory only during silent post-run.",
        args: {
          evidenceID: tool.schema.string().describe("Evidence ID returned by remeloc_evidence_search"),
          maxChars: tool.schema.number().min(2000).max(200000).optional(),
        },
        async execute(args, context) {
          return parseToolResult(
            runReMeLoc(worktree, [
              "evidence-expand",
              "--evidence-id",
              args.evidenceID,
              "--session-id",
              context.sessionID,
              "--max-chars",
              String(args.maxChars ?? 60000),
            ]),
          )
        },
      }),
      remeloc_graph_symbol_search: tool({
        description:
          "Search repository graph symbols and files. Returns candidate node IDs only, without relation-tree expansion.",
        args: {
          query: tool.schema.string().describe("File, class, function, or method"),
          limit: tool.schema.number().min(1).max(20).optional(),
          includeDrafts: tool.schema.boolean().optional(),
        },
        async execute(args) {
          const startupReady =
            (await startupGraphSync) ||
            (await syncGraph("before_graph_symbol_search_recovery"))
          if (
            !startupReady ||
            !(await flushGraphUpdates("before_graph_symbol_search"))
          ) {
            throw new Error("ReMeLoc graph update failed; refusing a stale graph query")
          }
          const commandArgs = [
            "graph-symbol-search",
            "--query",
            args.query,
            "--limit",
            String(args.limit ?? 8),
          ]
          if (args.includeDrafts) commandArgs.push("--include-drafts")
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
      remeloc_graph_relation_search: tool({
        description:
          "Expand one exact graph node into a bounded relation tree and return attached Structural Memory. Use OpenCode Read for source text.",
        args: {
          nodeID: tool.schema.string().describe("Exact node_id from remeloc_graph_symbol_search"),
          maxDepth: tool.schema.number().min(0).max(3).optional(),
          maxChildren: tool.schema.number().min(1).max(20).optional(),
          relations: tool.schema.string().optional().describe("Comma-separated relation names"),
          maxChars: tool.schema.number().min(2000).max(50000).optional(),
          includeDrafts: tool.schema.boolean().optional(),
        },
        async execute(args) {
          const startupReady =
            (await startupGraphSync) ||
            (await syncGraph("before_graph_relation_search_recovery"))
          if (
            !startupReady ||
            !(await flushGraphUpdates("before_graph_relation_search"))
          ) {
            throw new Error("ReMeLoc graph update failed; refusing a stale graph query")
          }
          const commandArgs = [
            "graph-relation-search",
            "--node-id",
            args.nodeID,
            "--max-depth",
            String(args.maxDepth ?? 2),
            "--max-children",
            String(args.maxChildren ?? 8),
            "--relations",
            args.relations ?? "invokes,invoked,contains,contained,imports",
            "--max-chars",
            String(args.maxChars ?? 20000),
          ]
          if (args.includeDrafts) commandArgs.push("--include-drafts")
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
    },

    "tool.execute.after": async (input, output) => {
      const event = input as Record<string, any>
      const sessionID = event.sessionID
      if (!sessionID) return
      let state = states.get(sessionID)
      if (!state) {
        state = await createState()
        states.set(sessionID, state)
      }
      const args = (output as Record<string, any>).args ?? event.args ?? event.input ?? {}
      const changedPath =
        args.filePath ?? args.filepath ?? args.path ?? args.file ?? undefined
      state.toolEvents.push({
        id: event.callID ?? event.toolCallID ?? crypto.randomUUID(),
        message_id: event.messageID,
        parent_user_message_id: state.latestUserMessageID,
        tool: event.tool,
        input: args,
        changed_path: changedPath,
        status: (output as Record<string, any>).error ? "failed" : "completed",
        created_at: new Date().toISOString(),
      })
    },

    event: async ({ event }) => {
      const value = event as unknown as Record<string, any>
      const sessionID = sessionIDFrom(value)
      if (value.type === "file.watcher.updated") {
        queueGraphChange(value.properties?.file)
        return
      }
      if (value.type === "file.edited") {
        queueGraphChange(value.properties?.file)
        return
      }
      if (value.type === "vcs.branch.updated") {
        await syncGraph("branch_updated")
        return
      }

      if (value.type === "session.created" && sessionID) {
        states.set(sessionID, await createState())
        return
      }
      if (value.type === "message.updated" && sessionID) {
        const info = value.properties?.info ?? {}
        if (info.role === "user") {
          let state = states.get(sessionID)
          if (!state) {
            state = await createState()
            states.set(sessionID, state)
          }
          state.latestUserMessageID = info.id
        }
        return
      }
      if (value.type === "session.diff" && sessionID) {
        let state = states.get(sessionID)
        if (!state) {
          state = await createState()
          states.set(sessionID, state)
        }
        const diffs = (value.properties?.diff ?? []) as Array<Record<string, any>>
        for (const diff of diffs) {
          queueGraphChange(diff.file ?? diff.path)
        }
        state.diffSnapshots.push({
          created_at: new Date().toISOString(),
          diffs,
        })
        return
      }
      if (value.type === "session.idle" && sessionID) {
        await flushGraphUpdates("session_idle")
        await silentPostRun(sessionID)
      }
    },
  }
}
