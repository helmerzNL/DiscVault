"""Signing out leaves nothing of the user behind in Cache Storage.

The worker is run in Node with an in-memory Cache Storage.
"""

import shutil
import subprocess
import unittest
from pathlib import Path

WORKER = Path(__file__).resolve().parents[2] / "frontend" / "service-worker.js"

SCRIPT = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const stores = new Map();
const keyOf = request => (typeof request === "string" ? request : request.url);
const open = async name => {
  if (!stores.has(name)) stores.set(name, new Map());
  const store = stores.get(name);
  return {
    put: async (request, response) => { store.set(keyOf(request), response); },
    match: async request => store.get(keyOf(request)),
    keys: async () => [...store.keys()],
    delete: async request => store.delete(keyOf(request))
  };
};
const caches = {
  open,
  keys: async () => [...stores.keys()],
  delete: async name => stores.delete(name),
  match: async () => undefined
};
const pending = [];
const listeners = {};
const self = {
  location: { origin: "https://dv.test" },
  navigator: { onLine: true },
  addEventListener(type, handler) { listeners[type] = handler; },
  skipWaiting: async () => {}
};
const fetch = request => new Promise(resolve => pending.push({ request, resolve }));
const context = vm.createContext({ self, caches, fetch, Response, Headers, Request, URL, console });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const run = code => vm.runInContext(code, context);
const settle = () => new Promise(resolve => setTimeout(resolve, 20));
const reply = type => new Response("{}", { status: 200, headers: { "Content-Type": type } });
const cached = () => [...stores.values()].flatMap(store => [...store.keys()]).sort();

(async () => {
  const app = await open(run("APP_CACHE"));
  await app.put("https://dv.test/", reply("text/html; charset=utf-8"));
  await app.put("https://dv.test/favicon-32.png", reply("image/png"));

  const early = context.handleApi(new Request("https://dv.test/api/next/profile"));
  const out = context.handleApi(new Request("https://dv.test/api/next/auth/logout", { method: "POST" }));
  await settle();
  pending[1].resolve(reply("application/json"));
  await out;
  pending[0].resolve(reply("application/json"));
  await early;
  await settle();
  assert.deepStrictEqual(cached(), ["https://dv.test/favicon-32.png"]);

  const later = context.handleApi(new Request("https://dv.test/api/next/health"));
  await settle();
  pending[2].resolve(reply("application/json"));
  await later;
  await settle();
  assert.ok(cached().includes("https://dv.test/api/next/health"));

  // An update installing around a sign-out asks for the pages as nobody.
  stores.clear();
  pending.length = 0;
  const added = [];
  (await open(run("APP_CACHE"))).add = async url => { added.push(url); };
  const shell = await open(run("APP_CACHE"));
  context.caches.open = async () => ({ ...shell, add: async url => { added.push(url); } });
  let installed;
  listeners.install({ waitUntil: promise => { installed = promise; } });
  await settle();
  assert.deepStrictEqual(pending.map(item => [item.request.url, item.request.credentials]), [
    ["https://dv.test/", "omit"],
    ["https://dv.test/api/next/app", "omit"]
  ]);
  pending.forEach(item => item.resolve(reply("text/html")));
  await installed;
  assert.ok(!added.includes("/") && !added.includes("/api/next/app"));
  assert.deepStrictEqual(cached(), ["https://dv.test/", "https://dv.test/api/next/app"]);
})().catch(error => { console.error(error); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class SignOutCacheTests(unittest.TestCase):
    def test_pages_and_late_responses_do_not_stay(self):
        result = subprocess.run(
            ["node", "-e", SCRIPT, str(WORKER)], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
