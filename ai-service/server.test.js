import assert from "node:assert/strict";
import { test } from "node:test";
import { createProvider, fauxAssistantMessage, fauxProvider } from "@earendil-works/pi-ai";
import { PROVIDERS } from "./providers.js";
import { createService, errorFromPi } from "./server.js";

async function start(t, options) {
  const server = createService({ env: {}, ...options });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const base = `http://127.0.0.1:${server.address().port}`;
  return async (method, path, body, headers) => {
    const response = await fetch(base + path, {
      method,
      headers,
      body: typeof body === "string" ? body : body && JSON.stringify(body),
    });
    return { status: response.status, body: await response.json() };
  };
}

function fauxProviders(...responses) {
  const faux = fauxProvider({ provider: "faux", models: [{ id: "chat-1" }] });
  faux.setResponses(responses);
  return [{ provider: faux.provider, apiKey: true }];
}

const key = (value) => ({ type: "api_key", key: value });
const completion = { provider: "faux", model: "chat-1", system: "s", prompt: "p", maxTokens: 50, credential: key("k") };

// Signs in by pasting a code, and records the auth each classify request got.
function loginProvider({ refresh, seen = [] } = {}) {
  const provider = createProvider({
    id: "acme",
    name: "Acme",
    baseUrl: "https://acme.example",
    auth: {
      apiKey: { name: "key", resolve: async ({ credential }) => credential && { auth: { apiKey: credential.key } } },
      oauth: {
        name: "Acme",
        async login({ notify, prompt }) {
          assert.equal(await prompt({ type: "text", message: "Enterprise domain" }), "");
          notify({ type: "auth_url", url: "https://acme.example/sign-in" });
          const code = await prompt({ type: "manual_code", message: "Paste" });
          if (code !== "good") throw new Error("State mismatch");
          return { type: "oauth", access: "a1", refresh: "r1", expires: 0 };
        },
        refresh,
        toAuth: async (credential) => ({ apiKey: credential.access }),
      },
    },
    models: [{ id: "decide", type: "classifier", api: "acme-api", provider: "acme", baseUrl: "https://acme.example" }],
    classifiers: {
      "acme-api": {
        classify: async (model, context, options) => {
          seen.push({ context, apiKey: options.apiKey });
          return {
            stopReason: "stop",
            answers: { relevant: { type: "bool", probability: 0.9 } },
            usage: { input: 10, output: 1, cost: { total: 0.5 } },
          };
        },
      },
    },
  });
  return [{ provider, apiKey: true, login: "paste" }];
}

test("complete returns text and usage", async (t) => {
  const call = await start(t, { providers: fauxProviders(fauxAssistantMessage("  hello  ")) });
  const { status, body } = await call("POST", "/complete", completion);
  assert.equal(status, 200);
  assert.equal(body.text, "hello");
  assert.equal(body.model, "chat-1");
  assert.ok(body.usage.input_tokens > 0);
});

test("provider errors and empty answers become error JSON", async (t) => {
  const failed = (errorMessage) => fauxAssistantMessage("", { stopReason: "error", errorMessage });
  const call = await start(t, {
    providers: fauxProviders(failed("401: bad key"), failed("429 slow down"), failed("Connection error."), fauxAssistantMessage("")),
  });
  for (const [status, kind] of [[401, "auth"], [429, "rate_limited"], [503, "unavailable"], [502, "bad_response"]]) {
    const response = await call("POST", "/complete", completion);
    assert.deepEqual([response.status, response.body.error.kind], [status, kind]);
  }
});

test("classifier error format is recognised", () => {
  assert.equal(errorFromPi({ stopReason: "error", errorMessage: "System One API error (403): no" }).kind, "auth");
});

test("classify uses the request credential, and never refreshes it", async (t) => {
  const seen = [];
  const refresh = async () => assert.fail("a rotated token would be lost");
  const call = await start(t, { providers: loginProvider({ seen, refresh }) });
  const request = { provider: "acme", model: "decide", state: { title: "x" }, questions: { relevant: { type: "bool" } } };
  const { body } = await call("POST", "/classify", { ...request, credential: key("mine") });
  assert.equal(body.answers.relevant.probability, 0.9);
  assert.deepEqual(body.usage, { input_tokens: 10, output_tokens: 1, cost_usd: 0.5 });
  assert.deepEqual(seen[0].context, { state: request.state, questions: request.questions });
  const expired = { type: "oauth", access: "token", refresh: "r", expires: 1 };
  assert.equal((await call("POST", "/classify", { ...request, credential: expired })).status, 200);
  assert.deepEqual(seen.map((s) => s.apiKey), ["mine", "token"]);
});

