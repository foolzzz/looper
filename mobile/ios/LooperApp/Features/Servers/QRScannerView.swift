@preconcurrency import AVFoundation
import SwiftUI
#if canImport(UIKit)
import UIKit

/// AVFoundation camera QR scanner for `looper://pair?url=...&code=...` pairing payloads.
struct QRScannerView: View {
    let onCodeScanned: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var cameraError: String?

    var body: some View {
        NavigationStack {
            ZStack {
                QRCameraPreviewRepresentable(
                    onScanned: { payload in
                        onCodeScanned(payload)
                        dismiss()
                    },
                    onFailure: { message in
                        cameraError = message
                    }
                )
                .ignoresSafeArea()

                VStack {
                    Spacer()
                    RoundedRectangle(cornerRadius: 20, style: .continuous)
                        .strokeBorder(.white.opacity(0.85), lineWidth: 2.5)
                        .frame(width: 240, height: 240)
                        .background(.clear)
                    Spacer()
                    Text("Point camera at the pairing QR code in Looper Settings → Devices")
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(.white)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 20)
                        .padding(.vertical, 10)
                        .background(.black.opacity(0.6), in: Capsule())
                        .padding(.bottom, 32)
                }

                if let cameraError {
                    VStack(spacing: 12) {
                        Image(systemName: "camera.fill")
                            .font(.largeTitle)
                        Text(cameraError)
                            .font(.subheadline)
                            .multilineTextAlignment(.center)
                            .padding(.horizontal, 24)
                    }
                    .padding(24)
                    .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 16))
                    .padding()
                }
            }
            .navigationTitle("Scan Pairing QR")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
            }
        }
    }
}

private struct QRCameraPreviewRepresentable: UIViewControllerRepresentable {
    let onScanned: (String) -> Void
    let onFailure: (String) -> Void

    func makeUIViewController(context: Context) -> QRCameraViewController {
        let controller = QRCameraViewController()
        controller.onScanned = onScanned
        controller.onFailure = onFailure
        return controller
    }

    func updateUIViewController(_ uiViewController: QRCameraViewController, context: Context) {}
}

private final class QRMetadataProxy: NSObject, AVCaptureMetadataOutputObjectsDelegate, @unchecked Sendable {
    var onValue: (@MainActor @Sendable (String) -> Void)?

    func metadataOutput(
        _ output: AVCaptureMetadataOutput,
        didOutput metadataObjects: [AVMetadataObject],
        from connection: AVCaptureConnection
    ) {
        guard let readable = metadataObjects.first as? AVMetadataMachineReadableCodeObject,
              let value = readable.stringValue else {
            return
        }
        let callback = onValue
        Task { @MainActor in
            callback?(value)
        }
    }
}

private final class CaptureSessionBox: @unchecked Sendable {
    let session = AVCaptureSession()
}

private final class QRCameraViewController: UIViewController {
    var onScanned: ((String) -> Void)?
    var onFailure: ((String) -> Void)?

    private let sessionBox = CaptureSessionBox()
    private let metadataProxy = QRMetadataProxy()
    private var previewLayer: AVCaptureVideoPreviewLayer?
    private var didEmitCode = false
    private var isSessionConfigured = false

    private var session: AVCaptureSession { sessionBox.session }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black
        metadataProxy.onValue = { [weak self] value in
            self?.handleScannedValue(value)
        }
        checkCameraPermissionAndConfigure()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        previewLayer?.frame = view.bounds
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        if session.isRunning {
            let box = sessionBox
            DispatchQueue.global(qos: .userInitiated).async {
                box.session.stopRunning()
            }
        }
    }

    private func checkCameraPermissionAndConfigure() {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            configureCaptureSession()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { [weak self] granted in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if granted {
                        self.configureCaptureSession()
                    } else {
                        self.onFailure?("Camera permission was denied. Enable Camera access in Settings or use Manual Pairing.")
                    }
                }
            }
        case .denied, .restricted:
            onFailure?("Camera access is denied or restricted. Enable Camera access in Settings or use Manual Pairing.")
        @unknown default:
            onFailure?("Camera access is unavailable. Use Manual Pairing instead.")
        }
    }

    private func configureCaptureSession() {
        guard !isSessionConfigured else { return }
        guard let device = AVCaptureDevice.default(for: .video) else {
            onFailure?("Camera is unavailable on this device. Use Manual Pairing instead.")
            return
        }

        do {
            let input = try AVCaptureDeviceInput(device: device)
            guard session.canAddInput(input) else {
                onFailure?("Unable to access camera input.")
                return
            }
            session.addInput(input)

            let output = AVCaptureMetadataOutput()
            guard session.canAddOutput(output) else {
                onFailure?("Unable to configure QR metadata scanner.")
                return
            }
            session.addOutput(output)
            output.setMetadataObjectsDelegate(metadataProxy, queue: DispatchQueue.main)
            output.metadataObjectTypes = [.qr]

            let preview = AVCaptureVideoPreviewLayer(session: session)
            preview.videoGravity = .resizeAspectFill
            preview.frame = view.bounds
            view.layer.addSublayer(preview)
            self.previewLayer = preview
            self.isSessionConfigured = true

            let box = sessionBox
            DispatchQueue.global(qos: .userInitiated).async {
                box.session.startRunning()
            }
        } catch {
            onFailure?(error.localizedDescription)
        }
    }

    private func handleScannedValue(_ value: String) {
        guard !didEmitCode else { return }
        didEmitCode = true
        let box = sessionBox
        DispatchQueue.global(qos: .userInitiated).async {
            box.session.stopRunning()
        }
        LooperHaptics.success()
        onScanned?(value)
    }
}
#else
struct QRScannerView: View {
    let onCodeScanned: (String) -> Void
    var body: some View {
        Text("QR Scanner requires iOS camera hardware.")
    }
}
#endif
