// A finished command reaches its thread through the process that hosts the thread. That process
// can be gone by then: `codex exec` exits after its turn, a terminal session or Codex Desktop is
// closed, and the managed App Server unloads a thread that sits idle. The worker outlives all of
// them. When the result has nowhere to go, it loads the thread on the managed App Server, which
// then runs the waiting event.

import {execFile, execFileSync} from 'node:child_process';
import {existsSync} from 'node:fs';
import {join} from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';
import {connect} from './rpc.mjs';
import {readJson, saveJson} from './state.mjs';

// One unit is a second. Tests shorten it.
const unit = Number(process.env.WAYSTONE_BG_BASH_ADOPTION_UNIT_MS) || 1_000;

// A start time tells one process from a later one that got the same PID.
export function startTime(pid) {
  for (const ps of ['/bin/ps', '/usr/bin/ps']) {
    try {
      return execFileSync(ps, ['-o', 'lstart=', '-p', String(pid)],
        {encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore']}).trim();
    } catch {}
  }
  return '';
}

function alive({pid, since}) {
  try {
    process.kill(pid, 0);
  } catch (error) {
    if (error.code !== 'EPERM') return false;
  }
  return !since || startTime(pid) === since;
}

// `deliver` repeats the worker's own delivery and returns its receipt.
export async function adopt({socket, threadId, deliveryMode, host, launcher}, result, directory, deliver) {
  const jobId = result.job_id;
  const record = (value) => {
    try {
      saveJson(join(directory, 'adoption.json'), {...value, at: new Date().toISOString()});
    } catch {}
  };

  // Run one step on the managed App Server. It may be restarting, so allow it some time.
  async function daemon(work, patience = 90) {
    const deadline = performance.now() + patience * unit;
    let asked = false;
    for (;;) {
      let rpc;
      try {
        rpc = connect(socket);
        await rpc.initialize('waystone-bg-bash');
      } catch (error) {
        rpc?.close();
        if (performance.now() >= deadline) throw error;
        if (!asked && launcher && existsSync(launcher) && !process.env.WAYSTONE_BG_BASH_SOCKET) {
          asked = true;
          await new Promise((done) => execFile(launcher, ['app-server', 'daemon', 'start'], {timeout: 30_000}, done));
        }
        await sleep(3 * unit);
        continue;
      }
      try {
        return await work(rpc);
      } finally {
        rpc.close();
      }
    }
  }
  async function queued(rpc) {
    let cursor;
    do {
      const page = await rpc.call('thread/queue/list', {threadId, cursor, limit: 100});
      const entry = page.data.find((item) => item.clientUserMessageId === jobId);
      if (entry) return entry;
      cursor = page.nextCursor;
    } while (cursor);
    return null;
  }
  // Codex lets one process write to a thread. It refuses this while another process hosts the thread.
  const load = (rpc) => rpc.call('thread/resume', {threadId, excludeTurns: true});

  let receipt = readJson(join(directory, 'delivery.json'));
  if (receipt?.status === 'accepted') return;
  if (receipt?.status === 'unknown') {
    record({status: 'unknown', reason: 'the delivery may have arrived, so it was not repeated'});
    return;
  }
  const managed = deliveryMode !== 'desktop-queue';
  // An older server does not say which process hosts the thread. Its queue is left to that host.
  if (!managed && !host) return;
  try {
    if (managed) {
      // The thread lived on the managed App Server, which has unloaded it since.
      let loaded = false;
      try {
        await daemon(load);
        loaded = true;
      } catch {}
      if (loaded) {
        receipt = await deliver();
        if (receipt?.status === 'accepted') {
          record({status: 'reloaded', reason: 'the managed App Server had unloaded the thread'});
          return;
        }
        if (receipt?.status === 'unknown') return;
      }
    }

    // From here the event waits in the thread's queue, where the worker put it or where it goes now.
    let requeued = false;
    if (!await daemon(queued)) {
      if (receipt?.status === 'queued') return;
      const status = result.exit_code === 0 ? 'succeeded' : 'failed';
      await daemon((rpc) => rpc.call('thread/queue/add', {
        threadId, clientUserMessageId: jobId,
        input: [{type: 'text', text: `[bg_bash 后台事件] job_id=${jobId} status=${status}`}],
      }));
      requeued = true;
    }
    const taken = () => {
      if (requeued) record({status: 'requeued', reason: 'the first delivery did not arrive'});
    };
    // A host that is still there runs the event when its thread is idle.
    for (let waited = 1; !managed && alive(host); waited++) {
      await sleep(2 * unit);
      if ((waited <= 15 || waited % 8 === 0) && !await daemon(queued, 30)) return taken();
    }
    if (!managed) await sleep(3 * unit);
    const queue = await daemon(async (rpc) => {
      if (!await queued(rpc)) return 'taken';
      try {
        await load(rpc);
      } catch (error) {
        if (/active writer/.test(error.message)) return 'hosted';
        throw error;
      }
      for (let waited = 0; waited < 30 && await queued(rpc); waited++) await sleep(unit);
      return await queued(rpc) ? 'waiting' : 'started';
    });
    if (queue === 'taken') taken();
    else if (queue === 'hosted') record({status: 'left', reason: 'another process hosts the thread and runs the event'});
    else {
      record({status: 'resumed', queue, reason: managed ? 'the managed App Server had unloaded the thread'
        : 'the process that hosted the thread has exited'});
    }
  } catch (error) {
    record({status: 'failed', error: error.message});
  }
}
