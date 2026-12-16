import AVFoundation
import Foundation
import Observation
import Speech
import SwiftUI
#if os(iOS)
import UIKit
#endif

private enum SpeechDictationL10n {
    static var isChineseLocale: Bool {
        Locale.preferredLanguages.first?.lowercased().hasPrefix("zh") == true
    }

    static func tx(_ zh: String, _ en: String) -> String {
        isChineseLocale ? zh : en
    }
}

/// State machine for native iOS `Speech` + `AVAudioEngine` dictation in ManagerChat.
enum SpeechDictationState: Equatable, Sendable {
    case idle
    case requestingPermission
    case listening
    case unavailable(String)
    case denied(String)
    case error(String)

    var isListening: Bool {
        self == .listening
    }

    var isDenied: Bool {
        if case .denied = self {
            return true
        }
        return false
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

/// Tap-to-dictate / stop-to-insert native speech controller using `SFSpeechRecognizer` + `AVAudioEngine`.
/// Handles permission denial and iOS Simulator hardware unavailability gracefully without crashes.
@MainActor
@Observable
final class SpeechDictationController {
    var state: SpeechDictationState = .idle
    var liveTranscript: String = ""

    var isListening: Bool {
        state.isListening
    }

    private let locale: Locale
    private var audioEngine: AVAudioEngine?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var onInsertCallback: (@MainActor (String) -> Void)?

    init(locale: Locale = .autoupdatingCurrent) {
        self.locale = locale
    }

    /// Starts dictation when idle, or stops and inserts the captured transcript when listening.
    func toggleDictation(onInsert: @escaping @MainActor (String) -> Void) {
        if state == .listening || state == .requestingPermission {
            stopAndInsert()
            return
        }
        onInsertCallback = onInsert
        Task { [weak self] in
            await self?.beginDictationFlow()
        }
    }

    /// Stops dictation and delivers any captured transcript to `onInsert`.
    func stopAndInsert() {
        let captured = liveTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
        let callback = onInsertCallback
        teardownAudioAndRecognition(resetStateToIdle: true)
        if !captured.isEmpty {
            callback?(captured)
        }
    }

    /// Cancels active dictation without inserting partial text (e.g., when sending a draft or leaving the view).
    func cancel() {
        teardownAudioAndRecognition(resetStateToIdle: true)
    }

    func dismissNotice() {
        if state.noticeMessage != nil {
            state = .idle
        }
    }

    private func teardownAudioAndRecognition(resetStateToIdle: Bool) {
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

        liveTranscript = ""
        onInsertCallback = nil
        if resetStateToIdle && (state == .listening || state == .requestingPermission) {
            state = .idle
        }
    }

    private func beginDictationFlow() async {
        #if targetEnvironment(simulator)
        state = .unavailable(
            SpeechDictationL10n.tx(
                "语音听写需要实体麦克风，在 iOS 模拟器中不可用。",
                "Speech dictation requires a physical microphone and is unavailable in iOS Simulator."
            )
        )
        return
        #else
        state = .requestingPermission

        let speechAuth = await requestSpeechPermission()
        guard speechAuth == .authorized else {
            switch speechAuth {
            case .denied:
                state = .denied(
                    SpeechDictationL10n.tx(
                        "语音识别权限已被拒绝，请前往「设置 → 隐私与安全性 → 语音识别」开启。",
                        "Speech recognition permission denied. Enable it in Settings → Privacy → Speech Recognition."
                    )
                )
            case .restricted:
                state = .unavailable(
                    SpeechDictationL10n.tx(
                        "当前设备受限，无法使用语音识别。",
                        "Speech recognition is restricted on this device."
                    )
                )
            default:
                state = .denied(
                    SpeechDictationL10n.tx(
                        "尚未授予语音识别权限。",
                        "Speech recognition permission was not granted."
                    )
                )
            }
            return
        }

        let micAllowed = await requestMicrophonePermission()
        guard micAllowed else {
            state = .denied(
                SpeechDictationL10n.tx(
                    "麦克风权限已被拒绝，请前往「设置 → 隐私与安全性 → 麦克风」开启。",
                    "Microphone permission denied. Enable it in Settings → Privacy → Microphone."
                )
            )
            return
        }

        guard let recognizer = SFSpeechRecognizer(locale: locale) ?? SFSpeechRecognizer(locale: Locale(identifier: "en-US")),
              recognizer.isAvailable else {
            state = .unavailable(
                SpeechDictationL10n.tx(
                    "当前设备语音识别服务暂不可用。",
                    "Speech recognizer is currently unavailable on this device."
                )
            )
            return
        }

        startAudioEngineRecognition(using: recognizer)
        #endif
    }

    private func requestSpeechPermission() async -> SFSpeechRecognizerAuthorizationStatus {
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

    private func startAudioEngineRecognition(using recognizer: SFSpeechRecognizer) {
        let preservedCallback = onInsertCallback
        teardownAudioAndRecognition(resetStateToIdle: false)
        onInsertCallback = preservedCallback

        #if os(iOS)
        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.record, mode: .measurement, options: [.duckOthers])
            try session.setActive(true, options: .notifyOthersOnDeactivation)
        } catch {
            state = .error(
                SpeechDictationL10n.tx(
                    "无法激活音频会话：\(error.localizedDescription)",
                    "Could not activate audio session: \(error.localizedDescription)"
                )
            )
            return
        }

        guard session.isInputAvailable else {
            state = .unavailable(
                SpeechDictationL10n.tx(
                    "未检测到可用的麦克风输入设备。",
                    "No microphone input is available."
                )
            )
            return
        }
        #endif

        let engine = AVAudioEngine()
        let inputNode = engine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.channelCount > 0, format.sampleRate > 0 else {
            state = .unavailable(
                SpeechDictationL10n.tx(
                    "音频输入硬件格式不可用。",
                    "Audio input hardware format is unavailable."
                )
            )
            return
        }

        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        if recognizer.supportsOnDeviceRecognition {
            request.requiresOnDeviceRecognition = false
        }

        liveTranscript = ""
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
            teardownAudioAndRecognition(resetStateToIdle: false)
            state = .error(
                SpeechDictationL10n.tx(
                    "启动麦克风采集失败：\(error.localizedDescription)",
                    "Failed to start microphone capture: \(error.localizedDescription)"
                )
            )
            return
        }

        state = .listening
        recognitionTask = recognizer.recognitionTask(with: request) { [weak self] result, error in
            let text = result?.bestTranscription.formattedString
            let isFinal = result?.isFinal ?? false
            let errorMessage = error?.localizedDescription
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let text, !text.isEmpty {
                    self.liveTranscript = text
                }
                if isFinal {
                    self.stopAndInsert()
                } else if let errorMessage, self.state == .listening {
                    self.teardownAudioAndRecognition(resetStateToIdle: false)
                    self.state = .error(errorMessage)
                }
            }
        }
    }
}

