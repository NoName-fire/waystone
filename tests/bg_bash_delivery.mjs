import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {once} from 'node:events';
import {
  copyFileSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, statSync,
  symlinkSync, writeFileSync,
} from 'node:fs';
import {createRequire} from 'node:module';
import {join, resolve} from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import test from 'node:test';

const runtime = resolve(process.argv[2] ?? '');
const {WebSocketServer} = createRequire(join(runtime, 'package.json'))('ws');
const source = fileURLToPath(new URL('../items/tool/bg-bash/', import.meta.url));
const temp = process.env.TMPDIR || process.env.TEMP || process.env.TMP ||
  fileURLToPath(new URL('../tmp/', import.meta.url));
const threadId = '10000000-0000-4000-8000-000000000001';
const jobId = '20000000-0000-4000-8000-000000000002';
const otherThread = '30000000-0000-4000-8000-000000000003';
const output = 'saved output withheld from the desktop queue';
// An error the fake App Server answers with.
class Refusal extends Error {}

async function environment(t, respond, {umask = '0022', bashEnv = '', launcherPrelude = ''} = {}) {
  mkdirSync(temp, {recursive: true});
  const dir = realpathSync(mkdtempSync(join(temp, 'bg-test-')));
  const socket = join(dir, 'rpc.sock');
  const state = join(dir, 'state');
  const jobs = join(state, 'jobs');
  mkdirSync(state, {mode: 0o700});
  mkdirSync(join(dir, 'config'));
  for (const name of ['adoption', 'delivery', 'output', 'rpc', 'server', 'state', 'worker']) {
    copyFileSync(join(source, name + '.mjs'), join(dir, name + '.mjs'));
  }
  symlinkSync(runtime, join(state, 'runtime'));
  writeFileSync(join(dir, 'config/paths.json'), JSON.stringify({state}));
  const launcher = join(dir, 'launcher');
  writeFileSync(launcher, '#!/bin/sh\nprintf x >> "$0.launches"\n' +
    'export BG_BASH_TEST_GATE="$0.release"\nshift 4\n' + launcherPrelude + 'exec "$@"\n', {mode: 0o700});
  const bashEnvFile = join(dir, 'bash-env');
  writeFileSync(bashEnvFile, bashEnv);
  const gateway = new WebSocketServer({noServer: true});
  const {createServer} = await import('node:http');
  const http = createServer();
  http.on('upgrade', (request, client, head) => gateway.handleUpgrade(request, client, head, (ws) => {
    gateway.emit('connection', ws);
  }));
  gateway.on('connection', (ws) => ws.on('message', (data) => {
    const request = JSON.parse(data);
    if (request.id === undefined) return;
    let result;
    try {
      result = request.method === 'initialize' ? {} : respond(request);
    } catch (error) {
      if (!(error instanceof Refusal)) throw error;
      ws.send(JSON.stringify({jsonrpc: '2.0', id: request.id, error: {code: -32600, message: error.message}}));
      return;
    }
    if (result === null) ws.terminate();
    else ws.send(JSON.stringify({jsonrpc: '2.0', id: request.id, result}));
  }));
  http.listen(socket);
  await once(http, 'listening');
  t.after(() => {
    for (const client of gateway.clients) client.terminate();
    gateway.close();
    http.close();
    rmSync(dir, {recursive: true, force: true});
  });
  async function mcp(method, params) {
    const server = spawn('/bin/sh', ['-c', 'umask "$1"; shift; exec "$@"', 'bg-bash-test',
      umask, process.execPath, join(dir, 'server.mjs')], {
      cwd: dir,
      stdio: ['pipe', 'pipe', 'inherit'],
      env: {...process.env, BASH_ENV: bashEnvFile, WAYSTONE_BG_BASH_SOCKET: socket},
    });
    const closed = once(server, 'close');
    server.stdin.end(JSON.stringify({jsonrpc: '2.0', id: 1, method, params}) + '\n');
    server.stdout.setEncoding('utf8');
    let raw = '';
    for await (const chunk of server.stdout) raw += chunk;
    assert.equal((await closed)[0], 0);
    return JSON.parse(raw).result;
  }
  async function call(name, args, owner = threadId) {
    const {isError, content} = await mcp('tools/call', {
      name, arguments: args, _meta: {
        threadId: owner,
        'codex/sandbox-state': {},
        'codex/sandbox-launcher': {codexExecutable: launcher},
      },
    });
    return {isError, value: JSON.parse(content[0].text)};
  }
  const status = async (id, options, owner) =>
    (await call('status', {job_id: id, ...options}, owner)).value;
  const launches = () => readFileSync(launcher + '.launches', 'utf8');
  return {dir, jobs, socket, launcher, launches, mcp, call, status};
}

