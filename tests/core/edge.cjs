// Load the generated module unchanged. Use native Docker or a fault-injecting Container handle.
const { Miniflare, convertV4MiniflareOptions } = require("miniflare");
const { randomBytes } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { execFileSync, spawn } = require("node:child_process");
const assert = require("node:assert/strict");

const [folder, image, mode] = process.argv.slice(2);
const native = mode === "--native";
assert(folder && image && (!mode || native), "usage: node tests/core/edge.cjs CONTEXT IMAGE [--native]");
const config = JSON.parse(readFileSync(resolve(folder, "wrangler.jsonc")));
const edge = readFileSync(resolve(folder, config.main), "utf8");
const token = randomBytes(32).toString("hex");
const bindings = { LIVETXT_KEY: randomBytes(32).toString("hex"), LIVETXT_TOKEN: token };
const docker = (...args) => execFileSync("docker", args, {
  env: { ...process.env, ...bindings }, encoding: "utf8",
}).trim();

// The image has no external network and no host port. Its own loopback is
// accessible via a minimal HTTP client executed in the test container.
const client = `
import http.client, json, sys
method, path, headers = json.loads(sys.stdin.buffer.readline())
conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=95)
conn.request(method, path, sys.stdin.buffer.read(), headers)
r = conn.getresponse()
print(json.dumps([r.status, dict(r.getheaders())]), flush=True)
sys.stdout.buffer.write(r.read())
`;
let container, probes = 0, posts = 0, drop = false, committed;
function restart() {
  if (container) docker("stop", "--time", "2", container);
  container = undefined;
  container = docker("run", "--rm", "-d", "--pull=never", "--network=none", "--read-only",
    "--tmpfs", "/tmp", "--cap-drop=ALL", "-e", "LIVETXT_KEY", "-e", "LIVETXT_TOKEN", image);
}

