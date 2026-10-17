// Run: node --test cloudflare/test/*.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { describe, it } from "node:test";

import { keepAwakeOrStop, probeBusy } from "../src/keepalive.mjs";

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function recorder() {
  const calls = [];
  return {
    calls,
    renew: () => calls.push("renew"),
    stop: async () => calls.push("stop"),
  };
}

describe("keepAwakeOrStop", () => {
  it("renews and does not stop while the server is busy", async () => {
    const r = recorder();
    const res = json({ busy: true });
    const out = await keepAwakeOrStop({ fetchBusy: async () => res, ...r });
    assert.equal(out, "renewed");
    assert.deepEqual(r.calls, ["renew"]);
    assert.ok(res.bodyUsed, "body must be drained so containerFetch ends the in-flight request");
  });

  it("stops when the server is idle", async () => {
    const r = recorder();
    const out = await keepAwakeOrStop({ fetchBusy: async () => json({ busy: false }), ...r });
    assert.equal(out, "stopped");
    assert.deepEqual(r.calls, ["stop"]);
  });

  it("stops when the probe throws", async () => {
    const r = recorder();
    const fetchBusy = async () => { throw new Error("Network connection lost."); };
    assert.equal(await keepAwakeOrStop({ fetchBusy, ...r }), "stopped");
    assert.deepEqual(r.calls, ["stop"]);
  });

  it("stops and aborts the request when the probe times out", async () => {
    const r = recorder();
    let signal;
    const fetchBusy = (s) => { signal = s; return new Promise(() => {}); };
    const started = Date.now();
    assert.equal(await keepAwakeOrStop({ fetchBusy, timeoutMs: 50, ...r }), "stopped");
    assert.ok(Date.now() - started < 2000);
    assert.ok(signal.aborted);
    assert.deepEqual(r.calls, ["stop"]);
  });

  it("stops when the body never finishes", async () => {
    const r = recorder();
    const stalled = new Response(new ReadableStream({ start() {} }), { status: 200 });
    const out = await keepAwakeOrStop({ fetchBusy: async () => stalled, timeoutMs: 50, ...r });
    assert.equal(out, "stopped");
    assert.deepEqual(r.calls, ["stop"]);
  });
});

describe("probeBusy", () => {
  it("is false on a non-2xx answer even if it says busy, and drains the body", async () => {
    const res = json({ busy: true }, 503);
    assert.equal(await probeBusy(async () => res), false);
    assert.ok(res.bodyUsed);
  });

  it("is false on a malformed body", async () => {
    assert.equal(await probeBusy(async () => new Response("<html>")), false);
    assert.equal(await probeBusy(async () => new Response("null")), false);
    assert.equal(await probeBusy(async () => json({ busy: "yes" })), false);
  });
});

// Load the real src/index.js with the library and the HTML import stubbed, so
// the override is checked against a stand-in parent class.
const PARENT_STUB = `
export class Container {
  constructor(ctx, env) { this.ctx = ctx; this.env = env; this.calls = []; }
  async containerFetch() { throw new Error("stub: set containerFetch per test"); }
  renewActivityTimeout() { this.calls.push("renew"); }
  async onActivityExpired() { this.calls.push("parent.onActivityExpired"); }
}
export function getContainer() { throw new Error("stub: unused"); }
`;

describe("RecallContainer (src/index.js)", { skip: !registerHooks && "needs node >= 22.15" }, async () => {
  registerHooks?.({
    resolve(specifier, context, nextResolve) {
      if (specifier === "@cloudflare/containers") {
        return { url: `data:text/javascript,${encodeURIComponent(PARENT_STUB)}`, shortCircuit: true };
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.endsWith(".html")) {
        return { format: "module", source: 'export default "<html></html>";', shortCircuit: true };
      }
      if (url.endsWith("/src/index.js")) {  // ESM, but cloudflare/package.json says commonjs
        return { format: "module", source: readFileSync(new URL(url), "utf8"), shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });
  const { RecallContainer } = registerHooks ? await import("../src/index.js") : {};
  const env = {
    RECALL_R2_BUCKET: "b", RECALL_R2_ENDPOINT: "e", RECALL_R2_ACCESS_KEY: "a",
    RECALL_R2_SECRET_KEY: "s", ANTHROPIC_API_KEY: "k", CLAUDE_CODE_OAUTH_TOKEN: "t",
    CCRECALL_TYPESAFE_API_KEY: "j", RECALL_SEED_TENANT: "x", ANTHROPIC_BASE_URL: "http://proxy",
  };
  const make = (containerFetch) => {
    const c = new RecallContainer({}, env);
    c.containerFetch = containerFetch;
    return c;
  };

  it("forwards the LLM and Jev secrets and no ANTHROPIC_BASE_URL", () => {
    const c = new RecallContainer({}, env);
    assert.deepEqual(Object.keys(c.envVars).sort(), [
      "ANTHROPIC_API_KEY", "CCRECALL_TYPESAFE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
      "RECALL_R2_ACCESS_KEY", "RECALL_R2_BUCKET", "RECALL_R2_ENDPOINT",
      "RECALL_R2_SECRET_KEY", "RECALL_SEED_TENANT",
    ]);
    assert.equal(c.envVars.CLAUDE_CODE_OAUTH_TOKEN, "t");
    assert.equal(c.envVars.CCRECALL_TYPESAFE_API_KEY, "j");
  });

  it("asks /v1/busy and renews instead of stopping when busy", async () => {
    let asked;
    const c = make(async (url, init) => { asked = url; assert.ok(init.signal); return json({ busy: true }); });
    await c.onActivityExpired();
    assert.equal(new URL(asked).pathname, "/v1/busy");
    assert.deepEqual(c.calls, ["renew"]);
  });

  it("falls back to the parent stop when idle", async () => {
    const c = make(async () => json({ busy: false }));
    await c.onActivityExpired();
    assert.deepEqual(c.calls, ["parent.onActivityExpired"]);
  });

  it("falls back to the parent stop when containerFetch throws", async () => {
    const c = make(async () => { throw new Error("boom"); });
    await c.onActivityExpired();
    assert.deepEqual(c.calls, ["parent.onActivityExpired"]);
  });
});