test('advertises completion notifications before the client lists individual tools', async (t) => {
  const env = await environment(t);
  const {instructions} = await env.mcp('initialize', {protocolVersion: '2025-06-18'});
  assert.match(instructions, /通知当前会话/);
  assert.match(instructions, /yield_time_ms: 0/);
});

async function fixture(t, respond, deliveryMode = 'app-server', host) {
  const env = await environment(t, (request) => respond(request, job));
  const job = join(env.jobs, jobId);
  mkdirSync(job, {recursive: true});
  writeFileSync(join(job, 'route.json'), JSON.stringify('push'));
  writeFileSync(join(job, 'owner.json'), JSON.stringify({threadId}));
  const child = spawn(process.execPath, [join(env.dir, 'worker.mjs'), job], {
    stdio: ['pipe', 'ignore', 'inherit'],
    env: {...process.env, WAYSTONE_BG_BASH_SOCKET: env.socket, WAYSTONE_BG_BASH_ADOPTION_UNIT_MS: '20'},
  });
  child.stdin.end(JSON.stringify({
    launcher: env.launcher, sandboxState: {}, command: `printf '%s' '${output}'`,
    threadId, socket: env.socket, deliveryMode, host,
  }));
  assert.equal((await once(child, 'close'))[0], 0);
  assert.equal(env.launches(), 'x', 'the command must run once');
  assert.equal(read(job, 'result.json').stdout, output);
  let adoption = null;
  try {
    adoption = read(job, 'adoption.json');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  return {delivery: read(job, 'delivery.json'), adoption, status: (owner) => env.status(jobId, {}, owner)};
}

function read(directory, file) {
  return JSON.parse(readFileSync(join(directory, file), 'utf8'));
}

test('retries failure before sending, while the command stays completed', async (t) => {
  let checks = 0;
  let sends = 0;
  const {delivery, status} = await fixture(t, (request, job) => {
    assert.equal(read(job, 'result.json').stdout, output);
    if (request.method === 'thread/loaded/list') {
      checks += 1;
      if (checks === 2) assert.equal(read(job, 'delivery.json').status, 'pending');
      return {data: checks === 1 ? [] : [threadId]};
    }
    assert.equal(request.method, 'turn/start');
    sends += 1;
    return {turn: {id: 'callback-turn'}};
  });
  assert.equal(sends, 1);
  assert.equal(delivery.status, 'accepted');
  assert.equal(delivery.attempt, 2);
  assert.equal((await status(threadId)).stdout, output);
});

test('keeps the result and does not resend after an ambiguous write', async (t) => {
  let sends = 0;
  const {delivery, status} = await fixture(t, (request) => {
    if (request.method === 'thread/loaded/list') return {data: [threadId]};
    assert.equal(request.method, 'turn/start');
    sends += 1;
    return null;
  });
  assert.equal(sends, 1);
  assert.equal(delivery.status, 'unknown');
  assert.equal((await status(threadId)).stdout, output);
  assert.equal((await status(otherThread)).error, 'Job not found in this chat');
});

test('Desktop delivery queues the ID and status without sending stdout or resuming', async (t) => {
  const methods = [];
  const {delivery, status} = await fixture(t, (request) => {
    methods.push(request.method);
    if (request.method === 'thread/read') return {thread: {id: threadId, ephemeral: false, path: '/local/rollout'}};
    assert.equal(request.params.threadId, threadId);
    assert.equal(request.params.clientUserMessageId, jobId);
    assert.equal(request.params.input[0].text, `[bg_bash 后台事件] job_id=${jobId} status=succeeded`);
    return {queuedSubmission: {id: 'queued-job'}};
  }, 'desktop-queue');
  assert.deepEqual(methods, ['thread/read', 'thread/queue/add']);
  assert.deepEqual(delivery, {status: 'queued', queue_id: 'queued-job', attempt: 1});
  assert.equal((await status(threadId)).stdout, output);
});

// A process that has exited, and this test process, stand in for the Codex process hosting the thread.
async function exitedHost() {
  const gone = spawn(process.execPath, ['-e', '']);
  await once(gone, 'close');
  return {pid: gone.pid, since: ''};
}
const liveHost = {pid: process.pid, since: ''};

// A fake App Server with one thread queue. `resume` decides what loading the thread does.
function queueServer(resume) {
  const methods = [];
  let queue = [];
  function respond(request) {
    methods.push(request.method);
    if (request.method === 'thread/read') return {thread: {id: threadId, ephemeral: false, path: '/local/rollout'}};
    if (request.method === 'thread/queue/add') {
      queue.push({id: 'queued-job', clientUserMessageId: request.params.clientUserMessageId});
      return {queuedSubmission: {id: 'queued-job'}};
    }
    if (request.method === 'thread/queue/list') return {data: queue, nextCursor: null};
    assert.equal(request.method, 'thread/resume');
    assert.equal(request.params.threadId, threadId);
    return resume(() => { queue = []; });
  }
  return {methods, respond, take: () => { queue = []; }, lists: () => methods.filter((name) => name === 'thread/queue/list').length};
}

test('a queued event is run by the managed App Server once the thread host has exited', async (t) => {
  const server = queueServer((run) => { run(); return {thread: {id: threadId}}; });
  const {delivery, adoption} = await fixture(t, server.respond, 'desktop-queue', await exitedHost());
  assert.equal(delivery.status, 'queued');
  assert.equal(adoption.status, 'resumed');
  assert.equal(adoption.queue, 'started');
  assert.equal(server.methods.filter((name) => name === 'thread/resume').length, 1);
});

test('a live thread host takes its own queued event', async (t) => {
  const server = queueServer(() => assert.fail('a hosted thread must not be loaded elsewhere'));
  const taking = setInterval(() => { if (server.lists() >= 2) server.take(); }, 5);
  t.after(() => clearInterval(taking));
  const {delivery, adoption} = await fixture(t, server.respond, 'desktop-queue', liveHost);
  assert.equal(delivery.status, 'queued');
  assert.equal(adoption, null);
});

test('a thread that another process hosts by then is left to that process', async (t) => {
  const server = queueServer(() => { throw new Refusal(`thread ${threadId} already has an active writer`); });
  const {adoption} = await fixture(t, server.respond, 'desktop-queue', await exitedHost());
  assert.equal(adoption.status, 'left');
  assert.equal(server.methods.filter((name) => name === 'thread/resume').length, 1);
});

test('a thread the managed App Server unloaded is loaded again for the result', async (t) => {
  let loaded = false;
  let sends = 0;
  const {delivery, adoption} = await fixture(t, (request) => {
    if (request.method === 'thread/loaded/list') return {data: loaded ? [threadId] : []};
    if (request.method === 'thread/resume') {
      loaded = true;
      return {thread: {id: threadId}};
    }
    assert.equal(request.method, 'turn/start');
    sends += 1;
    return {turn: {id: 'callback-turn'}};
  });
  assert.equal(sends, 1);
  assert.equal(delivery.status, 'accepted');
  assert.equal(adoption.status, 'reloaded');
});

async function appServer(t, options) {
  const notifications = [];
  const env = await environment(t, (request) => {
    if (request.method === 'thread/loaded/list') return {data: [threadId]};
    assert.equal(request.method, 'turn/start');
    assert.equal(request.params.threadId, threadId);
    assert.equal(request.params.turnTrigger, 'job_completed');
    assert.equal(request.params.toolOutput.namespace, 'bg_bash');
    assert.equal(request.params.toolOutput.name, 'completed');
    notifications.push(JSON.parse(request.params.toolOutput.output));
    return {turn: {id: 'callback-turn'}};
  }, options);
  async function notified(id) {
    const directory = join(env.jobs, id);
    const deadline = performance.now() + 5000;
    while (performance.now() < deadline) {
      try {
        assert.equal(read(directory, 'delivery.json').status, 'accepted');
        const matching = notifications.filter((notice) => notice.job_id === id);
        assert.equal(matching.length, 1);
        return matching[0];
      } catch (error) {
        if (error.code !== 'ENOENT') throw error;
      }
      await sleep(20);
    }
    assert.fail(`Expected completion notification for ${id}`);
  }
  return {...env, notifications, notified};
}

test('zero wait returns a job and delivers short combined UTF-8 output once', async (t) => {
  const env = await appServer(t);
  const stdout = '界'.repeat(42);
  for (const stderr of ['x', 'xy', 'xyz']) {
    const command = `printf '%s' '${stdout}'; printf '%s' '${stderr}' >&2`;
    const {isError, value: job} = await env.call('bg_bash', {command, yield_time_ms: 0});
    assert.equal(isError, false);
    assert.deepEqual(job, {
      status: 'running', job_id: job.job_id, execution_context: {cwd: env.dir, umask: '0022'},
    });
    const notice = await env.notified(job.job_id);
    assert.equal(notice.exit_code, 0);
    assert.deepEqual(notice.execution_context, job.execution_context);
    if (Buffer.byteLength(stdout + stderr) <= 128) {
      assert.equal(notice.stdout, stdout);
      assert.equal(notice.stderr, stderr);
    } else {
      assert.equal(Object.hasOwn(notice, 'stdout'), false);
      assert.equal(Object.hasOwn(notice, 'stderr'), false);
      assert.match(notice.message, /\bstatus\b/);
    }
    const result = await env.status(job.job_id);
    assert.equal(result.stdout, stdout);
    assert.equal(result.stderr, stderr);
    const first = await env.status(job.job_id, {stream: 'stdout', offset: 0, limit: 4});
    assert.equal(first.stdout, '界');
    assert.equal(Object.hasOwn(first, 'stderr'), false);
    assert.deepEqual(first.output_ranges, {stdout: {total_bytes: 126, start: 0, end: 3}});
    const second = await env.status(job.job_id, {
      stream: 'stdout', offset: first.output_ranges.stdout.end, limit: 3,
    });
    assert.equal(second.stdout, '界');
    assert.equal(second.output_ranges.stdout.end, 6);
  }
  assert.equal(env.notifications.length, 3);
  assert.equal(env.launches(), 'xxx');
});

test('failed jobs make the end of each long log and earlier byte ranges available', async (t) => {
  const env = await appServer(t);
  const command = "printf 'stdout-begin:%09000d:stdout-end' 0; " +
    "printf 'stderr-begin:%010000d:failure-end' 0 >&2; exit 7";
  const {value: job} = await env.call('bg_bash', {command, yield_time_ms: 0});
  assert.equal(job.status, 'running');
  const notice = await env.notified(job.job_id);
  assert.equal(notice.exit_code, 7);
  assert.equal(Object.hasOwn(notice, 'stdout'), false);
  assert.equal(Object.hasOwn(notice, 'stderr'), false);
  assert.match(notice.message, /\bstatus\b/);
  const result = await env.status(job.job_id);
  assert.equal(result.exit_code, 7);
  assert.equal(result.truncated, true);
  const streams = {
    stdout: 'stdout-begin:' + '0'.repeat(9000) + ':stdout-end',
    stderr: 'stderr-begin:' + '0'.repeat(10000) + ':failure-end',
  };
  for (const [stream, contents] of Object.entries(streams)) {
    assert.equal(result[stream], contents.slice(-8192));
    assert.deepEqual(result.output_ranges[stream], {
      total_bytes: contents.length, start: contents.length - 8192, end: contents.length,
    });
    const first = await env.status(job.job_id, {stream, offset: 0, limit: 2048});
    assert.equal(first[stream], contents.slice(0, 2048));
    assert.deepEqual(first.output_ranges, {[stream]: {total_bytes: contents.length, start: 0, end: 2048}});
    const next = await env.status(job.job_id, {stream, offset: first.output_ranges[stream].end});
    assert.equal(first[stream] + next[stream], contents);
    assert.equal(next.output_ranges[stream].end, contents.length);
  }
  assert.equal((await env.status(job.job_id, {stream: 'stderr', offset: 0}, otherThread)).error,
    'Job not found in this chat');
});

test('status reads and pages a legacy job whose saved output was already truncated', async (t) => {
  const env = await appServer(t);
  const legacy = join(env.jobs, jobId);
  mkdirSync(legacy, {recursive: true});
  writeFileSync(join(legacy, 'owner.json'), JSON.stringify({threadId}));
  writeFileSync(join(legacy, 'result.json'), JSON.stringify({
    status: 'completed', job_id: jobId, exit_code: 4, signal: null,
    stdout: 'legacy stdout', stderr: 'legacy stderr', truncated: true,
  }));
  const result = await env.status(jobId);
  assert.equal(result.stdout, 'legacy stdout');
  assert.equal(result.stderr, 'legacy stderr');
  assert.equal(result.truncated, true);
  assert.equal(result.exit_code, 4);
  assert.equal(result.execution_context ?? null, null);
  const page = await env.status(jobId, {stream: 'stderr', offset: 7, limit: 6});
  assert.equal(page.stderr, 'stderr');
  assert.deepEqual(page.output_ranges, {stderr: {total_bytes: 13, start: 7, end: 13}});
  assert.equal(page.execution_context ?? null, null);
});

test('omitted and positive wait can return inline, and a shorter wait delivers once', async (t) => {
  const env = await appServer(t);
  const {tools} = await env.mcp('tools/list');
  assert.equal(tools.find((tool) => tool.name === 'bg_bash').inputSchema.properties.yield_time_ms.default, 5000);
  const command = "sleep 0.2; printf 'waited'";
  for (const options of [{}, {yield_time_ms: 1500}]) {
    const {isError, value} = await env.call('bg_bash', {command, ...options});
    assert.equal(isError, false);
    assert.equal(value.status, 'completed');
    assert.equal(value.stdout, 'waited');
    assert.equal(read(join(env.jobs, value.job_id), 'route.json'), 'inline');
  }
  const {value: job} = await env.call('bg_bash', {command, yield_time_ms: 1});
  assert.equal(job.status, 'running');
  assert.equal((await env.notified(job.job_id)).stdout, 'waited');
  assert.equal(env.notifications.length, 1);
  assert.equal(env.launches(), 'xxx');
});

test('commands inherit the service umask while job state stays private', async (t) => {
  for (const testCase of [
    {umask: '0000', fileMode: 0o666, directoryMode: 0o777},
    {umask: '0027', fileMode: 0o640, directoryMode: 0o750},
  ]) {
    await t.test(`service umask ${testCase.umask}`, async (t) => {
      const env = await appServer(t, testCase);
      const command = 'set -e; umask; pwd; : > command-file; mkdir command-dir; ' +
        'umask 0077; : > private-file; printf expected-stderr >&2';
      const {isError, value: job} = await env.call('bg_bash', {command});
      assert.equal(isError, false);
      assert.equal(job.status, 'completed');
      assert.equal(job.stdout, `${testCase.umask}\n${env.dir}\n`);
      assert.equal(job.stderr, 'expected-stderr');
      const mode = (path) => statSync(path).mode & 0o777;
      assert.equal(mode(join(env.dir, 'command-file')), testCase.fileMode);
      assert.equal(mode(join(env.dir, 'command-dir')), testCase.directoryMode);
      assert.equal(mode(join(env.dir, 'private-file')), 0o600);
      const directory = join(env.jobs, job.job_id);
      assert.equal(mode(env.jobs), 0o700);
      assert.equal(mode(directory), 0o700);
      for (const file of readdirSync(directory)) {
        assert.equal(mode(join(directory, file)), 0o600, file);
      }
      assert.deepEqual(job.execution_context, {cwd: env.dir, umask: testCase.umask});
      assert.deepEqual((await env.status(job.job_id)).execution_context, job.execution_context);
    });
  }
});

test('an executable launcher that exits before Bash starts has no execution context', async (t) => {
  const env = await appServer(t, {launcherPrelude: 'exit 19\n'});
  const {isError, value: job} = await env.call('bg_bash', {command: 'printf unexpected'});
  assert.equal(isError, true);
  assert.equal(job.exit_code, 19);
  assert.equal(job.execution_context, null);
  assert.equal(job.stdout, '');
  assert.equal((await env.status(job.job_id)).execution_context, null);
});

test('a launcher that closes the context descriptor can still run the command', async (t) => {
  const env = await appServer(t, {launcherPrelude: 'exec 3>&-\n'});
  const {isError, value: job} = await env.call('bg_bash', {
    command: 'printf expected-stdout; printf expected-stderr >&2', yield_time_ms: 0,
  });
  assert.equal(isError, false);
  assert.equal(job.execution_context, null);
  const notice = await env.notified(job.job_id);
  assert.equal(notice.exit_code, 0);
  assert.equal(notice.execution_context, null);
  assert.equal(notice.stdout, 'expected-stdout');
  assert.equal(notice.stderr, 'expected-stderr');
  assert.equal((await env.status(job.job_id)).execution_context, null);
});

test('a zero-wait receipt returns while Bash startup is blocked and status picks up context later', async (t) => {
  const env = await appServer(t, {
    launcherPrelude: 'attempt=0\nuntil [ -f "$BG_BASH_TEST_GATE" ]; do\n' +
      '  attempt=$((attempt + 1))\n  [ "$attempt" -lt 200 ] || exit 1\n  sleep 0.02\ndone\n',
  });
  let job;
  try {
    const response = await env.call('bg_bash', {command: 'printf started', yield_time_ms: 0});
    assert.equal(response.isError, false);
    job = response.value;
    assert.equal(job.status, 'running');
    assert.equal(job.execution_context, null);
    const status = await env.status(job.job_id);
    assert.equal(status.status, 'running');
    assert.equal(status.execution_context, null);
  } finally {
    writeFileSync(env.launcher + '.release', '');
  }
  const notice = await env.notified(job.job_id);
  assert.equal(notice.stdout, 'started');
  assert.deepEqual(notice.execution_context, {cwd: env.dir, umask: '0022'});
  assert.deepEqual((await env.status(job.job_id)).execution_context, notice.execution_context);
});

test('the worker of a background job is not a child of the server that started it', async (t) => {
  const env = await appServer(t, {
    launcherPrelude: 'attempt=0\nuntil [ -f "$BG_BASH_TEST_GATE" ]; do\n' +
      '  attempt=$((attempt + 1))\n  [ "$attempt" -lt 200 ] || exit 1\n  sleep 0.02\ndone\n',
  });
  let job;
  try {
    job = (await env.call('bg_bash', {command: 'printf survived', yield_time_ms: 0})).value;
    assert.equal(job.status, 'running');
    const found = spawnSync('/usr/bin/pgrep', ['-f', `worker.mjs ${join(env.jobs, job.job_id)}`], {encoding: 'utf8'});
    const workers = found.stdout.split('\n').filter(Boolean);
    assert.equal(workers.length, 1);
    const parent = spawnSync('/bin/ps', ['-o', 'ppid=', '-p', workers[0]], {encoding: 'utf8'}).stdout.trim();
    assert.equal(parent, '1');
  } finally {
    writeFileSync(env.launcher + '.release', '');
  }
  assert.equal((await env.notified(job.job_id)).stdout, 'survived');
});

test('default wait returns in five seconds while a longer wait still returns inline', async (t) => {
  const env = await appServer(t);
  const gate = 'for attempt in {1..500}; do ' +
    '[[ -d "${BG_BASH_TEST_GATE%/*}" ]] || exit 1; ' +
    'if [[ -f "$BG_BASH_TEST_GATE" ]]; then break; fi; ' +
    'sleep 0.02; done; [[ -f "$BG_BASH_TEST_GATE" ]] || exit 1; ';
  const started = performance.now();
  let longerSettled = false;
  const defaultCall = env.call('bg_bash', {command: gate + 'printf default'});
  const longerCall = env.call('bg_bash', {command: gate + 'printf longer', yield_time_ms: 20_000})
    .finally(() => { longerSettled = true; });
  const calls = Promise.allSettled([defaultCall, longerCall]);
  let beforeRelease;
  try {
    await defaultCall;
    beforeRelease = {
      elapsed: performance.now() - started,
      longerSettled,
      launches: env.launches(),
      notifications: env.notifications.length,
    };
  } finally {
    // Release both shell commands even if the first tool call fails.
    writeFileSync(env.launcher + '.release', '');
    const results = await calls;
    const responses = results.filter((result) => result.status === 'fulfilled')
      .map((result) => result.value.value);
    await Promise.all(responses.filter(({status}) => status === 'running')
      .map(({job_id}) => env.notified(job_id)));
  }

  const defaultResult = await defaultCall;
  const longerResult = await longerCall;
  assert.ok(beforeRelease.elapsed >= 4500 && beforeRelease.elapsed <= 8000,
    `Default wait took ${Math.round(beforeRelease.elapsed)} ms`);
  assert.equal(beforeRelease.longerSettled, false);
  assert.equal(beforeRelease.launches, 'xx');
  assert.equal(beforeRelease.notifications, 0);
  assert.equal(defaultResult.isError, false);
  assert.equal(defaultResult.value.status, 'running');
  assert.equal(longerResult.isError, false);
  assert.equal(longerResult.value.status, 'completed');
  assert.equal(longerResult.value.stdout, 'longer');
  assert.equal(read(join(env.jobs, longerResult.value.job_id), 'route.json'), 'inline');
  assert.deepEqual(env.notifications.map(({job_id, stdout}) => ({job_id, stdout})), [{
    job_id: defaultResult.value.job_id, stdout: 'default',
  }]);
});

test('running status and completion keep the context set by Bash startup', async (t) => {
  const env = await appServer(t, {bashEnv: 'cd state\numask 0007\n'});
  const command = '[[ $(umask) == 0007 && $(pwd) == "${BG_BASH_TEST_GATE%/*}/state" ]] || exit 2; ' +
    "printf 'first'; " +
    'for attempt in {1..500}; do ' +
    'if [[ -f "$BG_BASH_TEST_GATE" ]]; then printf second; exit 0; fi; ' +
    'sleep 0.01; done; exit 1';
  const {value: job} = await env.call('bg_bash', {command, yield_time_ms: 0});
  const deadline = performance.now() + 3000;
  try {
    assert.deepEqual(job.execution_context, {cwd: join(env.dir, 'state'), umask: '0007'});
    let result;
    do {
      result = await env.status(job.job_id, {stream: 'stdout'});
      if (result.stdout === 'first') break;
      await sleep(20);
    } while (performance.now() < deadline);
    assert.equal(result.status, 'running');
    assert.deepEqual(result.execution_context, job.execution_context);
    assert.equal(result.stdout, 'first');
    const eof = await env.status(job.job_id, {stream: 'stdout', offset: 99});
    assert.equal(eof.stdout, '');
    assert.deepEqual(eof.output_ranges.stdout, {total_bytes: 5, start: 5, end: 5});
    assert.equal(env.notifications.length, 0);
  } finally {
    writeFileSync(env.launcher + '.release', '');
  }
  const notice = await env.notified(job.job_id);
  assert.deepEqual(notice.execution_context, job.execution_context);
  assert.equal(notice.stdout, 'firstsecond');
  assert.equal(notice.exit_code, 0);
  assert.deepEqual((await env.status(job.job_id)).execution_context, job.execution_context);
});

test('invalid wait and status range arguments are rejected', async (t) => {
  const env = await appServer(t);
  for (const yield_time_ms of [-1, 1.5, '0', null, Number.MAX_SAFE_INTEGER + 1]) {
    const {isError, value} = await env.call('bg_bash', {command: ':', yield_time_ms});
    assert.equal(isError, true);
    assert.match(value.error, /yield_time_ms/);
  }
  assert.throws(env.launches, {code: 'ENOENT'});
  const {value: job} = await env.call('bg_bash', {command: 'printf foo'});
  for (const [key, value] of [
    ['stream', 'combined'], ['offset', -1], ['offset', 0.2], ['offset', '1'], ['offset', null],
    ['limit', 0], ['limit', 8193], ['limit', 1.5], ['limit', null],
  ]) {
    const response = await env.call('status', {job_id: job.job_id, [key]: value});
    assert.equal(response.isError, true);
    assert.match(response.value.error, new RegExp(key));
  }
});
