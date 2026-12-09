import {spawn} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {accessSync, constants, mkdirSync} from 'node:fs';
import {isAbsolute, join} from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as sleep} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import {startTime} from './adoption.mjs';
import {connect} from './rpc.mjs';
import {selectDelivery} from './delivery.mjs';
import {pageLimit, readOutput} from './output.mjs';
import {desktopQueue, readJson, saveJson, socketPath, state} from './state.mjs';

const commandUmask = process.umask(0o077);
const startupReceiptMs = 250;
const defaultYieldMs = 5_000;
const capability = 'codex/sandbox-state';
const idPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const jobs = join(state, 'jobs');
const workerFile = fileURLToPath(new URL('./worker.mjs', import.meta.url));
// The Codex process that started this server hosts the calling thread.
const host = {pid: process.ppid, since: startTime(process.ppid)};
const tools = [
  {
    name: 'bg_bash',
    description: 'Run a shell command in the calling Codex sandbox. Return its result if ready within the wait, otherwise return a job ID and notify this chat on exit. Commands inherit the service umask. Receipts report the starting cwd and umask in execution_context when available. Use status(job_id) to read the output after a completion notice.',
    inputSchema: {
      type: 'object',
      properties: {
        command: {type: 'string', maxLength: 16_384},
        yield_time_ms: {
          type: 'integer', minimum: 0, maximum: Number.MAX_SAFE_INTEGER, default: defaultYieldMs,
          description: 'Milliseconds to wait for a result. Set 0 to return the job ID immediately and receive a completion notice. The command keeps running after the wait.',
        },
      },
      required: ['command'], additionalProperties: false,
    },
  },
  {
    name: 'status',
    description: 'Read job status and output from this chat. Defaults to the last 8192 bytes of stdout and stderr each. For earlier output select a stream and byte offset. To continue from a page use its output_ranges end as the next offset.',
    annotations: {readOnlyHint: true},
    inputSchema: {
      type: 'object',
      properties: {
        job_id: {type: 'string'},
        stream: {type: 'string', enum: ['stdout', 'stderr']},
        offset: {type: 'integer', minimum: 0, maximum: Number.MAX_SAFE_INTEGER,
          description: 'Byte offset from the beginning. Omit to read the tail.'},
        limit: {type: 'integer', minimum: 1, maximum: pageLimit, description: 'Page size in bytes per stream. Page boundaries follow complete UTF-8 characters.'},
      },
      required: ['job_id'], additionalProperties: false,
    },
  },
];

function textResult(value, isError = false) {
  return {content: [{type: 'text', text: JSON.stringify(value)}], isError};
}

function startWorker(directory, request) {
  return new Promise((resolve, reject) => {
    // Codex Desktop kills every descendant of its App Server when it quits, found by parent PID.
    // The shell starts the worker and exits, so the worker is nobody's child and outlives the app.
    const worker = spawn('/bin/sh', ['-c', 'exec 3<&0; "$@" <&3 3<&- >/dev/null 2>&1 &', 'bg-bash',
      process.execPath, workerFile, directory], {
      detached: true, stdio: ['pipe', 'ignore', 'ignore'],
    });
    worker.once('error', reject);
    worker.stdin.once('error', reject);
    worker.stdin.end(JSON.stringify(request), resolve);
    worker.unref();
  });
}

