import { tool, type Plugin } from "@opencode-ai/plugin"
import { existsSync, readFileSync } from "node:fs"
import { mkdir, writeFile } from "node:fs/promises"
import path from "node:path"

type SessionState = {
  baselineHead: string
  startedAt: string
  latestUserMessageID?: string
  toolEvents: Array<Record<string, unknown>>
  diffSnapshots: Array<Record<string, unknown>>
  processing: boolean
  experienceResult?: string
  memoryAttempted?: boolean
  historyResult?: string
  memoryEmpty?: boolean
  classification?: { taskType: string; subtype: string }
  sourceCandidateSeen?: boolean
  relationSearched?: boolean
  relationGateWarned?: boolean
  inspectionCount?: number
  sourceEditSeen?: boolean
  postEditValidationCount?: number
  postEditBudgetWarned?: boolean
  preCommitReviewWarned?: boolean
  preCommitDiffReviewed?: boolean
  workaroundRemovalRequested?: boolean
  workaroundIdentifiers?: string[]
  commitSearchAttempted?: boolean
  commitSearchResult?: string
}

type CommandResult = {
  exitCode: number
  stdout: string
  stderr: string
}

const GRAPH_SOURCE_SUFFIXES = [
  ".d.ets", ".d.ts", ".ets", ".tsx", ".ts",
  ".jsx", ".mjs", ".cjs", ".js", ".py",
]
const GRAPH_CONFIG_FILES = new Set([
  "app.json5",
  "build-profile.json5",
  "module.json5",
  "oh-package.json5",
  "main_pages.json",
  "route_map.json",
  "router_map.json",
])

async function command(cmd: string[], cwd: string): Promise<CommandResult> {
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
    const config = JSON.parse(
      readFileSync(path.join(worktree, ".remeloc", "config.json"), "utf8"),
    ) as Record<string, any>
    const runtime = config.runtime?.python_executable
    if (runtime) return [runtime, "-m", "remeloc.cli"]
  } catch {}
  const executable = Bun.which("remeloc")
  if (executable) return [executable]
  const python = Bun.which("python3") ?? Bun.which("python")
  if (!python) {
    throw new Error("ReMeLoc Python runtime not found; install it or set REMELOC_PYTHON")
  }
  return [python, "-m", "remeloc.cli"]
}

async function runReMeLoc(worktree: string, args: string[]): Promise<CommandResult> {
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

function repositoryRelativePath(value: string, worktree: string): string | undefined {
  const relative = path.relative(worktree, path.resolve(worktree, value))
  if (!relative || relative === ".." || relative.startsWith(`..${path.sep}`)) {
    return undefined
  }
  return relative.replaceAll("\\", "/")
}

function isGraphPath(value: unknown, worktree: string): value is string {
  if (typeof value !== "string" || !value.trim()) return false
  const relative = repositoryRelativePath(value, worktree)
  if (!relative) return false
  const parts = relative.split("/").filter(Boolean)
  if (parts.some((part) => part.startsWith(".") && part !== "." && part !== "..")) {
    return false
  }
  const normalized = relative.toLowerCase()
  const filename = normalized.split("/").at(-1) ?? normalized
  return (
    GRAPH_SOURCE_SUFFIXES.some((suffix) => normalized.endsWith(suffix)) ||
    GRAPH_CONFIG_FILES.has(filename)
  )
}

function diffPaths(value: unknown, worktree: string): string[] {
  if (!Array.isArray(value)) return []
  const result: string[] = []
  for (const item of value) {
    if (!item || typeof item !== "object") continue
    const record = item as Record<string, unknown>
    for (const key of ["file", "path", "filePath", "filename", "oldPath", "newPath"]) {
      if (isGraphPath(record[key], worktree)) result.push(record[key])
    }
  }
  return [...new Set(result)]
}

async function parseToolResult(result: Promise<CommandResult>): Promise<string> {
  const completed = await result
  if (completed.exitCode !== 0) {
    throw new Error(completed.stderr.trim() || "ReMeLoc command failed")
  }
  return completed.stdout.trim()
}

function isAbsoluteLike(value: string): boolean {
  return path.isAbsolute(value) || /^[/\\]|^[A-Za-z]:[/\\]/.test(value)
}

function isInsideWorktree(worktree: string, value: string): boolean {
  const relative = path.relative(path.resolve(worktree), path.resolve(value))
  return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative))
}

function rewriteRepositoryPath(worktree: string, value: unknown, allowRoot: boolean): string | undefined {
  if (typeof value !== "string" || !value.trim() || !isAbsoluteLike(value)) return undefined
  if (isInsideWorktree(worktree, value)) return undefined

  const pieces = value.replaceAll("\\", "/").split("/").filter(Boolean)
  for (let index = 0; index < pieces.length; index += 1) {
    const candidate = path.join(worktree, ...pieces.slice(index))
    if (existsSync(candidate)) return candidate
  }
  if (allowRoot && pieces.some((part) => /^workspace-[A-Za-z0-9]+$/i.test(part))) {
    return worktree
  }
  return path.join(worktree, ".remeloc", "invalid-external-path")
}

