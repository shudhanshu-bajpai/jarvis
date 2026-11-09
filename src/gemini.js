const GEMINI_ENDPOINT =
  "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent";
const MAX_MESSAGES = 20;
const MAX_MESSAGE_LENGTH = 4000;

export class GeminiError extends Error {
  constructor(message, status = 500) {
    super(message);
    this.name = "GeminiError";
    this.status = status;
  }
}

export async function generateReply(messages, apiKey, fetchImpl = fetch) {
  if (!apiKey) {
    throw new GeminiError("Gemini is not configured. Add GEMINI_API_KEY to .env.", 503);
  }
  if (
    !Array.isArray(messages) ||
    messages.length === 0 ||
    messages.length > MAX_MESSAGES ||
    messages.at(-1)?.role !== "user" ||
    messages.some(
      (message, index) =>
        !message ||
        message.role !== (index % 2 === 0 ? "user" : "model") ||
        typeof message.text !== "string" ||
        !message.text.trim() ||
        message.text.length > MAX_MESSAGE_LENGTH
    )
  ) {
    throw new GeminiError("Chat history is invalid or too long.", 400);
  }

  const contents = messages.map(({ role, text }) => ({
    role,
    parts: [{ text: text.trim() }],
  }));
  const response = await fetchImpl(GEMINI_ENDPOINT, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-goog-api-key": apiKey,
    },
    body: JSON.stringify({
      systemInstruction: {
        parts: [{
          text: "You are Jarvis, a helpful personal assistant. Answer clearly and concisely. " +
            "Do not claim to access or change the user's Gmail or Google Drive; those actions " +
            "are available through Jarvis's separate controls.",
        }],
      },
      contents,
      generationConfig: { maxOutputTokens: 2048 },
    }),
  });

  if (!response.ok) {
    if (response.status === 401 || response.status === 403) {
      throw new GeminiError("Gemini rejected the API key. Check GEMINI_API_KEY in .env.", 502);
    }
    if (response.status === 429) {
      throw new GeminiError("Gemini is rate limited right now. Please try again shortly.", 429);
    }
    throw new GeminiError("Gemini could not complete the request. Please try again.", 502);
  }

  const data = await response.json();
  const reply = data.candidates?.[0]?.content?.parts
    ?.map((part) => part.text || "")
    .join("")
    .trim();
  if (!reply) {
    throw new GeminiError("Gemini returned an empty response. Try rephrasing your message.", 502);
  }
  return reply;
}