async function backgroundBash(threadId, args, meta) {
  const sandboxState = meta[capability];
  const launcher = meta['codex/sandbox-launcher']?.codexExecutable;
  if (!sandboxState || typeof sandboxState !== 'object' ||
      typeof launcher !== 'string' || !isAbsolute(launcher)) {
    throw new Error('The Codex host did not supply sandbox state and a local launcher');
  }
  const command = args.command;
  if (typeof command !== 'string' || !command.trim() || command.length > 16_384) {
    throw new Error('Provide one nonempty shell command of at most 16384 characters');
  }
  const {yield_time_ms: yieldMs = defaultYieldMs} = args;
  if (!Number.isSafeInteger(yieldMs) || yieldMs < 0) {
    throw new Error('yield_time_ms must be a nonnegative safe integer');
  }
  accessSync(launcher, constants.X_OK);
  const rpc = connect(socketPath);
  let deliveryMode;
  try {
    await rpc.initialize('waystone-bg-bash');
    deliveryMode = await selectDelivery(rpc, threadId, desktopQueue);
  } finally {
    rpc.close();
  }
  const jobId = randomUUID();
  const directory = join(jobs, jobId);
  mkdirSync(directory, {recursive: true, mode: 0o700});
  saveJson(join(directory, 'owner.json'), {threadId});
  const started = performance.now();
  const deadline = started + yieldMs;
  try {
    await startWorker(directory, {
      launcher, sandboxState, command, commandUmask, threadId, socket: socketPath, deliveryMode, host,
    });
  } catch (error) {
    saveJson(join(directory, 'route.json'), 'inline');
    throw error;
  }
  while (yieldMs > 0) {
    const outcome = readJson(join(directory, 'result.json'));
    if (outcome) {
      saveJson(join(directory, 'route.json'), 'inline');
      return textResult(readOutput(directory, outcome), outcome.exit_code !== 0);
    }
    const remaining = deadline - performance.now();
    if (remaining <= 0) break;
    await sleep(Math.min(40, remaining));
  }
  // Give Bash a bounded chance to report its startup context, even for a
  // forced background job. Its result is still delivered through the push route.
  const contextPath = join(directory, 'execution-context.json');
  while (performance.now() < started + startupReceiptMs && !readJson(contextPath) && !readJson(join(directory, 'result.json'))) {
    await sleep(10);
  }
  saveJson(join(directory, 'route.json'), 'push');
  return textResult({status: 'running', job_id: jobId, execution_context: readJson(contextPath)});
}

async function callTool({name, arguments: args = {}, _meta: meta = {}}) {
  const threadId = meta?.threadId;
  if (typeof threadId !== 'string' || !idPattern.test(threadId)) {
    throw new Error('The Codex host did not supply the calling thread ID');
  }
  if (name === 'bg_bash') return backgroundBash(threadId, args, meta);
  if (name !== 'status') throw new Error('Unknown tool');
  const jobId = args.job_id;
  if (typeof jobId !== 'string' || !idPattern.test(jobId)) throw new Error('Provide a valid job ID');
  const directory = join(jobs, jobId);
  if (readJson(join(directory, 'owner.json'))?.threadId !== threadId) throw new Error('Job not found in this chat');
  const result = readJson(join(directory, 'result.json')) ?? {
    status: 'running', job_id: jobId, execution_context: readJson(join(directory, 'execution-context.json')),
  };
  return textResult({...readOutput(directory, result, args), delivery: readJson(join(directory, 'delivery.json'))});
}

function respond(payload) {
  process.stdout.write(JSON.stringify({jsonrpc: '2.0', ...payload}) + '\n');
}
createInterface({input: process.stdin}).on('line', async (line) => {
  let request;
  try {
    request = JSON.parse(line);
  } catch {
    respond({id: null, error: {code: -32700, message: 'Invalid JSON'}});
    return;
  }
  if (request?.id === undefined) return;
  const {id, method, params} = request;
  try {
    let result;
    switch (method) {
      case 'initialize':
        result = {
          protocolVersion: params.protocolVersion,
          capabilities: {tools: {}, experimental: {[capability]: {}}},
          serverInfo: {name: 'waystone-bg-bash', version: '0.1.0'},
          instructions: '仅当非交互 shell 命令退出后需要主动通知当前会话时，才使用 bg_bash。命令耗时长本身不是使用理由；不需要通知时，使用普通 shell 工具。传 yield_time_ms: 0 可立即继续其他工作，凭 job_id 查看状态和日志。',
        };
        break;
      case 'tools/list': result = {tools}; break;
      case 'resources/list': result = {resources: []}; break;
      case 'resources/templates/list': result = {resourceTemplates: []}; break;
      case 'tools/call': result = await callTool(params); break;
      case 'ping': result = {}; break;
      default:
        respond({id, error: {code: -32601, message: 'Method not found'}});
        return;
    }
    respond({id, result});
  } catch (error) {
    respond({id, result: textResult({error: error.message}, true)});
  }
});
