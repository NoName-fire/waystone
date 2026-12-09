import {spawn} from 'node:child_process';
import {createWriteStream} from 'node:fs';
import {appendFile, readFile, stat} from 'node:fs/promises';
import {join} from 'node:path';
import {pipeline} from 'node:stream/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {adopt} from './adoption.mjs';
import {deliverResult} from './delivery.mjs';
import {streams} from './output.mjs';
import {readJson, saveJson} from './state.mjs';

const directory = process.argv[2];
const notificationLimit = 128;
const jobId = directory.split('/').at(-1);

// Sample inside the command's Bash, after its startup file. Keep diagnostics
// off the command's streams even if the launcher closes extra descriptors.
const contextPrelude = String.raw`{ { builtin pwd -P && builtin umask && builtin printf '\0'; } >&3; } 2>/dev/null || :
exec 3>&-
`;

async function recordContext(stream) {
  let record = '';
  stream.setEncoding('utf8');
  for await (const chunk of stream) {
    record += chunk;
    if (record.length > 65536) break;
    if (!record.includes('\0')) continue;
    const match = /^(\/[\s\S]*)\n([0-7]{4})\n\0$/.exec(record);
    if (match) {
      const context = {cwd: match[1], umask: match[2]};
      saveJson(join(directory, 'execution-context.json'), context);
      return context;
    }
    break;
  }
  return null;
}

function launch({launcher, sandboxState, command, commandUmask}) {
  // A worker serves exactly one command. Older servers omit commandUmask.
  const privateMask = process.umask(commandUmask ?? process.umask());
  try {
    return spawn(launcher, ['sandbox', '--sandbox-state-json', JSON.stringify(sandboxState),
      '--', '/bin/bash', '-c', contextPrelude + command], {stdio: ['ignore', 'pipe', 'pipe', 'pipe']});
  } finally {
    process.umask(privateMask);
  }
}

async function runCommand(request) {
  const child = launch(request);
  let launchError;
  const closed = new Promise((resolve) => {
    child.once('error', (error) => { launchError = error; });
    child.once('close', (exit_code, signal) => resolve({exit_code, signal}));
  });
  // Only the worker owns the log descriptors. Wait for every inherited pipe
  // to close and both files to finish writing before publishing the result.
  const writes = streams.map((name) => pipeline(child[name],
    createWriteStream(join(directory, name + '.log'), {flags: 'wx', mode: 0o600})));
  // A closed control channel can lose metadata without affecting the command.
  const contextRead = recordContext(child.stdio[3]).catch(() => null);
  const [outcome, logs, context] = await Promise.all([closed, Promise.allSettled(writes), contextRead]);
  outcome.execution_context = context;
  for (const log of logs) if (log.status === 'rejected') throw log.reason;
  if (launchError) {
    outcome.exit_code = null;
    await appendFile(join(directory, 'stderr.log'), 'Could not launch the Codex sandbox: ' + launchError.message);
  }
  outcome.output_bytes = {};
  for (const name of streams) outcome.output_bytes[name] = (await stat(join(directory, name + '.log'))).size;
  if (outcome.output_bytes.stdout + outcome.output_bytes.stderr <= notificationLimit) {
    for (const name of streams) outcome[name] = await readFile(join(directory, name + '.log'), 'utf8');
    outcome.truncated = false;
  }
  return outcome;
}

async function run() {
  process.stdin.setEncoding('utf8');
  let input = '';
  for await (const chunk of process.stdin) input += chunk;
  const request = JSON.parse(input);
  let result;
  try {
    result = {status: 'completed', job_id: jobId, ...await runCommand(request)};
  } catch (error) {
    result = {status: 'failed', job_id: jobId, exit_code: null, error: error.message};
  }
  saveJson(join(directory, 'result.json'), result);
  const deadline = performance.now() + 15_000;
  let route;
  while (!(route = readJson(join(directory, 'route.json'))) && performance.now() < deadline) await sleep(40);
  if (route !== 'push') return;
  const delivery = join(directory, 'delivery.json');
  const notification = result.stdout === undefined
    ? {...result, message: 'Use status with this job_id to read the saved command output.'}
    : result;
  const deliver = async () => {
    await deliverResult(request, notification, (receipt) => saveJson(delivery, receipt));
    return readJson(delivery);
  };
  await deliver();
  // The thread's host may have exited or unloaded the thread while the command ran.
  await adopt(request, result, directory, deliver);
}

try {
  await run();
} catch (error) {
  if (!readJson(join(directory, 'result.json'))) {
    saveJson(join(directory, 'result.json'), {status: 'failed', job_id: jobId, error: error.message});
  }
  process.exitCode = 1;
}
