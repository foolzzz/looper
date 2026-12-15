import AVFoundation
import Foundation
import Observation
import Speech
import SwiftUI

/// Lifecycle state for on-device / system speech-to-text dictation.
enum VoiceDictationState: Equatable, Sendable {
    case idle
    case requestingPermission
    case listening
    case unavailable(String)
    case denied(String)
    case error(String)

    var isRecording: Bool {
        self == .listening
    }

    var noticeMessage: String? {
        switch self {
        case .idle, .requestingPermission, .listening:
            return nil
        case .unavailable(let message), .denied(let message), .error(let message):
            return message
        }
    }
}

/// Protocol abstraction for voice dictation so views can bind cleanly and tests/previews can substitute stubs.
@MainActor
protocol VoiceDictationControlling: AnyObject {
    var state: VoiceDictationState { get }
    var transcript: String { get }
    var isRecording: Bool { get }
    func toggleRecording(onTranscript: @escaping @MainActor (String) -> Void)
    func stopRecording()
    func clearNotice()
}

/// Native iOS `SFSpeechRecognizer` + `AVAudioEngine` voice dictation controller with defensive
/// Simulator and permission-denial guards so audio engine setup never throws an unhandled ObjC exception.
@MainActor
@Observable
final class VoiceDictationController: VoiceDictationControlling {
    var state: VoiceDictationState = .idle
    var transcript: String = ""

    var isRecording: Bool {
        state.isRecording
    }

    private let locale: Locale
    private var audioEngine: AVAudioEngine?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var onTranscriptCallback: (@MainActor (String) -> Void)?

    init(locale: Locale = .autoupdatingCurrent) {
        self.locale = locale
    }

    func toggleRecording(onTranscript: @escaping @MainActor (String) -> Void) {
        if state == .listening || state == .requestingPermission {
            stopRecording()
            return
        }
        onTranscriptCallback = onTranscript
        Task { [weak self] in
            await self?.startRecordingFlow()
        }
    }

    func stopRecording() {
        recognitionTask?.cancel()
        recognitionTask = nil

        recognitionRequest?.endAudio()
        recognitionRequest = nil

        if let engine = audioEngine {
            if engine.isRunning {
                engine.stop()
            }
            engine.inputNode.removeTap(onBus: 0)
            audioEngine = nil
        }

        #if os(iOS)
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        #endif

        if state == .listening || state == .requestingPermission {
            state = .idle
        }
    }

    func clearNotice() {
        if state.noticeMessage != nil {
            state = .idle
        }
    }

    private func startRecordingFlow() async {
        #if targetEnvironment(simulator)
        state = .unavailable("Voice dictation requires a physical microphone and is unavailable in Simulator.")
        return
        #else
        state = .requestingPermission

        let speechStatus = await requestSpeechAuthorization()
        guard speechStatus == .authorized else {
            switch speechStatus {
            case .denied:
                state = .denied("Speech recognition permission denied. Enable it in Settings → Privacy → Speech Recognition.")
            case .restricted:
                state = .unavailable("Speech recognition is restricted on this device.")
            default:
                state = .denied("Speech recognition authorization was not granted.")
            }
            return
        }

        let micGranted = await requestMicrophonePermission()
        guard micGranted else {
            state = .denied("Microphone permission denied. Enable it in Settings → Privacy → Microphone.")
            return
        }

        guard let recognizer = SFSpeechRecognizer(locale: locale) ?? SFSpeechRecognizer(locale: Locale(identifier: "en-US")),
              recognizer.isAvailable else {
            state = .unavailable("Speech recognizer is currently unavailable on this device.")
            return
        }

        beginAudioSessionAndRecognition(using: recognizer)
        #endif
    }

    private func requestSpeechAuthorization() async -> SFSpeechRecognizerAuthorizationStatus {
        await withCheckedContinuation { continuation in
            SFSpeechRecognizer.requestAuthorization { status in
                continuation.resume(returning: status)
            }
        }
    }

    private func requestMicrophonePermission() async -> Bool {
        #if os(iOS)
        return await AVAudioApplication.requestRecordPermission()
        #else
        return false
        #endif
    }