async function origin(request) {
  const path = new URL(request.url).pathname;
  if (path === "/health") {
    probes++;
    if (probes === 1) return new Response(null, {status:503});
  } else {
    assert.equal(path, "/v1/run");
    assert.equal(request.method, "POST");
    posts++;
  }
  const headers = {};
  for (const h of ["authorization", "content-type"]) {
    if (request.headers.has(h)) headers[h] = request.headers.get(h);
  }
  const child = spawn("docker", ["exec", "-i", container, "python", "-c", client]);
  const chunks = [];
  child.stdout.on("data", b => chunks.push(b));
  const done = new Promise((ok, fail) => {
    child.once("error", fail);
    child.once("close", ok);
  });
  child.stdin.write(JSON.stringify([request.method, path, headers]) + "\n");
  child.stdin.end(Buffer.from(await request.arrayBuffer()));
  if (await done) {
    if (path === "/health") return new Response(null, {status:503});
    throw Error("local HTTP client failed");
  }
  const raw = Buffer.concat(chunks);
  const offset = raw.indexOf(10);
  const [status, responseHeaders] = JSON.parse(raw.subarray(0, offset));
  const body = raw.subarray(offset+1);
  if (drop && path === "/v1/run") {
    drop = false;
    committed = JSON.parse(body);
    return new Response(null, {status:599});
  }
  return new Response(body, {status, headers:responseHeaders});
}
const harness = `
import { DurableObject } from 'cloudflare:workers';
import { LiveTxt } from './edge.js';
export { default } from './edge.js';
export class Local extends DurableObject {
  async fetch(request) {
    const port = this.env.ORIGIN;
    const container = {
      running:false, images:{base:"local"},
      start({image,env}) {
        if (image !== "local" || !env.LIVETXT_TOKEN || !env.LIVETXT_KEY || env.UNRELATED)
          throw Error("incorrect container bindings");
        this.running = true;
      },
      setInactivityTimeout(){},
      getTcpPort(n) {
        if (n !== 8080 || !this.running) throw Error("unexpected port");
        return {async fetch(...args) {
          const result = await port.fetch(...args);
          if (result.status === 599) throw Error("response dropped after processing");
          return result;
        }};
      }
    };
    return LiveTxt.prototype.fetch.call({ctx:{container},env:this.env}, request);
  }
}`;
function runtime(secrets) {
  if (native) {
    const [binding] = config.durable_objects.bindings;
    const [app] = config.containers;
    assert.equal(binding.class_name, app.class_name);
    assert(config.migrations.some(m => m.new_sqlite_classes.includes(app.class_name)));
    return new Miniflare(convertV4MiniflareOptions({
      port:0, host:"127.0.0.1", containerEngine:"unix:///var/run/docker.sock",
      workers:[{
        name:config.name, compatibilityDate:config.compatibility_date,
        modules:true, modulesRoot:resolve(folder), scriptPath:resolve(folder, config.main),
        bindings:secrets,
        durableObjects:{[binding.name]:{
          className:app.class_name, useSQLite:true,
          container:{images:Object.keys(app.images).map(name => ({name, image}))},
        }},
      }],
    }));
  }
  return new Miniflare(convertV4MiniflareOptions({
    port:0, host:"127.0.0.1", workers:[{
      name:config.name, compatibilityDate:config.compatibility_date,
      modules:[
        { type:"ESModule", path:"test.js", contents:harness },
        { type:"ESModule", path:"edge.js", contents:edge },
      ],
      bindings:{...secrets, UNRELATED:"private"},
      durableObjects:{RUNTIME:{className:"Local", useSQLite:true}},
      serviceBindings:{ORIGIN:origin},
    }],
  }));
}
async function run() {
  let mf = runtime({...bindings, LIVETXT_KEY:token});
  async function coldStart() {
    if (!native) return restart();
    await mf.dispose();
    mf = runtime(bindings);
  }
  async function send(data, status=200, auth=token, method="POST", path="/v1/run") {
    const r = await mf.dispatchFetch("http://localhost"+path, {
      method, headers:{ Authorization:"Bearer "+auth, "Content-Type":"application/json" },
      body: method === "POST" ? JSON.stringify(data) : undefined,
    });
    assert.equal(r.status, status);
    assert.equal(r.headers.get("cache-control"), "no-store");
    assert.match(r.headers.get("content-type"), /^application\/json/);
    const out = await r.json();
    if (status !== 200) {
      assert.deepEqual(Object.keys(out), ["error"]);
      assert.equal(typeof out.error, "string");
    }
    return out;
  }
  try {
    const a = {id:"1", conversation:"a", input:"add 5"};
    await send(a, 503);
    await mf.dispose();
    mf = runtime(bindings);
    await send(a, 401, "x".repeat(token.length));
    await send(a, 405, token, "GET");
    await send(a, 404, token, "GET", "/missing");
    assert.equal(probes, 0);
    await coldStart();
    await send({}, 400);
    if (!native) assert(probes >= 2);
    await send({...a, input:"a".repeat(2000001)}, 413);
    if (!native) {
      const before = posts;
      drop = true;
      await send(a, 503);
      assert.equal(posts, before + 1);
    }
    const retry = await send(a);
    assert.equal(retry.messages.at(-1), "Result 5");
    assert.deepEqual(retry, native ? await send(a) : committed);
    // A legal request can exceed 2 MB once the caller returns signed state.
    const large = {...a, conversation:"large", metadata:{padding:"x".repeat(1999000)}};
    const first = await send(large);
    const repeated = {...large, state:first.state};
    assert(Buffer.byteLength(JSON.stringify(repeated)) > 2000000);
    const state = retry.state;
    await coldStart();
    assert.deepEqual(await send(repeated), first);
    await send({...repeated, input:"add 6"}, 409);
    const advanced = await send({...repeated, id:"2"});
    assert.equal(advanced.state.memory.userdata.count, 10);
    assert.deepEqual(await send({...a, state}), retry);
    await send({...a, state, input:"add 6"}, 409);
    await send({...a, state, conversation:"b"}, 409);
    const next = await send({...a,state,id:"2",input:"account"});
    assert(next.events.some(e => e.type==="handoff" && e.agent==="specialist"));
    assert.equal(next.state.memory.userdata.count, 5);
    await coldStart();
    const last = await send({...a, state:next.state, id:"3", input:"check"});
    assert.deepEqual(last.messages, ["Account for a"]);
    const old = {...a, state:last.state};
    assert.deepEqual(await send(old), {...retry, state:last.state});
    await send({...old, input:"add 6"}, 409);
    assert.deepEqual(await send({...large, state:advanced.state}),
      {...first, state:advanced.state});
    console.log(native ? "Native Docker, auth, retries, isolation and handoff passed"
      : "Edge HTTP, auth, health retries, lost response, isolation and handoff passed");
  } finally {
    try {
      await mf.dispose();
    } finally {
      if (container) docker("stop", "--time", "2", container);
    }
  }
}
run().catch(e => {console.error(e); process.exitCode=1;});