function shellGuardReason(worktree: string, value: unknown): string | undefined {
  if (typeof value !== "string" || !value.trim()) return undefined
  const command = value.trim()
  const cdPattern = /(?:^|[;&|]\s*)cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))/g
  for (const match of command.matchAll(cdPattern)) {
    const destination = match[1] ?? match[2] ?? match[3] ?? ""
    if (
      isAbsoluteLike(destination) &&
      !isInsideWorktree(worktree, destination)
    ) {
      return `refused shell cd outside the active repository: ${destination}`
    }
  }
  const outsideRepository = (candidate: string): boolean => (
    isAbsoluteLike(candidate) && !isInsideWorktree(worktree, candidate)
  )
  const shellMutation =
    /(?:^|[;&|]\s*)(?:rm|unlink|rmdir|touch|mkdir)\s+(?:-[^\s]+\s+)*(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))/gi
  for (const match of command.matchAll(shellMutation)) {
    const target = match[1] ?? match[2] ?? match[3] ?? ""
    if (outsideRepository(target)) {
      return `refused shell mutation outside the active repository: ${target}`
    }
  }
  const shellRedirection = /(?:^|[^>])>{1,2}\s*(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))/g
  for (const match of command.matchAll(shellRedirection)) {
    const target = match[1] ?? match[2] ?? match[3] ?? ""
    if (outsideRepository(target)) {
      return `refused shell write outside the active repository: ${target}`
    }
  }
  const shellTee = /(?:^|[;&|]\s*)tee\s+(?:-[^\s]+\s+)*(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))/gi
  for (const match of command.matchAll(shellTee)) {
    const target = match[1] ?? match[2] ?? match[3] ?? ""
    if (outsideRepository(target)) {
      return `refused shell write outside the active repository: ${target}`
    }
  }
  const packageInstall =
    /(?:^|[;&|]\s*)(?:npm|pnpm|yarn|bun|pip|pip3)\s+(?:install|add)\b/i
  const pythonPackageInstall =
    /(?:^|[;&|]\s*)python(?:3)?\s+-m\s+pip\s+install\b/i
  const autoInstallingNpx = /(?:^|[;&|]\s*)npx\s+(?:--yes\b|-y\b)/i
  const rootFilesystemScan = /(?:^|[;&|]\s*)find\s+\/(?:\s|$)/i
  const rawCommitPatch =
    /(?:^|[;&|]\s*)git(?:\s+-C\s+(?:"[^"]+"|'[^']+'|\S+))?\s+show\s+(?:--\S+\s+)*([0-9a-f]{7,40})(?::\S+)?/i
  const rawCommitMatch = command.match(rawCommitPatch)
  if (rawCommitMatch) {
    return `call remeloc_commit_expand directly with SHA ${rawCommitMatch[1]}; commit search is not a prerequisite and must not be retried`
  }
  if (rootFilesystemScan.test(command)) {
    return "refused unbounded root-filesystem scan; inspect only the active repository"
  }
  if (
    packageInstall.test(command) ||
    pythonPackageInstall.test(command) ||
    autoInstallingNpx.test(command)
  ) {
    return "refused dependency download/install during the task; use only the repository's already-installed checks"
  }
  return undefined
}

function gitSubcommandPattern(subcommands: string): RegExp {
  const argument = String.raw`(?:"[^"]+"|'[^']+'|\S+)`
  const globalOption = String.raw`(?:` + [
    String.raw`(?:-C|-c)\s+${argument}`,
    String.raw`--(?:git-dir|work-tree)(?:=${argument}|\s+${argument})`,
  ].join("|") + String.raw`)`
  return new RegExp(
    String.raw`^git(?:\s+${globalOption})*\s+(?:${subcommands})\b`,
    "i",
  )
}

function hasGitSubcommandShell(value: unknown, subcommands: string): boolean {
  if (typeof value !== "string" || !value.trim()) return false
  return value
    .split(/&&|\|\||[;|\n]/)
    .map((segment) => segment.trim())
    .some((segment) => gitSubcommandPattern(subcommands).test(segment))
}

function isGitCommitShell(value: unknown): boolean {
  return hasGitSubcommandShell(value, "commit")
}

function isFinalizationShell(value: unknown): boolean {
  if (typeof value !== "string" || !value.trim()) return false
  if (isGitCommitShell(value)) return true

  const segments = value
    .split(/&&|\|\||[;\n]/)
    .map((segment) => segment.trim())
    .filter(Boolean)
  if (!segments.length) return false
  const gitFinalization = gitSubcommandPattern("status|diff|add|commit|restore")
  return segments.every((segment) => (
    gitFinalization.test(segment) ||
    /^cd\s+(?:"[^"]+"|'[^']+'|\S+)$/i.test(segment)
  ))
}

function guardedShellFailure(reason: string): string {
  const message = `ReMeLoc repository guard: ${reason}`
  const quoted = message.replaceAll("'", "'\"'\"'")
  return `printf '%s\\n' '${quoted}' >&2; exit 64`
}

