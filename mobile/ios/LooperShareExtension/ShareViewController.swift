import Foundation
import LooperKit
import SwiftUI
import UniformTypeIdentifiers
import UIKit

/// Native iOS Share Extension accepting URLs and text snippets from Safari, Notes, or any app,
/// then handing off to the containing Looper app via `looper://share?text=...&url=...`.
@objc(ShareViewController)
final class ShareViewController: UIViewController {
    private var hostingController: UIHostingController<ShareExtensionSheet>?

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .clear

        let model = ShareExtensionModel()
        let rootView = ShareExtensionSheet(
            model: model,
            onCancel: { [weak self] in
                self?.dismissExtension()
            },
            onSendToLooper: { [weak self] text, urlString in
                self?.openLooperApp(text: text, urlString: urlString)
            }
        )

        let host = UIHostingController(rootView: rootView)
        host.view.backgroundColor = .clear
        addChild(host)
        host.view.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(host.view)
        NSLayoutConstraint.activate([
            host.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            host.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            host.view.topAnchor.constraint(equalTo: view.topAnchor),
            host.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
        ])
        host.didMove(toParent: self)
        hostingController = host

        Task { @MainActor [weak self] in
            await self?.extractSharedItems(into: model)
        }
    }

    @MainActor
    private func extractSharedItems(into model: ShareExtensionModel) async {
        guard let items = extensionContext?.inputItems as? [NSExtensionItem] else {
            model.isLoading = false
            return
        }

        var collectedTexts: [String] = []
        var collectedURL: String?

        for item in items {
            if let attributed = item.attributedContentText?.string.trimmingCharacters(in: .whitespacesAndNewlines),
               !attributed.isEmpty {
                collectedTexts.append(attributed)
            }
            for provider in item.attachments ?? [] {
                if collectedURL == nil, provider.hasItemConformingToTypeIdentifier(UTType.url.identifier) {
                    if let url = await Self.loadURL(from: provider) {
                        collectedURL = url.absoluteString
                    }
                }
                if provider.hasItemConformingToTypeIdentifier(UTType.plainText.identifier) {
                    if let text = await Self.loadText(from: provider) {
                        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !trimmed.isEmpty, !collectedTexts.contains(trimmed) {
                            collectedTexts.append(trimmed)
                        }
                    }
                }
            }
        }

        model.sharedURL = collectedURL ?? ""
        model.draftText = collectedTexts.joined(separator: "\n")
        model.isLoading = false
    }

    private static func loadURL(from provider: NSItemProvider) async -> URL? {
        await withCheckedContinuation { continuation in
            provider.loadItem(forTypeIdentifier: UTType.url.identifier, options: nil) { item, _ in
                if let url = item as? URL {
                    continuation.resume(returning: url)
                } else if let str = item as? String, let url = URL(string: str) {
                    continuation.resume(returning: url)
                } else if let data = item as? Data, let str = String(data: data, encoding: .utf8), let url = URL(string: str) {
                    continuation.resume(returning: url)
                } else {
                    continuation.resume(returning: nil)
                }
            }
        }
    }

    private static func loadText(from provider: NSItemProvider) async -> String? {
        await withCheckedContinuation { continuation in
            provider.loadItem(forTypeIdentifier: UTType.plainText.identifier, options: nil) { item, _ in
                if let text = item as? String {
                    continuation.resume(returning: text)
                } else if let data = item as? Data, let text = String(data: data, encoding: .utf8) {
                    continuation.resume(returning: text)
                } else {
                    continuation.resume(returning: nil)
                }
            }
        }
    }

    @MainActor
    private func openLooperApp(text: String, urlString: String) {
        guard let deeplink = IncomingSharePayload.buildDeeplinkURL(text: text, url: urlString) else {
            dismissExtension()
            return
        }

        var responder: UIResponder? = self
        var dispatched = false
        while let current = responder {
            if let application = current as? UIApplication {
                application.open(deeplink, options: [:], completionHandler: nil)
                dispatched = true
                break
            }
            responder = current.next
        }

        if !dispatched {
            extensionContext?.open(deeplink, completionHandler: nil)
        }
        dismissExtension()
    }

    @MainActor
    private func dismissExtension() {
        extensionContext?.completeRequest(returningItems: nil, completionHandler: nil)
    }
}

@MainActor
@Observable
private final class ShareExtensionModel {
    var draftText: String = ""
    var sharedURL: String = ""
    var isLoading: Bool = true
}

private struct ShareExtensionSheet: View {
    @Bindable var model: ShareExtensionModel
    let onCancel: () -> Void
    let onSendToLooper: (String, String) -> Void

    private var canSend: Bool {
        !model.draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || !model.sharedURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        NavigationStack {
            Form {
                if model.isLoading {
                    Section {
                        HStack(spacing: 10) {
                            ProgressView()
                            Text("Preparing shared content...")
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                    }
                } else {
                    if !model.sharedURL.isEmpty {
                        Section("Shared URL") {
                            Text(model.sharedURL)
                                .font(.caption.monospaced())
                                .foregroundStyle(.secondary)
                                .lineLimit(3)
                        }
                    }

                    Section("Note for Looper Manager") {
                        TextField("Add context or instructions...", text: $model.draftText, axis: .vertical)
                            .lineLimit(3 ... 8)
                    }
                }
            }
            .navigationTitle("Send to Looper")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel", action: onCancel)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Open in Looper") {
                        onSendToLooper(model.draftText, model.sharedURL)
                    }
                    .disabled(model.isLoading || !canSend)
                }
            }
        }
    }
}
