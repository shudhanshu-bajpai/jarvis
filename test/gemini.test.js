import test from "node:test";
import assert from "node:assert/strict";
import { generateReply, GeminiError } from "../src/gemini.js";

test("sends conversation to Gemini using the server-side API key", async () => {
  let request;
  const reply = await generateReply(
    [{ role: "user", text: "Hello" }],
    "test-key",
    async (url, options) => {
      request = { url, options };
      return {
        ok: true,
        json: async () => ({
          candidates: [{ content: { parts: [{ text: "Hi there." }] } }],
        }),
      };
    }
  );

  assert.equal(reply, "Hi there.");
  assert.match(request.url, /gemini-2\.5-flash:generateContent$/);
  assert.equal(request.options.headers["x-goog-api-key"], "test-key");
  assert.deepEqual(JSON.parse(request.options.body).contents, [
    { role: "user", parts: [{ text: "Hello" }] },
  ]);
});

test("rejects missing keys and invalid conversation history", async () => {
  await assert.rejects(generateReply([{ role: "user", text: "Hi" }], ""), {
    name: "GeminiError",
    status: 503,
  });
  await assert.rejects(generateReply([{ role: "model", text: "Hi" }], "test-key"), {
    name: "GeminiError",
    status: 400,
  });
});

test("reports invalid API keys and rate limits without exposing upstream details", async () => {
  for (const [upstreamStatus, expectedStatus, expectedMessage] of [
    [403, 502, /rejected the API key/],
    [429, 429, /rate limited/],
  ]) {
    await assert.rejects(
      generateReply([{ role: "user", text: "Hi" }], "test-key", async () => ({
        ok: false,
        status: upstreamStatus,
      })),
      (error) =>
        error instanceof GeminiError &&
        error.status === expectedStatus &&
        expectedMessage.test(error.message)
    );
  }
});
