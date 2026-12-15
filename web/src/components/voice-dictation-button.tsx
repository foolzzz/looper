import { useEffect, useRef, useState } from "react";
import { Mic, MicOff } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export interface SpeechRecognitionAlternativeLike {
  readonly transcript: string;
  readonly confidence?: number;
}

export interface SpeechRecognitionResultLike {
  readonly isFinal: boolean;
  readonly length: number;
  readonly [index: number]: SpeechRecognitionAlternativeLike | undefined;
}

export interface SpeechRecognitionEventLike {
  readonly resultIndex: number;
  readonly results: ArrayLike<SpeechRecognitionResultLike>;
}

export interface SpeechRecognitionErrorEventLike {
  readonly error: string;
  readonly message?: string;
}

export interface SpeechRecognitionInstanceLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onstart: (() => void) | null;
  onend: (() => void) | null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
}

export type SpeechRecognitionConstructorLike = new () => SpeechRecognitionInstanceLike;

interface SpeechWindow extends Window {
  SpeechRecognition?: SpeechRecognitionConstructorLike;
  webkitSpeechRecognition?: SpeechRecognitionConstructorLike;
}

export function getSpeechRecognitionConstructor(
  win: Window | undefined = typeof window !== "undefined" ? window : undefined,
): SpeechRecognitionConstructorLike | null {
  if (!win) return null;
  const candidate = win as SpeechWindow;
  if (typeof candidate.SpeechRecognition === "function") {
    return candidate.SpeechRecognition;
  }
  if (typeof candidate.webkitSpeechRecognition === "function") {
    return candidate.webkitSpeechRecognition;
  }
  return null;
}

export function isSpeechRecognitionSupported(
  win: Window | undefined = typeof window !== "undefined" ? window : undefined,
): boolean {
  return getSpeechRecognitionConstructor(win) !== null;
}

function errorMessageForCode(code: string): string {
  switch (code) {
    case "not-allowed":
    case "service-not-allowed":
      return "Microphone permission denied";
    case "audio-capture":
      return "No microphone available";
    case "no-speech":
      return "No speech detected";
    case "network":
      return "Speech recognition network error";
    default:
      return code ? `Voice dictation error: ${code}` : "Voice dictation stopped";
  }
}

export interface VoiceDictationButtonProps {
  /** Called with recognized text; ``isFinal`` indicates committed vs. interim hypothesis. */
  onTranscript: (text: string, meta: { isFinal: boolean }) => void;
  /** Optional BCP-47 language tag (defaults to browser language when omitted). */
  lang?: string;
  /** Keep listening across pauses until toggled off. Defaults to ``false``. */
  continuous?: boolean;
  /** Deliver interim transcripts while speaking. Defaults to ``true``. */
  interimResults?: boolean;
  /** Disable interaction regardless of browser support. */
  disabled?: boolean;
  /** How to render when the browser lacks Web Speech API support. Defaults to ``"disabled"``. */
  fallback?: "disabled" | "hidden";
  /** Optional callback when speech recognition reports an error. */
  onError?: (errorCode: string, message: string) => void;
  className?: string;
}

export function VoiceDictationButton({
  onTranscript,
  lang,
  continuous = false,
  interimResults = true,
  disabled = false,
  fallback = "disabled",
  onError,
  className,
}: VoiceDictationButtonProps) {
  const recognitionRef = useRef<SpeechRecognitionInstanceLike | null>(null);
  const onTranscriptRef = useRef(onTranscript);
  const onErrorRef = useRef(onError);
  const [listening, setListening] = useState(false);
  const [statusError, setStatusError] = useState("");

  onTranscriptRef.current = onTranscript;
  onErrorRef.current = onError;

  const ctor = getSpeechRecognitionConstructor();
  const supported = ctor !== null;

  useEffect(() => {
    return () => {
      const active = recognitionRef.current;
      recognitionRef.current = null;
      if (active) {
        active.onstart = null;
        active.onend = null;
        active.onresult = null;
        active.onerror = null;
        try {
          active.abort();
        } catch {
          // Ignore teardown errors if recognition already stopped.
        }
      }
    };
  }, []);

  if (!supported && fallback === "hidden") {
    return null;
  }

  const stopListening = () => {
    const active = recognitionRef.current;
    if (!active) {
      setListening(false);
      return;
    }
    try {
      active.stop();
    } catch {
      recognitionRef.current = null;
      setListening(false);
    }
  };

  const startListening = () => {
    const Recognition = getSpeechRecognitionConstructor();
    if (!Recognition) return;
    setStatusError("");
    const recognition = new Recognition();
    recognition.continuous = continuous;
    recognition.interimResults = interimResults;
    if (lang) {
      recognition.lang = lang;
    }

    recognition.onstart = () => {
      setListening(true);
    };

    recognition.onresult = (event) => {
      let finalChunk = "";
      let interimChunk = "";
      const startIndex = Math.max(0, event.resultIndex ?? 0);
      for (let i = startIndex; i < event.results.length; i += 1) {
        const result = event.results[i];
        const transcript = result?.[0]?.transcript ?? "";
        if (!transcript) continue;
        if (result.isFinal) {
          finalChunk += transcript;
        } else {
          interimChunk += transcript;
        }
      }
      if (finalChunk) {
        onTranscriptRef.current(finalChunk, { isFinal: true });
      } else if (interimChunk) {
        onTranscriptRef.current(interimChunk, { isFinal: false });
      }
    };

    recognition.onerror = (event) => {
      const code = event?.error || "unknown";
      const msg = errorMessageForCode(code);
      setStatusError(msg);
      setListening(false);
      recognitionRef.current = null;
      onErrorRef.current?.(code, msg);
    };

    recognition.onend = () => {
      if (recognitionRef.current === recognition) {
        recognitionRef.current = null;
      }
      setListening(false);
    };

    recognitionRef.current = recognition;
    try {
      recognition.start();
      setListening(true);
    } catch {
      recognitionRef.current = null;
      setListening(false);
      const msg = "Unable to start voice dictation";
      setStatusError(msg);
      onErrorRef.current?.("start-failed", msg);
    }
  };

  const handleToggle = () => {
    if (!supported || disabled) return;
    if (listening) {
      stopListening();
    } else {
      startListening();
    }
  };

  const unavailableTitle = "Voice dictation unavailable in this browser";
  const label = !supported
    ? unavailableTitle
    : listening
      ? "Stop voice dictation"
      : "Start voice dictation";

  return (
    <Button
      type="button"
      variant={listening ? "destructive" : "ghost"}
      size="icon"
      disabled={!supported || disabled}
      aria-label={label}
      aria-pressed={supported ? listening : undefined}
      data-listening={listening ? "true" : "false"}
      data-supported={supported ? "true" : "false"}
      title={statusError ? `${label} (${statusError})` : label}
      onClick={handleToggle}
      className={cn(
        "h-11 w-10 shrink-0",
        !listening && "text-muted-foreground hover:text-foreground",
        className,
      )}
    >
      {listening ? (
        <MicOff className="h-4 w-4" aria-hidden="true" />
      ) : (
        <Mic className="h-4 w-4" aria-hidden="true" />
      )}
    </Button>
  );
}
