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

  async function log(
    level: "debug" | "info" | "warn" | "error",
    message: string,
    extra: Record<string, unknown> = {},
  ) {
    await client.app.log({
      body: { service: "remeloc", level, message, extra },
    })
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

  return {
    tool: {
      remeloc_graph_search: tool({
        description:
          "Search the repository code graph and return relations plus Structural Memory attached to matching nodes.",
        args: {
          query: tool.schema.string().describe("File, class, function, or method"),
          maxDepth: tool.schema.number().min(0).max(4).optional(),
          limit: tool.schema.number().min(1).max(10).optional(),
        },
        async execute(args) {
          return parseToolResult(
            runReMeLoc(worktree, [
              "graph-search",
              "--query",
              args.query,
              "--max-depth",
              String(args.maxDepth ?? 2),
              "--limit",
              String(args.limit ?? 5),
            ]),
          )
        },
      }),
      remeloc_memory_search: tool({
        description:
          "Retrieve paper-compatible Historical Memory and its issue/PR, Agent Task, or used-commit evidence.",
        args: {
          query: tool.schema.string().describe("Current engineering task or localization query"),
          taskType: tool.schema.string().optional(),
          subtype: tool.schema.string().optional(),
          limit: tool.schema.number().min(1).max(20).optional(),
        },
        async execute(args) {
          const commandArgs = [
            "memory-search",
            "--query",
            args.query,
            "--limit",
            String(args.limit ?? 8),
          ]
          if (args.taskType) commandArgs.push("--task-type", args.taskType)
          if (args.subtype) commandArgs.push("--subtype", args.subtype)
          return parseToolResult(runReMeLoc(worktree, commandArgs))
        },
      }),
      remeloc_commit_search: tool({
        description:
          "Search commit messages and touched paths. This returns candidates only and never creates memory.",
        args: {
          query: tool.schema.string().describe("Task or historical change to search for"),
          limit: tool.schema.number().min(1).max(20).optional(),
        },
        async execute(args, context) {
          return parseToolResult(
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
        },
      }),
      remeloc_commit_expand: tool({
        description:
          "Read the full patch of a relevant commit candidate and mark it as used by the current task. Conversion to memory remains deferred to post-run.",
        args: {
          sha: tool.schema.string().describe("Full or unique abbreviated commit SHA"),
        },
        async execute(args, context) {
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
        state.diffSnapshots.push({
          created_at: new Date().toISOString(),
          diffs: value.properties?.diff ?? [],
        })
        return
      }
      if (value.type === "session.idle" && sessionID) {
        await silentPostRun(sessionID)
      }
    },
  }
}
