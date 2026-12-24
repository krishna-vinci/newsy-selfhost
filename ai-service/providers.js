import { anthropicProvider } from "@earendil-works/pi-ai/providers/anthropic";
import { deepseekProvider } from "@earendil-works/pi-ai/providers/deepseek";
import { githubCopilotProvider } from "@earendil-works/pi-ai/providers/github-copilot";
import { googleProvider } from "@earendil-works/pi-ai/providers/google";
import { groqProvider } from "@earendil-works/pi-ai/providers/groq";
import { mistralProvider } from "@earendil-works/pi-ai/providers/mistral";
import { openaiProvider } from "@earendil-works/pi-ai/providers/openai";
import { opencodeGoProvider } from "@earendil-works/pi-ai/providers/opencode-go";
import { opencodeProvider } from "@earendil-works/pi-ai/providers/opencode";
import { openrouterProvider } from "@earendil-works/pi-ai/providers/openrouter";
import { typesafeProvider } from "@earendil-works/pi-ai/providers/typesafe";
import { vercelAIGatewayProvider } from "@earendil-works/pi-ai/providers/vercel-ai-gateway";
import { xaiProvider } from "@earendil-works/pi-ai/providers/xai";

// `login` says how the sign-in ends: "device" shows a code to type at the
// provider, "paste" needs the address the browser ends on, because it points at
// this server's loopback. `classifier` and `chat` are the models picked on connect.
export const PROVIDERS = [
  { provider: opencodeGoProvider(), apiKey: true, classifier: "jev-1.16", chat: "deepseek-v4.1-flash" },
  { provider: openaiProvider(), apiKey: true, login: "paste", classifier: "gpt-6-luna", chat: "gpt-6-luna" },
  { provider: githubCopilotProvider(), login: "device", classifier: "gpt-6-luna-decisions", chat: "gpt-6-luna" },
  {
    provider: openrouterProvider(),
    apiKey: true,
    login: "paste",
    classifier: "typesafe/jev-1.16",
    chat: "~deepseek/deepseek-flash-latest",
  },
  { provider: xaiProvider(), apiKey: true, login: "device", chat: "grok-4.7" },
  // API key only: Anthropic does not allow Claude subscription logins in other apps.
  { provider: anthropicProvider(), apiKey: true, chat: "claude-haiku-5-5" },
  { provider: googleProvider(), apiKey: true, chat: "gemini-flash-lite-latest" },
  { provider: typesafeProvider(), apiKey: true, classifier: "jev-latest" },
  { provider: opencodeProvider(), apiKey: true, classifier: "jev-1.16", chat: "deepseek-v4.1-flash" },
  { provider: vercelAIGatewayProvider(), apiKey: true, classifier: "typesafe-ai/jev-1.16.0", chat: "alibaba/qwen3.8-flash" },
  { provider: deepseekProvider(), apiKey: true, chat: "deepseek-flash" },
  { provider: mistralProvider(), apiKey: true, chat: "mistral-small-latest" },
  { provider: groqProvider(), apiKey: true, chat: "openai/gpt-oss-120b" },
];
