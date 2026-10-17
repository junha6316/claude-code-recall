// Keep-awake decision for RecallContainer.onActivityExpired (index.js).
// No cloudflare:* imports, so `node --test cloudflare/test/*.test.mjs` can exercise it.

// /v1/busy reads an in-memory flag (builds run off the event loop), so a
// slow answer means a wedged server: stop it rather than keep paying for it.
export const BUSY_PROBE_TIMEOUT_MS = 5000;

// True only when the container answers {"busy": true} in time. Any error,
// non-2xx, malformed body or timeout is false, i.e. the usual stop.
export async function probeBusy(fetchBusy, timeoutMs = BUSY_PROBE_TIMEOUT_MS) {
  const ctrl = new AbortController();
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => {
      ctrl.abort();
      reject(new Error(`no answer within ${timeoutMs} ms`));
    }, timeoutMs);
  });
  try {
    const res = await Promise.race([fetchBusy(ctrl.signal), expired]);
    // Always drain the body: containerFetch counts the request as in flight
    // until its body is consumed, and an in-flight container never sleeps.
    const body = await Promise.race([res.text(), expired]);
    return res.ok && JSON.parse(body).busy === true;
  } catch (e) {
    console.log(`Busy probe failed, stopping as usual: ${e}`);
    return false;
  } finally {
    clearTimeout(timer);
  }
}

// Returning without stopping is enough to keep the container up: the
// library's alarm calls onActivityExpired again once the renewed window ends.
export async function keepAwakeOrStop({ fetchBusy, renew, stop, timeoutMs }) {
  if (await probeBusy(fetchBusy, timeoutMs)) {
    console.log("Activity expired during a build, keeping the container awake");
    renew();
    return "renewed";
  }
  await stop();
  return "stopped";
}
