import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { APPOINTMENTS, KNOWLEDGE } from "../demo-data";
import { DEFAULT_PERSONA } from "../simulator";
import { SimulatorBrain } from "./brains";
import { VoiceSession } from "./engine";
import { ProviderError, type Clock, type SessionEvent, type SttHandlers } from "./types";

// Locale labels identify scripted utterance cohorts only: these are not STT,
// pronunciation, timezone, provider or physical audio acceptance checks.
const cases = [
  { locale: "en-GB", ask: "What time do you close on Saturday?", interrupt: "Sorry actually where are you?" },
  { locale: "en-IN", ask: "Could you tell me your opening hours on Saturday please?", interrupt: "One moment please where are you located?" },
] as const;
const clock: Clock = {
  now: () => Date.now(),
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (timer) => clearTimeout(timer as ReturnType<typeof setTimeout>),
};
const step = (ms: number) => vi.advanceTimersByTimeAsync(ms);
let network: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  network = vi.fn(() => { throw new Error("Network is forbidden in synthetic voice tests"); });
  vi.stubGlobal("fetch", network);
});
afterEach(() => {
  try { expect(network).not.toHaveBeenCalled(); }
  finally {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});

function harness() {
  let handlers: SttHandlers | undefined;
  const chunks: string[] = [];
  const events: SessionEvent[] = [];
  let finish: (() => void) | undefined;
  const cancel = vi.fn(() => finish?.());
  const session = new VoiceSession({
    clock,
    stt: {
      name: "fixture-only STT", costPerMinGbp: 0,
      start: (h) => { handlers = h; },
      stop: () => { handlers = undefined; },
    },
    brain: new SimulatorBrain(() => ({ persona: DEFAULT_PERSONA, knowledge: KNOWLEDGE, appointments: APPOINTMENTS })),
    tts: {
      name: "timing double: no audio", costPerMinGbp: 0,
      speak: (text, signal, onStart) => new Promise<void>((resolve) => {
        const started = setTimeout(() => { chunks.push(text); onStart(); }, 20);
        const ended = setTimeout(() => complete(), 300);
        const complete = () => {
          clearTimeout(started);
          clearTimeout(ended);
          signal.removeEventListener("abort", complete);
          if (finish === complete) finish = undefined;
          resolve();
        };
        finish = complete;
        signal.addEventListener("abort", complete, { once: true });
      }),
      cancel,
    },
  });
  session.on((event) => events.push(event));
  return { session, chunks, events, cancel, handlers: () => {
    if (!handlers) throw new Error("Synthetic recognizer not listening");
    return handlers;
  } };
}

describe.each(cases)("$locale synthetic browser voice adapter", ({ ask, interrupt }) => {
  it("handles an hours enquiry, suppresses echo, and interrupts on caller speech without booking", async () => {
    const h = harness();
    h.session.start();
    await step(2_000);
    expect(h.session.phase).toBe("listening");
    h.session.vad({ type: "speech_start", atMs: Date.now() });
    await step(300);
    h.session.vad({ type: "speech_end", atMs: Date.now(), durationMs: 300 });
    await step(80);
    h.handlers().onFinal(ask);
    await step(330); // the simulator may stream a brief filler before the actual answer
    expect(h.session.phase).toBe("speaking");
    const reply = h.chunks.at(-1);
    expect(reply).toMatch(/Saturday/i);
    h.handlers().onPartial(reply!);
    expect(h.session.phase).toBe("speaking");
    h.handlers().onPartial(interrupt);
    expect(h.session.phase).toBe("user_speaking");
    expect(h.cancel).toHaveBeenCalled();
    expect(h.events).toContainEqual({ type: "turn", metrics: expect.objectContaining({
      input: "voice", sttMs: 80, ttsFirstMs: 20, interrupted: true,
    }) });
    h.handlers().onFinal(interrupt);
    await step(2_000);
    expect(h.session.phase).toBe("listening");
    expect(h.events.filter((e) => e.type === "tool" && e.name === "create_booking")).toHaveLength(0);
  });

  it("switches to typed input when speech recognition is unavailable", async () => {
    const h = harness();
    h.session.start();
    await step(2_000);
    h.handlers().onError(new ProviderError("stt", "fixture permission denied", false));
    expect(h.events).toContainEqual(expect.objectContaining({ type: "providers", typedOnly: true }));
    h.session.typed(ask);
    await step(2_000);
    expect(h.chunks.join(" ")).toMatch(/Saturday/i);
    expect(h.events).toContainEqual({ type: "turn", metrics: expect.objectContaining({ input: "typed", interrupted: false }) });
  });
});