    private func beginAudioSessionAndRecognition(using recognizer: SFSpeechRecognizer) {
        stopRecording()

        #if os(iOS)
        let audioSession = AVAudioSession.sharedInstance()
        do {
            try audioSession.setCategory(.record, mode: .measurement, options: [.duckOthers])
            try audioSession.setActive(true, options: .notifyOthersOnDeactivation)
        } catch {
            state = .error("Could not activate audio session: \(error.localizedDescription)")
            return
        }

        guard audioSession.isInputAvailable else {
            state = .unavailable("No microphone input is available.")
            return
        }
        #endif

        let engine = AVAudioEngine()
        let inputNode = engine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.channelCount > 0, format.sampleRate > 0 else {
            state = .unavailable("Audio input hardware format is unavailable.")
            return
        }

        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        if recognizer.supportsOnDeviceRecognition {
            request.requiresOnDeviceRecognition = false
        }

        transcript = ""
        audioEngine = engine
        recognitionRequest = request

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            request.append(buffer)
        }

        engine.prepare()
        do {
            try engine.start()
        } catch {
            stopRecording()
            state = .error("Failed to start microphone capture: \(error.localizedDescription)")
            return
        }

        state = .listening
        recognitionTask = recognizer.recognitionTask(with: request) { [weak self] result, error in
            let text = result?.bestTranscription.formattedString
            let isFinal = result?.isFinal ?? false
            let errorDescription = error?.localizedDescription
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let text, !text.isEmpty {
                    self.transcript = text
                    self.onTranscriptCallback?(text)
                }
                if isFinal {
                    self.stopRecording()
                } else if let errorDescription, self.state == .listening {
                    self.stopRecording()
                    self.state = .error(errorDescription)
                }
            }
        }
    }
}

/// Compact tap-to-dictate microphone pill designed for chat and task composer bars.
struct VoiceDictationPill: View {
    @Bindable var controller: VoiceDictationController
    @Binding var text: String
    var isDisabled: Bool = false

    @State private var prefixBeforeDictation: String = ""

    var body: some View {
        Button {
            LooperHaptics.impactLight()
            if !controller.isRecording {
                prefixBeforeDictation = text.trimmingCharacters(in: .whitespacesAndNewlines)
            }
            controller.toggleRecording { dictated in
                let cleaned = dictated.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !cleaned.isEmpty else { return }
                if prefixBeforeDictation.isEmpty {
                    text = cleaned
                } else {
                    text = "\(prefixBeforeDictation) \(cleaned)"
                }
            }
        } label: {
            HStack(spacing: 4) {
                Image(systemName: controller.isRecording ? "waveform" : "mic.fill")
                    .font(.footnote.weight(.semibold))
                    .symbolEffect(.pulse, isActive: controller.isRecording)
                if controller.isRecording {
                    Text("Stop")
                        .font(.caption2.weight(.semibold))
                }
            }
            .foregroundStyle(controller.isRecording ? .white : LooperTheme.accent)
            .padding(.horizontal, controller.isRecording ? 10 : 8)
            .padding(.vertical, 7)
            .background(
                controller.isRecording ? LooperTheme.danger : LooperTheme.accent.opacity(0.14),
                in: Capsule()
            )
        }
        .buttonStyle(.plain)
        .disabled(isDisabled)
        .opacity(isDisabled ? 0.45 : 1)
        .accessibilityLabel(controller.isRecording ? "Stop voice dictation" : "Start voice dictation")
        .onDisappear {
            if controller.isRecording {
                controller.stopRecording()
            }
        }
    }
}

/// Inline status strip surfaced above a composer bar while listening or if dictation permissions are unavailable.
struct VoiceDictationStatusStrip: View {
    @Bindable var controller: VoiceDictationController

    var body: some View {
        if controller.isRecording {
            HStack(spacing: 8) {
                Image(systemName: "waveform.circle.fill")
                    .foregroundStyle(LooperTheme.danger)
                Text("Listening… tap Stop when finished")
                    .font(.caption)
                    .foregroundStyle(.primary)
                Spacer()
                Button("Stop") {
                    controller.stopRecording()
                }
                .font(.caption.weight(.semibold))
                .buttonStyle(.bordered)
                .controlSize(.mini)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 6)
            .background(LooperTheme.danger.opacity(0.1))
        } else if let notice = controller.state.noticeMessage {
            HStack(spacing: 8) {
                Image(systemName: "mic.slash.fill")
                    .foregroundStyle(LooperTheme.warning)
                Text(notice)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                Spacer()
                Button {
                    controller.clearNotice()
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 6)
            .background(LooperTheme.warning.opacity(0.1))
        }
    }
}
