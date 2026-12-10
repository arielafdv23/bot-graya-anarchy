const MODEL_DEFAULT = "@cf/zai-org/glm-4.7-flash";
const GATEWAY_VERSION = "2026-12-04.1";
const MAX_BODY_BYTES = 96 * 1024;
const MAX_MESSAGES = 24;
const MAX_MESSAGE_CHARS = MAX_BODY_BYTES;
const encoder = new TextEncoder();

function json(data, status = 200) {
  return Response.json(data, {
    status,
    headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" },
  });
}

function constantTimeEqual(left, right) {
  const a = encoder.encode(String(left ?? ""));
  const b = encoder.encode(String(right ?? ""));
  let difference = a.length ^ b.length;
  const length = Math.max(a.length, b.length);
  for (let index = 0; index < length; index += 1) {
    difference |= (a[index] ?? 0) ^ (b[index] ?? 0);
  }
  return difference === 0;
}

function isAuthorized(request, env) {
  const expected = String(env.STELLA_GATEWAY_TOKEN ?? "");
  const authorization = String(request.headers.get("Authorization") ?? "");
  if (!expected || !authorization.startsWith("Bearer ")) return false;
  return constantTimeEqual(authorization.slice(7).trim(), expected);
}

function normalizeMessages(value) {
  if (!Array.isArray(value)) return { error: "invalid_messages_array" };
  if (value.length < 1 || value.length > MAX_MESSAGES) {
    return { error: "invalid_message_count" };
  }
  const messages = [];
  for (const item of value) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      return { error: "invalid_message_entry" };
    }
    const role = String(item.role ?? "");
    if (!["system", "user", "assistant"].includes(role)) {
      return { error: "invalid_message_role" };
    }
    if (typeof item.content !== "string") {
      return { error: "invalid_message_content" };
    }
    const content = item.content;
    if (!content.trim()) return { error: "empty_message_content" };
    if (content.length > MAX_MESSAGE_CHARS) {
      return { error: "message_too_large" };
    }
    messages.push({ role, content });
  }
  if (!messages.some((item) => item.role === "user")) {
    return { error: "missing_user_message" };
  }
  return { messages };
}

const TEXT_CANDIDATE_KEYS = [
  "response", "output_text", "text", "result", "content", "generated_text",
];
const NESTED_TEXT_KEYS = [
  "choices", "message", "output", "data", "results", "candidates", "parts", "delta",
];

function extractText(result, depth = 0, seen = new Set()) {
  if (typeof result === "string") return result.trim() ? result : "";
  if (!result || typeof result !== "object" || depth > 8) return "";
  if (seen.has(result)) return "";
  seen.add(result);

  if (Array.isArray(result)) {
    return result
      .map((item) => extractText(item, depth + 1, seen))
      .filter((item) => typeof item === "string" && item.trim())
      .join("");
  }

  // Probe supported fields independently. An empty "response" must not mask
  // populated choices/output fields from a compatible Workers AI wrapper.
  for (const key of TEXT_CANDIDATE_KEYS) {
    if (!(key in result)) continue;
    const text = extractText(result[key], depth + 1, seen);
    if (text.trim()) return text;
  }
  for (const key of NESTED_TEXT_KEYS) {
    if (!(key in result)) continue;
    const text = extractText(result[key], depth + 1, seen);
    if (text.trim()) return text;
  }
  return "";
}

function responseShape(value) {
  if (!value || typeof value !== "object") {
    return { response_type: typeof value, response_keys: [] };
  }
  return {
    response_type: Array.isArray(value) ? "array" : "object",
    response_keys: Object.keys(value).slice(0, 24),
  };
}

function boundedInteger(value, fallback, minimum, maximum) {
  const parsed = Number(value);
  return Number.isFinite(parsed)
    ? Math.max(minimum, Math.min(maximum, Math.trunc(parsed)))
    : fallback;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return json({
        status: "ok",
        service: "stella-cloudflare-ai-gateway",
        gateway_version: GATEWAY_VERSION,
        ai_binding_configured: Boolean(env.AI && typeof env.AI.run === "function"),
        gateway_auth_configured: Boolean(env.STELLA_GATEWAY_TOKEN),
      });
    }
    if (url.pathname !== "/internal/infer") return json({ error: "not_found" }, 404);
    if (request.method !== "POST") return json({ error: "method_not_allowed" }, 405);
    if (!env.STELLA_GATEWAY_TOKEN) return json({ error: "gateway_not_configured" }, 503);
    if (!isAuthorized(request, env)) return json({ error: "unauthorized" }, 401);
    if (!env.AI || typeof env.AI.run !== "function") {
      return json({ error: "workers_ai_binding_missing" }, 503);
    }

    const declaredLength = Number(request.headers.get("content-length") || 0);
    if (declaredLength > MAX_BODY_BYTES) return json({ error: "payload_too_large" }, 413);
    let payload;
    try {
      const rawBody = await request.arrayBuffer();
      if (rawBody.byteLength > MAX_BODY_BYTES) return json({ error: "payload_too_large" }, 413);
      payload = JSON.parse(new TextDecoder().decode(rawBody));
    } catch {
      return json({ error: "invalid_json" }, 400);
    }

    const normalized = normalizeMessages(payload?.messages);
    if (!normalized.messages) return json({ error: normalized.error }, 400);
    const { messages } = normalized;
    const model = String(env.AI_MODEL || MODEL_DEFAULT).slice(0, 120);
    const maxCompletionTokens = boundedInteger(
      payload.max_completion_tokens ?? payload.max_tokens,
      900,
      128,
      2048,
    );
    const temperature = Number.isFinite(Number(payload.temperature))
      ? Math.max(0, Math.min(2, Number(payload.temperature)))
      : 0.6;

    try {
      const result = await env.AI.run(model, {
        messages,
        max_completion_tokens: maxCompletionTokens,
        temperature,
        response_format: { type: "json_object" },
      });
      const content = extractText(result).trim();
      if (!content) {
        console.warn("[stella-gateway] model response contained no extractable text", {
          model,
          ...responseShape(result),
        });
        return json({ error: "empty_model_response" }, 502);
      }
      return json({
        id: crypto.randomUUID(),
        object: "chat.completion",
        model,
        choices: [{
          index: 0,
          message: { role: "assistant", content },
          finish_reason: "stop",
        }],
        usage: result && typeof result === "object" && result.usage
          ? result.usage
          : {},
      });
    } catch (error) {
      console.error("[stella-gateway] inference failed:", error?.name ?? "unknown_error");
      return json({ error: "workers_ai_inference_failed" }, 502);
    }
  },
};