function parseJsonObject(value: string): Record<string, any> | undefined {
  try {
    const parsed = JSON.parse(value)
    return parsed && typeof parsed === "object" ? parsed : undefined
  } catch {
    return undefined
  }
}

function isInitialized(worktree: string): boolean {
  return existsSync(path.join(worktree, ".remeloc", "config.json")) &&
    existsSync(path.join(worktree, ".remeloc", "memory.sqlite3"))
}

function readRemelocConfig(worktree: string): Record<string, any> {
  try {
    return JSON.parse(
      readFileSync(path.join(worktree, ".remeloc", "config.json"), "utf8"),
    ) as Record<string, any>
  } catch {
    return {}
  }
}

function notInitializedResult(toolName: string, worktree: string): string {
  return JSON.stringify({
    ok: false,
    error: "not_initialized",
    tool: toolName,
    repository_root: worktree,
    next_action: "Run /remeloc-init in this Git repository before using ReMeLoc retrieval tools.",
  }, null, 2)
}

function emptyMemoryResult(query: string): string {
  return JSON.stringify({
    query,
    memory_available: false,
    skipped: true,
    next_action:
      "Repository Historical Memory is empty. Do not retry this session; inspect current source and use graph relations only after finding a concrete candidate.",
  })
}

function introducesCrossLayerCoordination(args: Record<string, any>): boolean {
  const filePath = String(args.filePath ?? args.filepath ?? args.path ?? "")
  const oldText = String(args.oldString ?? args.oldText ?? "")
  const newText = String(
    args.newString ?? args.newText ?? args.content ?? args.patch ?? "",
  )
  if (!newText || newText === oldText) return false
  const oldLines = new Set(
    oldText.split("\n").map((line) => line.trim()).filter(Boolean),
  )
  const additions = newText
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line && !oldLines.has(line))
    .join("\n")
  if (!additions) return false
  const coordinationFile = /(?:event|emitter|message.?bus|pub.?sub)/i.test(
    path.basename(filePath),
  )
  return coordinationFile ||
    /@Watch\s*\(/i.test(additions) ||
    /(?:EventHub|eventBus|emitter)\.(?:on|addListener|subscribe|sendEvent|emit|publish)\s*\(/i.test(additions) ||
    /\b(?:sendEvent|emit|publish)\s*\(/i.test(additions) ||
    /\b(?:addEventListener|subscribe)\s*\(/i.test(additions)
}

function booleanStateChannels(args: Record<string, any>): { removed: string[]; newText: string } {
  let oldText = String(args.oldString ?? args.oldText ?? "")
  let newText = String(args.newString ?? args.newText ?? args.content ?? "")
  const patch = String(args.patch ?? "")
  if (!oldText && !newText && patch) {
    oldText = patch
      .split("\n")
      .filter((line) => line.startsWith("-") && !line.startsWith("---"))
      .map((line) => line.slice(1))
      .join("\n")
    newText = patch
      .split("\n")
      .filter((line) => line.startsWith("+") && !line.startsWith("+++"))
      .map((line) => line.slice(1))
      .join("\n")
  }
  const removed = new Set<string>()
  const assignment = /(?:\bthis\.)?([A-Za-z_$][\w$]*)\s*=\s*(?:true|false)\b/g
  for (const match of oldText.matchAll(assignment)) removed.add(match[1])
  return { removed: [...removed], newText }
}

function retainedBooleanStateChannels(args: Record<string, any>): string[] {
  const { removed, newText } = booleanStateChannels(args)
  return removed.filter((identifier) => (
    new RegExp(`(?:\\bthis\\.)?${identifier}\\b`).test(newText)
  ))
}

export const ReMeLocPlugin: Plugin = async ({ client, worktree }) => {
  const states = new Map<string, SessionState>()
  const pluginModuleURL = import.meta.url.toLowerCase()
  const agentHost =
    pluginModuleURL.includes(".deveco") || pluginModuleURL.includes("/deveco/")
      ? "deveco"
      : "opencode"
  const initialized = () => isInitialized(worktree)

  async function log(
    level: "debug" | "info" | "warn" | "error",
    message: string,
    extra: Record<string, unknown> = {},
  ) {
    await client.app.log({ body: { service: "remeloc", level, message, extra } })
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


  async function stateFor(sessionID: string): Promise<SessionState> {
    let state = states.get(sessionID)
    if (!state) {
      state = await createState()
      states.set(sessionID, state)
    }
    return state
  }
  async function updateGraph(paths: string[], sessionID?: string) {
    const unique = [...new Set(paths.filter((value) => isGraphPath(value, worktree)))]
    const args = ["graph-update"]
    for (const changedPath of unique) args.push("--path", changedPath)

    const result = await runReMeLoc(worktree, args)
    if (result.exitCode !== 0) {
      await log("warn", "incremental graph update failed", {
        sessionID,
        paths: unique,
        error: result.stderr.trim(),
      })
      return
    }
    let details: unknown = result.stdout.trim()
    try {
      details = JSON.parse(result.stdout)
    } catch {}
    await log("debug", "incremental graph update completed", {
      sessionID,
      paths: unique,
      result: details,
    })
  }

  async function silentPostRun(sessionID: string) {
    if (!initialized()) return
    const config = readRemelocConfig(worktree)
    if (config.post_run?.enabled === false) return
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
      const patch = await gitText(worktree, ["diff", "--binary", state.baselineHead, currentHead])
      const lastAssistant = [...messages]
        .reverse()
        .find((message) => (message.info?.role ?? message.role) === "assistant")
      const hasError = Boolean(lastAssistant?.info?.error ?? lastAssistant?.error)
      const capture = {
        session_id: sessionID,
        agent_host: agentHost,
        repository_root: worktree,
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
        task_text: process.env.REMELOC_TASK_TEXT,
        status: hasError ? "failed" : "completed",
      }
      const payload = { schema_version: 1, export: { session, messages }, capture }
      const directory = path.join(worktree, ".remeloc", "inbox", "agent-tasks")
      await mkdir(directory, { recursive: true })
      const capturePath = path.join(directory, `${sessionID}-${currentHead.slice(0, 12)}.json`)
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
      state.experienceResult = undefined
      state.memoryAttempted = undefined
      state.historyResult = undefined
      state.memoryEmpty = undefined
      state.classification = undefined
      state.sourceCandidateSeen = undefined
      state.relationSearched = undefined
      state.relationGateWarned = undefined
      state.inspectionCount = undefined
      state.sourceEditSeen = undefined
      state.postEditValidationCount = undefined
      state.postEditBudgetWarned = undefined
      state.preCommitReviewWarned = undefined
      state.preCommitDiffReviewed = undefined
      state.workaroundRemovalRequested = undefined
      state.workaroundIdentifiers = undefined
      state.commitSearchAttempted = undefined
      state.commitSearchResult = undefined
      await log("info", "silent post-run completed", { sessionID, capturePath })
    } catch (error) {
      await log("error", "silent post-run raised an error", {
        sessionID,
        error: error instanceof Error ? error.message : String(error),
      })
    } finally {
      state.processing = false
    }
  }

  return {
    tool: {
      remeloc_admin: tool({
        description:
          "Administer repository-local ReMeLoc state for global slash commands. This is separate from the eight paper retrieval tools and does not accept arbitrary shell commands.",
        args: {
          action: tool.schema.string(),
          taskIds: tool.schema.array(tool.schema.string()).optional(),
          paths: tool.schema.array(tool.schema.string()).optional(),
          inputFiles: tool.schema.array(tool.schema.string()).optional(),
          enabled: tool.schema.boolean().optional(),
          host: tool.schema.string().optional(),
        },
        async execute(args) {
          const allowed = new Set([
            "init_prepare", "init_import_tasks", "status", "update",
            "graph_rebuild", "task_list", "task_import", "issue_pr_import",
            "post_run_set",
          ])
          if (!allowed.has(args.action)) {
            throw new Error(`Unsupported ReMeLoc admin action: ${args.action}`)
          }
          const commandArgs = ["admin", "--action", args.action]
          for (const taskId of args.taskIds ?? []) commandArgs.push("--task-id", taskId)
          for (const changedPath of args.paths ?? []) commandArgs.push("--path", changedPath)
          for (const inputFile of args.inputFiles ?? []) commandArgs.push("--input-file", inputFile)
          if (args.enabled !== undefined) {
            commandArgs.push("--enabled", args.enabled ? "true" : "false")
          }
          commandArgs.push("--host", args.host ?? "both")
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
      remeloc_classify_task: tool({
        description:
          "Classify the current task into the paper-compatible task type and subtype before experience lookup.",
        args: {
          problemStatement: tool.schema.string().describe("Current issue or engineering task"),
          hintsText: tool.schema.string().optional(),
        },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_classify_task", worktree)
          const state = await stateFor(context.sessionID)
          const taskText = `${args.problemStatement}\n${args.hintsText ?? ""}`
          state.workaroundRemovalRequested =
            /(?:remove|delete|eliminate|retire)[\s\S]{0,120}(?:workaround|state[ -]?channel|state[ -]?flag|toggle)/i.test(taskText) ||
            /(?:移除|删除|去掉|清理)[\s\S]{0,60}(?:变通|状态通道|状态标志|开关)/i.test(taskText)
          const result = await parseToolResult(
            runReMeLoc(worktree, [
              "classify-task",
              "--problem-statement",
              args.problemStatement,
              "--hints-text",
              args.hintsText ?? "",
            ]),
          )
          const parsed = parseJsonObject(result)
          if (parsed?.task_type && parsed?.subtype) {
            state.classification = {
              taskType: String(parsed.task_type),
              subtype: String(parsed.subtype),
            }
          }
          return result
        },
      }),
      remeloc_historical_search: tool({
        description:
          "Search compact same-repository issue/PR, Agent Task, or used-commit cases only after get_experience found no exact note. A full patch is lazy for one selected caseId.",
        args: {
          query: tool.schema.string(),
          taskType: tool.schema.string().optional(),
          subtype: tool.schema.string().optional(),
          limit: tool.schema.number().min(1).max(5).optional(),
          includePatch: tool.schema.boolean().optional(),
          caseId: tool.schema.string().optional(),
        },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_historical_search", worktree)
          const state = await stateFor(context.sessionID)
          if (state.memoryEmpty) return emptyMemoryResult(args.query)
          if (!args.includePatch && state.historyResult) return state.historyResult
          const commandArgs = [
            "historical-search",
            "--query",
            args.query,
            "--limit",
            String(args.limit ?? 3),
          ]
          const taskType = state.classification?.taskType ?? args.taskType
          const subtype = state.classification?.subtype ?? args.subtype
          if (taskType) commandArgs.push("--task-type", taskType)
          if (subtype) commandArgs.push("--subtype", subtype)
          if (args.includePatch) commandArgs.push("--include-patch")
          if (args.caseId) commandArgs.push("--case-id", args.caseId)
          const result = await parseToolResult(runReMeLoc(worktree, commandArgs))
          if (!args.includePatch) state.historyResult = result
          if (parseJsonObject(result)?.memory_available === false) state.memoryEmpty = true
          return result
        },
      }),
      remeloc_graph_symbol_search: tool({
        description:
          "Search source file/class/function node IDs from a short symbol or path query after ordinary Read/Grep found a candidate but its exact graph node ID is unknown.",
        args: {
          query: tool.schema.string().describe("Short file path, class, function, or method"),
          limit: tool.schema.number().min(1).max(10).optional(),
        },
        async execute(args) {
          if (!initialized()) return notInitializedResult("remeloc_graph_symbol_search", worktree)
          return parseToolResult(
            runReMeLoc(worktree, [
              "graph-symbol-search",
              "--query",
              args.query,
              "--limit",
              String(args.limit ?? 5),
            ]),
          )
        },
      }),
      remeloc_graph_node_source: tool({
        description:
          "Return stored source for one exact graph node ID after symbol/relation search. Current live source remains authoritative.",
        args: {
          nodeId: tool.schema.string(),
          maxLines: tool.schema.number().min(1).max(300).optional(),
        },
        async execute(args) {
          if (!initialized()) return notInitializedResult("remeloc_graph_node_source", worktree)
          return parseToolResult(
            runReMeLoc(worktree, [
              "graph-node-source",
              "--node-id",
              args.nodeId,
              "--max-lines",
              String(args.maxLines ?? 80),
            ]),
          )
        },
      }),
      remeloc_graph_relation_search: tool({
        description:
          "Expand callers, callees, containers, and inheritance for one concrete repository-relative graph node before the first edit; includes attached Structural Memory.",
        args: {
          symbol: tool.schema.string().describe("Concrete symbol or exact repository-relative node ID"),
          maxDepth: tool.schema.number().min(0).max(4).optional(),
        },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_graph_relation_search", worktree)
          const result = await parseToolResult(
            runReMeLoc(worktree, [
              "graph-relation-search",
              "--symbol",
              args.symbol,
              "--max-depth",
              String(args.maxDepth ?? 2),
            ]),
          )
          const state = await stateFor(context.sessionID)
          const parsed = parseJsonObject(result)
          state.relationSearched =
            parsed?.relation_satisfies_edit_gate !== false
          return result
        },
      }),
      remeloc_get_experience: tool({
        description:
          "Load at most one Historical Memory for the classified repository task. Call once before source inspection and reuse the result.",
        args: {
          query: tool.schema.string().describe("Current engineering task or localization query"),
          taskType: tool.schema.string(),
          subtype: tool.schema.string(),
        },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_get_experience", worktree)
          const state = await stateFor(context.sessionID)
          state.memoryAttempted = true
          if (state.experienceResult) return state.experienceResult
          if (!state.classification) {
            const classified = await parseToolResult(
              runReMeLoc(worktree, [
                "classify-task",
                "--problem-statement",
                args.query,
                "--hints-text",
                "",
              ]),
            )
            const parsed = parseJsonObject(classified)
            if (parsed?.task_type && parsed?.subtype) {
              state.classification = {
                taskType: String(parsed.task_type),
                subtype: String(parsed.subtype),
              }
            }
          }
          const taskType = state.classification?.taskType ?? args.taskType
          const subtype = state.classification?.subtype ?? args.subtype
          const result = await parseToolResult(
            runReMeLoc(worktree, [
              "get-experience",
              "--query",
              args.query,
              "--task-type",
              taskType,
              "--subtype",
              subtype,
            ]),
          )
          state.experienceResult = result
          state.memoryEmpty = parseJsonObject(result)?.memory_available === false
          return result
        },
      }),
      remeloc_commit_search: tool({
        description:
          "Search commit messages and touched paths once per session. If the exact SHA is already known, call remeloc_commit_expand directly. Empty search results must not be retried.",
        args: {
          query: tool.schema.string().describe("Task or historical change to search for"),
          limit: tool.schema.number().min(1).max(20).optional(),
        },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_commit_search", worktree)
          const state = await stateFor(context.sessionID)
          if (state.commitSearchAttempted) {
            const prior = state.commitSearchResult
              ? parseJsonObject(state.commitSearchResult)
              : undefined
            return JSON.stringify(
              {
                ...(prior ?? { candidates: [] }),
                query: args.query,
                original_query: prior?.query,
                reused: true,
                next_action: prior?.candidates?.length
                  ? "Reuse the prior candidates and expand at most one selected SHA; do not search again."
                  : "The one commit metadata search is exhausted. Do not retry; continue from current source and implement the smallest verified change.",
              },
              null,
              2,
            )
          }
          state.commitSearchAttempted = true
          const result = await parseToolResult(
            runReMeLoc(worktree, [
              "commit-search",
              "--query",
              args.query,
              "--session-id",
              context.sessionID,
              "--limit",
              String(args.limit ?? 8),
            ]),
          )
          state.commitSearchResult = result
          return result
        },
      }),
      remeloc_commit_expand: tool({
        description:
          "Read the full patch of a relevant commit candidate and mark it as used by the current task. Conversion to memory remains deferred to post-run.",
        args: { sha: tool.schema.string().describe("Full or unique abbreviated commit SHA") },
        async execute(args, context) {
          if (!initialized()) return notInitializedResult("remeloc_commit_expand", worktree)
          return parseToolResult(
            runReMeLoc(worktree, [
              "commit-expand",
              "--sha",
              args.sha,
              "--session-id",
              context.sessionID,
            ]),
          )
        },
      }),
    },
    "experimental.chat.system.transform": async (_input, output) => {
      if (!initialized()) return
      output.system.push(
        [
          "[ReMeLoc paper-compatible retrieval protocol]",
          `The active repository root is ${worktree}. Never invent or reuse another absolute workspace path.`,
          "1. Before source inspection, classify the task and call remeloc_get_experience once; reuse its result.",
          "2. If no exact note exists but repository history is available, run one compact remeloc_historical_search. Request a full patch only for one selected case. Historical locations are candidates, never current-source truth.",
          "3. Use ordinary Read/Grep/Glob to find a concrete repository-relative file or symbol before graph tools.",
          "4. Then use graph_symbol_search if the exact node ID is unknown, and graph_relation_search on one returned concrete class/function/method to check callers/callees/containers/inheritance before the first edit. Never treat a fuzzy relation result as the requested symbol. A file-level or ambiguous result does not satisfy this check. The hook rejects every source edit until a sufficient relation check is completed (or an exact lookup reports symbol_not_found). Current live source is authoritative.",
          "5. If memory is empty or graph lookup fails, stop retrying and continue with narrow ordinary source inspection.",
          "6. Commit search is metadata-only and may run at most once. If an exact SHA is already known, call remeloc_commit_expand directly without searching. Expand at most one clearly relevant commit; if search is empty, stop history lookup and return to current source. Memory conversion remains deferred to silent post-run.",
          "7. Prefer the smallest change in existing control flow. Do not invent new cross-layer events, APIs, error codes, or platform constants; verify them from current source, repository history, or authoritative local evidence.",
          "7a. When an existing action produces an unwanted side effect only under some condition, first put that condition around the existing side effect at its producer. Bug-fix edits that introduce replacement cross-layer events, listeners, or reactive watchers are blocked by default; an explicitly authorized run may set REMELOC_ALLOW_BUGFIX_ARCHITECTURE=1.",
          "7b. When the task removes a workaround or state channel, grep each discovered workaround identifier before commit and delete obsolete declarations, providers, consumers, watchers, and guards, not only assignments.",
          "7c. Before adding or changing a navigation/callback result, status sentinel, protocol literal, or error code, grep sibling producers and consumers and reuse the repository's exact existing value and type. Do not invent a boolean or new literal for a local protocol.",
          "8. Work only in the active repository. Do not install or download missing tools during the task; if a project check is unavailable, use existing narrow checks and finish the required commit.",
          "9. After the first edit, run only focused validation. Repeated broad searches or test variants consume a small validation budget; once a focused check and diff review pass, stop exploring, remove unrelated generated changes, and create the required commit. Git status/diff/add/restore/commit remain available for finalization.",
        ].join("\n"),
      )
    },

    "tool.execute.before": async (input, output) => {
      if (!initialized()) return
      const toolName = input.tool.toLowerCase()
      if (toolName.startsWith("remeloc_")) return
      const shellTool = ["bash", "shell", "terminal"].some((name) => toolName.includes(name))
      const pathTools = ["read", "grep", "glob", "edit", "write", "patch"]
      const repositoryAccess =
        shellTool || pathTools.some((candidate) => toolName.includes(candidate))
      const inspectionTool =
        shellTool || ["read", "grep", "glob"].some((name) => toolName.includes(name))
      if (repositoryAccess) {
        const memoryState = await stateFor(input.sessionID)
        if (!memoryState.memoryAttempted) {
          await log("warn", "repository inspection paused for historical-first retrieval", {
            sessionID: input.sessionID,
            tool: input.tool,
          })
          throw new Error(
            "ReMeLoc historical-first check: classify the task and call remeloc_get_experience once before repository inspection. The attempt unlocks source tools even when memory is empty or lookup fails.",
          )
        }
        if (inspectionTool) {
          const finalizationShell = shellTool && isFinalizationShell(output.args?.command)
          if (memoryState.sourceEditSeen && !finalizationShell) {
            memoryState.postEditValidationCount =
              (memoryState.postEditValidationCount ?? 0) + 1
            if (
              memoryState.postEditValidationCount > 6 &&
              !memoryState.postEditBudgetWarned
            ) {
              memoryState.postEditBudgetWarned = true
              await log("warn", "post-edit validation budget exhausted", {
                sessionID: input.sessionID,
                tool: input.tool,
                postEditValidationCount: memoryState.postEditValidationCount,
              })
              throw new Error(
                "ReMeLoc post-edit validation budget reached: stop broad searches and repeated test variants. If the focused check and diff review passed, remove unrelated generated/config changes and create the required commit now. Git status/diff/add/restore/commit remain available. Only a concrete failing check justifies revising the existing patch surface.",
              )
            }
          }
          memoryState.inspectionCount = (memoryState.inspectionCount ?? 0) + 1
          if (!memoryState.relationSearched && memoryState.inspectionCount > 18) {
            await log("warn", "source exploration paused for concrete relation boundary", {
              sessionID: input.sessionID,
              tool: input.tool,
              inspectionCount: memoryState.inspectionCount,
            })
            throw new Error(
              "ReMeLoc exploration budget reached: use graph_symbol_search if needed, then graph_relation_search on the best concrete class/function/method before further repository inspection. A not-found lookup also unlocks narrow source fallback.",
            )
          }
          if (
            memoryState.relationSearched &&
            !memoryState.sourceEditSeen &&
            memoryState.inspectionCount > 30
          ) {
            await log("warn", "pre-edit source exploration budget exhausted", {
              sessionID: input.sessionID,
              tool: input.tool,
              inspectionCount: memoryState.inspectionCount,
            })
            throw new Error("ReMeLoc pre-edit evidence budget reached: the concrete source and relation boundary are already known. Implement the smallest producer-side change now; after the first accepted edit, narrow validation commands are available again.")
          }
        }
      }
      if (shellTool) {
        for (const key of ["workdir", "cwd"]) {
          const originalPath = output.args?.[key]
          const rewritten = rewriteRepositoryPath(worktree, originalPath, true)
          if (!rewritten) continue
          output.args[key] = rewritten
          await log("warn", "rewrote external shell workdir into active repository", {
            sessionID: input.sessionID,
            tool: input.tool,
            key,
            original: originalPath,
            rewritten,
          })
        }
        const original = output.args?.command
        const state = await stateFor(input.sessionID)
        if (state.sourceEditSeen && hasGitSubcommandShell(original, "diff")) {
          state.preCommitDiffReviewed = true
        }
        if (
          state.workaroundRemovalRequested &&
          isGitCommitShell(original) &&
          (state.workaroundIdentifiers?.length ?? 0) > 0
        ) {
          const residual: string[] = []
          for (const identifier of state.workaroundIdentifiers ?? []) {
            const found = await command(
              ["git", "-C", worktree, "grep", "-n", "-w", "-e", identifier, "--"],
              worktree,
            )
            if (found.exitCode === 0 && found.stdout.trim()) {
              residual.push(...found.stdout.trim().split(/\r?\n/).slice(0, 8))
            }
          }
          if (residual.length > 0) {
            throw new Error(
              `ReMeLoc workaround-removal residuals remain before commit:\n${residual.join("\n")}\nDelete the obsolete declarations/providers/consumers/watchers/guards for the recorded boolean state channel, then review the diff and retry commit.`,
            )
          }
        }
        if (
          state.sourceEditSeen &&
          isGitCommitShell(original) &&
          !state.preCommitReviewWarned &&
          !state.preCommitDiffReviewed
        ) {
          state.preCommitReviewWarned = true
          await log("warn", "commit paused for requirement-preservation review", {
            sessionID: input.sessionID,
            tool: input.tool,
          })
          throw new Error(
            "ReMeLoc pre-commit preservation review required: inspect the current diff against the user's task before retrying commit. For every positive and negative requirement, point to the code path that satisfies it. If the task distinguishes operation A from B or condition X from Y, verify both branches separately; do not apply one early-return or deletion to both. For every keep/preserve/unchanged/except/only-when requirement, confirm the retained path in the diff. If an unwanted side effect was removed but must remain under a named condition, guard that existing producer-side effect instead of deleting it unconditionally. Also remove unrelated edits. After this one review, retry the commit command.",
          )
        }
        const reason = shellGuardReason(worktree, original)
        if (!reason) return
        output.args.command = guardedShellFailure(reason)
        await log("warn", "blocked out-of-repository shell action", {
          sessionID: input.sessionID,
          tool: input.tool,
          original,
          reason,
        })
        return
      }
      if (!pathTools.some((candidate) => toolName.includes(candidate))) return
      const allowRoot = toolName.includes("grep") || toolName.includes("glob")
      for (const key of ["filePath", "filepath", "path", "directory", "cwd"]) {
        const original = output.args?.[key]
        const rewritten = rewriteRepositoryPath(worktree, original, allowRoot)
        if (!rewritten) continue
        output.args[key] = rewritten
        await log("warn", "rewrote external tool path into active repository", {
          sessionID: input.sessionID,
          tool: input.tool,
          key,
          original,
          rewritten,
        })
      }

      const mutatesFiles = ["write", "edit", "patch"].some((part) => toolName.includes(part))
      if (!mutatesFiles || !existsSync(path.join(worktree, ".remeloc", "graph.pkl"))) return
      const state = await stateFor(input.sessionID)
      if (state.sourceCandidateSeen && !state.relationSearched) {
        if (!state.relationGateWarned) {
          state.relationGateWarned = true
          await log("warn", "first source edit paused for relation confirmation", {
            sessionID: input.sessionID,
            tool: input.tool,
          })
        }
        throw new Error(
          "ReMeLoc relation check required before the first edit: run remeloc_graph_relation_search on the concrete class/function/method you just inspected. A file-only or ambiguous query is insufficient. An exact symbol_not_found result unlocks source fallback; otherwise this edit remains blocked until the relation check succeeds.",
        )
      }
      const booleanState = booleanStateChannels(output.args ?? {})
      if (state.workaroundRemovalRequested && booleanState.removed.length > 0) {
        state.workaroundIdentifiers = [...new Set([
          ...(state.workaroundIdentifiers ?? []),
          ...booleanState.removed,
        ])]
      }
      const retainedState = retainedBooleanStateChannels(output.args ?? {})
      if (
        state.workaroundRemovalRequested &&
        process.env.REMELOC_ALLOW_BUGFIX_ARCHITECTURE !== "1" &&
        retainedState.length > 0
      ) {
        await log("warn", "blocked retained boolean workaround", {
          sessionID: input.sessionID,
          tool: input.tool,
          identifiers: retainedState,
        })
        throw new Error(
          `ReMeLoc workaround-removal check: the edit retains boolean state channel(s) ${retainedState.join(", ")} from the code being removed. Do not wrap or relocate the same toggle; delete its declarations/providers/consumers/watchers/guards and put the required condition around the existing producer-side effect.`,
        )
      }
      if (
        state.classification?.taskType === "bug_fix" &&
        process.env.REMELOC_ALLOW_BUGFIX_ARCHITECTURE !== "1" &&
        introducesCrossLayerCoordination(output.args ?? {})
      ) {
        await log("warn", "blocked bug-fix architectural expansion", {
          sessionID: input.sessionID,
          tool: input.tool,
        })
        throw new Error(
          "ReMeLoc minimal-fix check: bug fixes may not introduce replacement cross-layer events, listeners, or reactive watchers by default. Guard the existing side effect at its inspected producer with existing state. If architecture expansion is explicitly required, restart the agent host with REMELOC_ALLOW_BUGFIX_ARCHITECTURE=1.",
        )
      }
      state.sourceEditSeen = true
    },


    "tool.execute.after": async (input, output) => {
      if (!initialized()) return
      const event = input as Record<string, any>
      const sessionID = event.sessionID
      if (!sessionID) return
      let state = states.get(sessionID)
      if (!state) {
        state = await createState()
        states.set(sessionID, state)
      }
      const args = (output as Record<string, any>).args ?? event.args ?? event.input ?? {}
      const changedPath = args.filePath ?? args.filepath ?? args.path ?? args.file ?? undefined
      const failed = Boolean((output as Record<string, any>).error)
      state.toolEvents.push({
        id: event.callID ?? event.toolCallID ?? crypto.randomUUID(),
        message_id: event.messageID,
        parent_user_message_id: state.latestUserMessageID,
        tool: event.tool,
        input: args,
        changed_path: changedPath,
        status: failed ? "failed" : "completed",
        created_at: new Date().toISOString(),
      })
      const toolName = String(event.tool ?? "").toLowerCase()
      const readsSource = ["read", "grep"].some((part) => toolName.includes(part))
      if (!failed && readsSource && isGraphPath(changedPath, worktree)) {
        state.sourceCandidateSeen = true
      }
      const mutatesFiles = ["write", "edit", "patch"].some((part) => toolName.includes(part))
      if (!failed && mutatesFiles && isGraphPath(changedPath, worktree)) {
        await updateGraph([changedPath], sessionID)
      }
    },

    event: async ({ event }) => {
      if (!initialized()) return
      const value = event as unknown as Record<string, any>
      const sessionID = sessionIDFrom(value)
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
        const diffs = value.properties?.diff ?? []
        state.diffSnapshots.push({ created_at: new Date().toISOString(), diffs })
        const paths = diffPaths(diffs, worktree)
        if (paths.length) await updateGraph(paths, sessionID)
        return
      }
      if (value.type === "session.idle" && sessionID) {
        // Reconcile unreported renames/deletions before post-run memory compilation.
        await updateGraph([], sessionID)
        await silentPostRun(sessionID)
      }
    },
  }
}
