import assert from "node:assert/strict";
import { test } from "node:test";
import { createModels, fauxAssistantMessage, fauxProvider } from "@earendil-works/pi-ai";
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

function fauxModels(...responses) {
  const faux = fauxProvider({ provider: "opencode-go", models: [{ id: "chat-1" }] });
  faux.setResponses(responses);
  const models = createModels();
  models.setProvider(faux.provider);
  return models;
}

const completion = { model: "chat-1", system: "s", prompt: "p", maxTokens: 50, apiKey: "k" };

test("complete returns text and usage", async (t) => {
  const call = await start(t, { models: fauxModels(fauxAssistantMessage("  hello  ")) });
  const { status, body } = await call("POST", "/complete", completion);
  assert.equal(status, 200);
  assert.equal(body.text, "hello");
  assert.equal(body.model, "chat-1");
  assert.ok(body.usage.input_tokens > 0);
});

test("provider errors and empty answers become error JSON", async (t) => {
  const failed = (errorMessage) => fauxAssistantMessage("", { stopReason: "error", errorMessage });
  const call = await start(t, {
    models: fauxModels(failed("401: bad key"), failed("429 slow down"), failed("Connection error."), fauxAssistantMessage("")),
  });
  for (const [status, kind] of [[401, "auth"], [429, "rate_limited"], [503, "unavailable"], [502, "bad_response"]]) {
    const response = await call("POST", "/complete", completion);
    assert.deepEqual([response.status, response.body.error.kind], [status, kind]);
  }
});

test("classifier error format is recognised", () => {
  assert.equal(errorFromPi({ stopReason: "error", errorMessage: "System One API error (403): no" }).kind, "auth");
});

test("classify passes questions and the request key through", async (t) => {
  let seen;
  const models = {
    getModelOfType: (type, provider, id) => ({ id }),
    classify: async (model, context, options) => {
      seen = { context, apiKey: options.apiKey };
      return {
        stopReason: "stop",
        answers: { relevant: { type: "bool", probability: 0.9 } },
        usage: { input: 10, output: 1, cost: { total: 0.5 } },
      };
    },
  };
  const call = await start(t, { models, env: { OPENCODE_API_KEY: "server" } });
  const request = { model: "jev", state: { title: "x" }, questions: { relevant: { type: "bool" } } };
  const { body } = await call("POST", "/classify", { ...request, apiKey: "mine" });
  assert.equal(seen.apiKey, "mine");
  assert.deepEqual(seen.context, { state: request.state, questions: request.questions });
  assert.equal(body.answers.relevant.probability, 0.9);
  assert.deepEqual(body.usage, { input_tokens: 10, output_tokens: 1, cost_usd: 0.5 });
  await call("POST", "/classify", request);
  assert.equal(seen.apiKey, "server");
});

test("missing or placeholder key is not_configured", async (t) => {
  const call = await start(t, { models: fauxModels(), env: { OPENCODE_API_KEY: "your-opencode-api-key-here" } });
  const { body } = await call("POST", "/complete", { ...completion, apiKey: undefined });
  assert.equal(body.error.kind, "not_configured");
});

test("internal key, body limit and bad input are enforced", async (t) => {
  const call = await start(t, { env: { INTERNAL_API_KEY: "secret" } });
  const auth = { "x-internal-api-key": "secret" };
  assert.equal((await call("GET", "/health")).status, 403);
  assert.equal((await call("GET", "/health", undefined, auth)).status, 200);
  assert.equal((await call("POST", "/complete", "x".repeat(1024 * 1024 + 1), auth)).status, 413);
  assert.equal((await call("POST", "/complete", "nope", auth)).status, 400);
});

test("models lists the default classifier and chat models", async (t) => {
  const call = await start(t);
  const { body } = await call("GET", "/models");
  assert.ok(body.classifier.includes("jev-1.16"));
  assert.ok(body.chat.includes("deepseek-v4.1-flash"));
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