test("no credential is not_configured, even with keys in the environment", async (t) => {
  process.env.OPENAI_API_KEY = "ambient";
  t.after(() => delete process.env.OPENAI_API_KEY);
  const call = await start(t);
  const request = { ...completion, provider: "openai", model: "gpt-6-luna", credential: undefined };
  assert.equal((await call("POST", "/complete", request)).body.error.kind, "not_configured");
  assert.equal((await call("POST", "/complete", { ...completion, provider: "nope" })).status, 400);
});

test("sign-in shows the link, takes the pasted code and hands the credential out once", async (t) => {
  const call = await start(t, { providers: loginProvider() });
  const begin = async () => (await call("POST", "/login/start", { provider: "acme", owner: "1", deviceId: "d" })).body;
  const first = await begin();
  assert.deepEqual([first.state, first.url], ["pending", "https://acme.example/sign-in"]);
  assert.equal((await call("POST", "/login/poll", { id: first.id, owner: "2" })).status, 404);

  const login = await begin();
  assert.equal((await call("POST", "/login/poll", { id: first.id, owner: "1" })).status, 404); // replaced
  assert.equal((await call("POST", "/login/poll", { id: login.id, owner: "1" })).body.state, "pending");
  const done = (await call("POST", "/login/poll", { id: login.id, owner: "1", value: " good " })).body;
  assert.equal(done.state, "done");
  assert.equal(done.credential.refresh, "r1");
  assert.equal((await call("POST", "/login/poll", { id: login.id, owner: "1" })).status, 404);

  const bad = await begin();
  const failed = (await call("POST", "/login/poll", { id: bad.id, owner: "1", value: "bad" })).body;
  assert.equal(failed.state, "error");
  assert.match(failed.message, /did not match/);
});

test("refresh keeps extra credential fields and tells dead sign-ins from outages", async (t) => {
  let result;
  const refresh = async () => {
    if (result instanceof Error) throw result;
    return result;
  };
  const call = await start(t, { providers: loginProvider({ refresh }) });
  const body = { provider: "acme", credential: { type: "oauth", access: "a", refresh: "r", expires: 1, plan: "pro" } };
  result = { type: "oauth", access: "a2", refresh: "r2", expires: 2 };
  assert.deepEqual((await call("POST", "/refresh", body)).body.credential, { ...result, plan: "pro" });
  result = new Error("token request failed (400): invalid_grant");
  assert.equal((await call("POST", "/refresh", body)).body.error.kind, "auth");
  result = new Error("fetch failed");
  assert.equal((await call("POST", "/refresh", body)).body.error.kind, "unavailable");
});

test("internal key, body limit and bad input are enforced", async (t) => {
  const call = await start(t, { env: { INTERNAL_API_KEY: "secret" } });
  const auth = { "x-internal-api-key": "secret" };
  assert.equal((await call("GET", "/health")).status, 403);
  assert.equal((await call("GET", "/health", undefined, auth)).status, 200);
  assert.equal((await call("POST", "/complete", "x".repeat(1024 * 1024 + 1), auth)).status, 413);
  assert.equal((await call("POST", "/complete", "nope", auth)).status, 400);
});

test("providers list models for the credential, and their defaults exist", async (t) => {
  const call = await start(t);
  const list = async (credentials) =>
    Object.fromEntries((await call("POST", "/providers", { credentials })).body.providers.map((p) => [p.id, p]));
  const all = await list({});
  for (const { provider, classifier, chat } of PROVIDERS) {
    assert.equal(all[provider.id].default_classifier, classifier ?? null);
    assert.equal(all[provider.id].default_chat, chat ?? null);
  }
  assert.equal(all.anthropic.login, null);
  assert.equal(all.openai.login_label, "Sign in with ChatGPT");
  const oauth = { type: "oauth", access: "x", refresh: "y", expires: 1 };
  const signedIn = await list({
    openai: oauth,
    "github-copilot": { ...oauth, availableModelIds: ["gpt-6-luna"], availableClassifierModelIds: [] },
  });
  assert.deepEqual(signedIn.openai.classifier, []); // ChatGPT plans have no decision models
  assert.ok(signedIn.openai.chat.length > 0);
  assert.deepEqual(signedIn["github-copilot"].chat, ["gpt-6-luna"]);
  assert.equal(signedIn["github-copilot"].default_classifier, null);
});

test("usage returns null on upstream failure", async (t) => {
  let header;
  const call = await start(t, {
    fetchImpl: async (url, { headers }) => {
      header = headers.authorization;
      return new Response("no", { status: 500 });
    },
  });
  assert.deepEqual((await call("POST", "/usage", { apiKey: "k" })).body, { usage: null });
  assert.equal(header, "Bearer k");
});
