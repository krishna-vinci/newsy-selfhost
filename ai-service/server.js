import { timingSafeEqual, createHash } from "node:crypto";
import { createServer } from "node:http";
import { pathToFileURL } from "node:url";
import { createModels, getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import { opencodeGoProvider } from "@earendil-works/pi-ai/providers/opencode-go";

const PROVIDER = "opencode-go";
const USAGE_URL = "https://opencode.ai/inference/go/v1/usage";
const MAX_BODY_BYTES = 1024 * 1024;
const PLACEHOLDER_KEY = "your-opencode-api-key-here";
// Models that cannot switch thinking off spend part of max_tokens on it.
const THINKING_HEADROOM_TOKENS = 1024;
const ERROR_STATUS = {
  auth: 401,
  rate_limited: 429,
  unavailable: 503,
  bad_response: 502,
  not_configured: 503,
};

class ServiceError extends Error {
  constructor(kind, message, status = ERROR_STATUS[kind]) {
    super(message);
    this.kind = kind;
    this.status = status;
  }
}

// Pi reports failures as text only; the HTTP status, when there is one, leads the message.
export function errorFromPi(result) {
  if (result.stopReason === "aborted") return new ServiceError("unavailable", "AI request timed out");
  const match = /^(?:[^:\n]*\((\d{3})\)|(\d{3})\b)/.exec(result.errorMessage ?? "");
  const status = match ? Number(match[1] ?? match[2]) : null;
  if (status === 401 || status === 403) return new ServiceError("auth", "AI provider rejected the API key");
  if (status === 429) return new ServiceError("rate_limited", "AI provider rate limit reached");
  if (status === null && /returned an? (invalid|unexpected)/i.test(result.errorMessage ?? "")) {
    return new ServiceError("bad_response", "AI provider returned an invalid response");
  }
  return new ServiceError("unavailable", "AI provider request failed");
}

const digest = (value) => createHash("sha256").update(value).digest();

function usageOf(usage) {
  return {
    input_tokens: (usage?.input ?? 0) + (usage?.cacheRead ?? 0) + (usage?.cacheWrite ?? 0),
    output_tokens: usage?.output ?? 0,
    cost_usd: usage?.cost?.total ?? 0,
  };
}

async function readJson(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    // Keep draining so the client can still read the response.
    if (size <= MAX_BODY_BYTES) chunks.push(chunk);
  }
  if (size > MAX_BODY_BYTES) throw new ServiceError("bad_response", "Request body too large", 413);
  try {
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
    if (body && typeof body === "object" && !Array.isArray(body)) return body;
  } catch {
    // fall through
  }
  throw new ServiceError("bad_response", "Request body must be a JSON object", 400);
}

export function createService({
  models = defaultModels(),
  env = process.env,
  fetchImpl = fetch,
  classifyTimeoutMs = 20_000,
  completeTimeoutMs = 90_000,
} = {}) {
  const resolveKey = (body) => {
    const key = body.apiKey || env.OPENCODE_API_KEY;
    return key && key !== PLACEHOLDER_KEY ? key : null;
  };
  const requireKey = (body) => {
    const key = resolveKey(body);
    if (!key) throw new ServiceError("not_configured", "No OpenCode API key configured");
    return key;
  };
  const requireModel = (type, id) => {
    const model = models.getModelOfType(type, PROVIDER, id);
    if (!model) throw new ServiceError("not_configured", `Unknown ${type} model`, 400);
    return model;
  };
  const requireFields = (body, fields) => {
    for (const [name, ok] of Object.entries(fields)) {
      if (!ok(body[name])) throw new ServiceError("bad_response", `Invalid field: ${name}`, 400);
    }
  };
  const isText = (value) => typeof value === "string" && value.length > 0;
  const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

  const routes = {
    "GET /health": async () => ({ status: "ok" }),

    "GET /models": async () => ({
      classifier: models.getModelsOfType("classifier", PROVIDER).map((m) => m.id),
      chat: models.getModelsOfType("chat", PROVIDER).map((m) => m.id),
    }),

    "POST /classify": async (req) => {
      const body = await readJson(req);
      requireFields(body, { model: isText, state: isObject, questions: isObject });
      const model = requireModel("classifier", body.model);
      const result = await models.classify(
        model,
        { state: body.state, questions: body.questions },
        { apiKey: requireKey(body), signal: AbortSignal.timeout(classifyTimeoutMs) },
      );
      if (result.stopReason !== "stop") throw errorFromPi(result);
      return { answers: result.answers, usage: usageOf(result.usage), model: model.id };
    },

    "POST /complete": async (req) => {
      const body = await readJson(req);
      requireFields(body, {
        model: isText,
        system: (v) => typeof v === "string",
        prompt: isText,
        maxTokens: (v) => Number.isInteger(v) && v > 0,
      });
      const model = requireModel("chat", body.model);
      const [lowest] = model.reasoning ? getSupportedThinkingLevels(model) : ["off"];
      const thinks = lowest !== "off";
      const result = await models.completeSimple(
        model,
        {
          systemPrompt: body.system,
          messages: [{ role: "user", content: body.prompt, timestamp: Date.now() }],
        },
        {
          apiKey: requireKey(body),
          signal: AbortSignal.timeout(completeTimeoutMs),
          maxTokens: body.maxTokens + (thinks ? THINKING_HEADROOM_TOKENS : 0),
          ...(thinks && { reasoning: lowest }),
        },
      );
      if (result.stopReason === "error" || result.stopReason === "aborted") throw errorFromPi(result);
      const text = result.content
        .filter((block) => block.type === "text")
        .map((block) => block.text)
        .join("")
        .trim();
      if (!text) throw new ServiceError("bad_response", "AI provider returned no text");
      return { text, usage: usageOf(result.usage), model: model.id };
    },

    "POST /usage": async (req) => {
      const key = resolveKey(await readJson(req));
      if (!key) return { usage: null };
      try {
        const response = await fetchImpl(USAGE_URL, {
          headers: { authorization: `Bearer ${key}` },
          signal: AbortSignal.timeout(classifyTimeoutMs),
        });
        return { usage: response.ok ? await response.json() : null };
      } catch {
        return { usage: null };
      }
    },
  };

  return createServer(async (req, res) => {
    const send = (status, payload) => {
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(payload));
    };
    const route = `${req.method} ${req.url.split("?")[0]}`;
    try {
      const expected = env.INTERNAL_API_KEY;
      if (expected && !timingSafeEqual(digest(expected), digest(String(req.headers["x-internal-api-key"] ?? "")))) {
        // Not "auth": that kind means the provider key is bad.
        throw new ServiceError("unavailable", "Invalid internal API key", 403);
      }
      if (!Object.hasOwn(routes, route)) throw new ServiceError("bad_response", "Not found", 404);
      send(200, await routes[route](req));
    } catch (error) {
      const known = error instanceof ServiceError;
      const kind = known ? error.kind : "unavailable";
      // Only the route and error class: messages may echo keys or article text.
      console.error(`${route} failed: ${kind} (${known ? error.status : error?.name})`);
      send(known ? error.status : 500, {
        error: { kind, message: known ? error.message : "Internal error" },
      });
    }
  });
}

function defaultModels() {
  const models = createModels();
  models.setProvider(opencodeGoProvider());
  return models;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const port = Number(process.env.AI_SERVICE_PORT || 3470);
  createService().listen(port, "127.0.0.1", () => console.log(`AI service listening on 127.0.0.1:${port}`));
}
