import Foundation
import Security

struct Device: Codable {
    let hub: URL
    let session: HubReader.Session
}

protocol SessionStore: Sendable {
    func load() async throws -> Device?
    func save(_ device: Device) async throws
    func clear() async throws
}

actor DeviceKeychain: SessionStore {
    private let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "Trading Max",
        kSecAttrAccount as String: "Hub device session"
    ]

    func load() throws -> Device? {
        var request = query
        request[kSecReturnData as String] = true
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else { throw CocoaError(.fileReadNoPermission) }
        return try JSONDecoder().decode(Device.self, from: data)
    }

    func save(_ device: Device) throws {
        var item = query
        guard let access = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly, .userPresence, nil
        ) else { throw CocoaError(.fileWriteNoPermission) }
        item[kSecAttrAccessControl as String] = access
        item[kSecValueData as String] = try JSONEncoder().encode(device)
        guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else {
            throw CocoaError(.fileWriteNoPermission)
        }
    }

    func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw CocoaError(.fileWriteNoPermission)
        }
    }
}

final class HubTransport: NSObject, URLSessionTaskDelegate {
    private static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForResource = 15
        return URLSession(configuration: config, delegate: HubTransport(), delegateQueue: nil)
    }()

    static func send(_ request: URLRequest) async throws -> HubReader.Reply {
        guard let url = request.url, url.scheme == "https", url.path.hasPrefix("/api/ios/"),
              url.user == nil, url.password == nil, url.fragment == nil else { throw HubReader.Failure.invalidURL }
        let (body, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        return (http.statusCode, body, http.value(forHTTPHeaderField: "ETag"))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
