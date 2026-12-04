import { TextDecoder } from "react-native-nitro-text-decoder"

// The LangGraph SDK's SSE decoder turns each event's bytes into text with the
// global `TextDecoder`; nitro's decodes natively.
globalThis.TextDecoder = TextDecoder as typeof globalThis.TextDecoder
