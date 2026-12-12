import Foundation
#if canImport(Security)
import Security
#endif

/// Errors emitted by a `TokenStore` implementation.
public enum TokenStoreError: Error, LocalizedError, Sendable, Equatable {
    case encodingFailed
    case decodingFailed
    case keychainStatus(Int32)
    case accessControlCreationFailed

    public var errorDescription: String? {
        switch self {
        case .encodingFailed:
            return "Failed to encode device token."
        case .decodingFailed:
            return "Failed to decode device token from storage."
        case .keychainStatus(let status):
            return "Keychain operation failed with OSStatus \(status)."
        case .accessControlCreationFailed:
            return "Could not create biometric Keychain access control."
        }
    }
}

/// Persistence contract for per-server device tokens (`looper_dev_...`).
public protocol TokenStore: Sendable {
    func save(token: String, forKey key: String) throws
    func load(forKey key: String) throws -> String?
    func delete(forKey key: String) throws
}

/// Thread-safe in-memory token store for unit tests and SwiftUI previews.
public final class InMemoryTokenStore: TokenStore, @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [String: String]

    public init(initial: [String: String] = [:]) {
        self.storage = initial
    }

    public func save(token: String, forKey key: String) throws {
        lock.lock()
        defer { lock.unlock() }
        storage[key] = token
    }

    public func load(forKey key: String) throws -> String? {
        lock.lock()
        defer { lock.unlock() }
        return storage[key]
    }

    public func delete(forKey key: String) throws {
        lock.lock()
        defer { lock.unlock() }
        storage.removeValue(forKey: key)
    }

    public var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return storage.count
    }
}

#if canImport(Security)
/// Apple Keychain token store using `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`
/// with optional biometric / device-passcode access control.
public struct KeychainTokenStore: TokenStore, Sendable {
    public let service: String
    public let accessGroup: String?
    public let requireBiometricUnlock: Bool

    public init(
        service: String = "dev.looper.ios.device-tokens",
        accessGroup: String? = nil,
        requireBiometricUnlock: Bool = false
    ) {
        self.service = service
        self.accessGroup = accessGroup
        self.requireBiometricUnlock = requireBiometricUnlock
    }

    public func save(token: String, forKey key: String) throws {
        guard let data = token.data(using: .utf8) else {
            throw TokenStoreError.encodingFailed
        }

        // Remove any existing item cleanly before inserting with the desired accessibility attributes.
        try delete(forKey: key)

        var query = baseQuery(forKey: key)
        query[kSecValueData as String] = data

        if requireBiometricUnlock {
            var error: Unmanaged<CFError>?
            guard let accessControl = SecAccessControlCreateWithFlags(
                nil,
                kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
                .userPresence,
                &error
            ) else {
                throw TokenStoreError.accessControlCreationFailed
            }
            query[kSecAttrAccessControl as String] = accessControl
        } else {
            query[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        }

        let status = SecItemAdd(query as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw TokenStoreError.keychainStatus(status)
        }
    }

    public func load(forKey key: String) throws -> String? {
        var query = baseQuery(forKey: key)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne

        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess else {
            throw TokenStoreError.keychainStatus(status)
        }
        guard let data = item as? Data, let token = String(data: data, encoding: .utf8) else {
            throw TokenStoreError.decodingFailed
        }
        return token
    }

    public func delete(forKey key: String) throws {
        let query = baseQuery(forKey: key)
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw TokenStoreError.keychainStatus(status)
        }
    }

    private func baseQuery(forKey key: String) -> [String: Any] {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
        ]
        if let accessGroup {
            query[kSecAttrAccessGroup as String] = accessGroup
        }
        return query
    }
}
#endif