/// Tap-to-dictate / stop-to-insert microphone pill for the ManagerChat composer bar.
struct SpeechDictationButton: View {
    @Bindable var controller: SpeechDictationController
    @Binding var text: String
    var isDisabled: Bool = false

    var body: some View {
        Button {
            LooperHaptics.impactLight()
            controller.toggleDictation { dictated in
                let trimmed = dictated.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty else { return }
                let existing = text.trimmingCharacters(in: .whitespacesAndNewlines)
                text = existing.isEmpty ? trimmed : "\(existing) \(trimmed)"
            }
        } label: {
            HStack(spacing: 4) {
                Image(systemName: controller.isListening ? "waveform" : "mic.fill")
                    .font(.footnote.weight(.semibold))
                    .symbolEffect(.pulse, isActive: controller.isListening)
                if controller.isListening {
                    Text(SpeechDictationL10n.tx("插入", "Insert"))
                        .font(.caption2.weight(.semibold))
                }
            }
            .foregroundStyle(controller.isListening ? .white : LooperTheme.accent)
            .padding(.horizontal, controller.isListening ? 10 : 8)
            .padding(.vertical, 7)
            .background(
                controller.isListening ? LooperTheme.danger : LooperTheme.accent.opacity(0.14),
                in: Capsule()
            )
        }
        .buttonStyle(.plain)
        .disabled(isDisabled)
        .opacity(isDisabled ? 0.45 : 1)
        .accessibilityLabel(
            controller.isListening
                ? SpeechDictationL10n.tx("停止听写并插入文本", "Stop dictation and insert text")
                : SpeechDictationL10n.tx("开始语音听写", "Start speech dictation")
        )
        .onDisappear {
            if controller.isListening {
                controller.cancel()
            }
        }
    }
}

/// Inline status strip above the ManagerChat composer showing live dictated transcript or permission notices.
struct SpeechDictationStatusBanner: View {
    @Bindable var controller: SpeechDictationController

    var body: some View {
        if controller.isListening {
            HStack(spacing: 8) {
                Image(systemName: "waveform.circle.fill")
                    .foregroundStyle(LooperTheme.danger)
                Text(
                    controller.liveTranscript.isEmpty
                        ? SpeechDictationL10n.tx("正在聆听… 完成后点按「插入」", "Listening… tap Insert when finished")
                        : controller.liveTranscript
                )
                .font(.caption)
                .foregroundStyle(.primary)
                .lineLimit(2)
                Spacer()
                Button(SpeechDictationL10n.tx("插入", "Insert")) {
                    controller.stopAndInsert()
                }
                .font(.caption.weight(.semibold))
                .buttonStyle(.borderedProminent)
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
                    .lineLimit(3)
                Spacer()
                #if os(iOS)
                if controller.state.isDenied {
                    Button(SpeechDictationL10n.tx("打开设置", "Settings")) {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    }
                    .font(.caption2.weight(.semibold))
                    .buttonStyle(.bordered)
                    .controlSize(.mini)
                }
                #endif
                Button {
                    controller.dismissNotice()
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(SpeechDictationL10n.tx("关闭听写提示", "Dismiss dictation notice"))
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 6)
            .background(LooperTheme.warning.opacity(0.1))
        }
    }
}
