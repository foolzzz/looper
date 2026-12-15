// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  VoiceDictationButton,
  isSpeechRecognitionSupported,
  type SpeechRecognitionErrorEventLike,
  type SpeechRecognitionEventLike,
  type SpeechRecognitionInstanceLike,
} from "@/components/voice-dictation-button";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

class MockSpeechRecognition implements SpeechRecognitionInstanceLike {
  static instances: MockSpeechRecognition[] = [];
  lang = "";
  continuous = false;
  interimResults = true;
  onstart: (() => void) | null = null;
  onend: (() => void) | null = null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null = null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null = null;
  started = false;
  stopped = false;
  aborted = false;

  constructor() {
    MockSpeechRecognition.instances.push(this);
  }

  start(): void {
    this.started = true;
    this.onstart?.();
  }

  stop(): void {
    this.stopped = true;
    this.onend?.();
  }

  abort(): void {
    this.aborted = true;
  }

  emitResult(transcript: string, isFinal: boolean): void {
    this.onresult?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: {
          isFinal,
          length: 1,
          0: { transcript },
        },
      },
    });
  }

  emitError(error: string): void {
    this.onerror?.({ error });
  }
}

describe("VoiceDictationButton", () => {
  let container: HTMLDivElement;
  let root: Root;
  const win = window as unknown as {
    SpeechRecognition?: unknown;
    webkitSpeechRecognition?: unknown;
  };

  beforeEach(() => {
    MockSpeechRecognition.instances = [];
    delete win.SpeechRecognition;
    delete win.webkitSpeechRecognition;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    delete win.SpeechRecognition;
    delete win.webkitSpeechRecognition;
  });

  it("renders gracefully disabled or hidden when Web Speech API is unavailable", () => {
    expect(isSpeechRecognitionSupported()).toBe(false);

    act(() => root.render(<VoiceDictationButton onTranscript={vi.fn()} />));
    const btn = container.querySelector("button") as HTMLButtonElement;
    expect(btn).not.toBeNull();
    expect(btn.disabled).toBe(true);
    expect(btn.getAttribute("data-supported")).toBe("false");
    expect(btn.getAttribute("aria-label")).toContain("unavailable");

    act(() => root.render(<VoiceDictationButton onTranscript={vi.fn()} fallback="hidden" />));
    expect(container.querySelector("button")).toBeNull();
  });

  it("starts, emits interim and final transcripts, toggles off, and aborts on unmount", () => {
    win.SpeechRecognition = MockSpeechRecognition;
    expect(isSpeechRecognitionSupported()).toBe(true);
    const onTranscript = vi.fn();

    act(() => root.render(<VoiceDictationButton onTranscript={onTranscript} lang="en-US" />));
    const btn = container.querySelector("button") as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    expect(btn.getAttribute("aria-pressed")).toBe("false");

    // Click to start dictation.
    act(() => btn.click());
    expect(MockSpeechRecognition.instances).toHaveLength(1);
    const rec = MockSpeechRecognition.instances[0];
    expect(rec.started).toBe(true);
    expect(rec.lang).toBe("en-US");
    expect(btn.getAttribute("aria-pressed")).toBe("true");
    expect(btn.getAttribute("data-listening")).toBe("true");

    // Emit interim and final results.
    act(() => rec.emitResult("check the", false));
    expect(onTranscript).toHaveBeenLastCalledWith("check the", { isFinal: false });
    act(() => rec.emitResult("check the failing test", true));
    expect(onTranscript).toHaveBeenLastCalledWith("check the failing test", { isFinal: true });

    // Click again to stop dictation.
    act(() => btn.click());
    expect(rec.stopped).toBe(true);
    expect(btn.getAttribute("aria-pressed")).toBe("false");

    // Start again and verify unmount calls abort() to prevent mic leaks.
    act(() => btn.click());
    const rec2 = MockSpeechRecognition.instances[1];
    act(() => root.unmount());
    expect(rec2.aborted).toBe(true);
  });

  it("supports webkitSpeechRecognition fallback and reports errors cleanly", () => {
    win.webkitSpeechRecognition = MockSpeechRecognition;
    expect(isSpeechRecognitionSupported()).toBe(true);
    const onError = vi.fn();

    act(() => root.render(<VoiceDictationButton onTranscript={vi.fn()} onError={onError} />));
    const btn = container.querySelector("button") as HTMLButtonElement;
    act(() => btn.click());
    const rec = MockSpeechRecognition.instances[0];

    act(() => rec.emitError("not-allowed"));
    expect(onError).toHaveBeenCalledWith("not-allowed", "Microphone permission denied");
    expect(btn.getAttribute("data-listening")).toBe("false");
    expect(btn.getAttribute("title")).toContain("Microphone permission denied");
  });
});
