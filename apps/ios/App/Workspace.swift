import Combine
import Foundation

@MainActor
final class Workspace: ObservableObject {
    enum Screen {
        case locked, connect, revoked, invalidAddress, cannotConnect, cannotSave, loading, unavailable
        case portfolio(HubReader.Portfolio)
    }

    @Published private(set) var screen = Screen.locked
    @Published private(set) var quotes: [IndexQuote]?
    private var refreshing = false
    private let keychain: any SessionStore
    private let send: HubReader.Transport
    private var connection: (reader: HubReader, session: HubReader.Session)?
    private var pending: Device?
    private var generation = 0

    init(keychain: any SessionStore = DeviceKeychain(), send: @escaping HubReader.Transport = HubTransport.send) {
        self.keychain = keychain
        self.send = send
    }

    func lock() {
        generation += 1
        connection = nil
        pending = nil
        quotes = nil
        refreshing = false
        screen = .locked
    }

    func unlock() async {
        screen = .loading
        let attempt = generation
        do {
            let saved = try await keychain.load()
            guard attempt == generation else { return }
            guard let saved else { screen = .connect; return }
            connection = (try HubReader(hub: saved.hub, viaWeb: true, send: send), saved.session)
            await refresh()
        } catch {
            if attempt == generation { lock() }
        }
    }

    func connect(_ address: String) async {
        if case .loading = screen { return }
        guard let hub = URL(string: address.trimmingCharacters(in: .whitespacesAndNewlines)),
              let reader = try? HubReader(hub: hub, viaWeb: true, send: send)
        else { screen = .invalidAddress; return }
        let attempt = generation
        screen = .loading
        do {
            let device: Device
            if let pending, pending.hub.host?.lowercased() == hub.host?.lowercased(),
               (pending.hub.port ?? 443) == (hub.port ?? 443) {
                device = pending
            } else {
                pending = nil
                let session = try await reader.enroll()
                guard attempt == generation else { return }
                device = Device(hub: hub, session: session)
                pending = device
            }
            try await keychain.save(device)
            guard attempt == generation else { return }
            pending = nil
            connection = (reader, device.session)
            await refresh()
        } catch {
            if attempt == generation { screen = pending == nil ? .cannotConnect : .cannotSave }
        }
    }

    func forget(revoked: Bool = false) async {
        lock()
        screen = .loading
        do {
            try await keychain.clear()
            screen = revoked ? .revoked : .connect
        } catch {
            screen = .locked
        }
    }

    private func handle(_ error: Error, attempt: Int) async {
        guard generation == attempt else { return }
        if case HubReader.Failure.http(401) = error {
            await forget(revoked: true)
        } else {
            generation += 1
            refreshing = false
            quotes = nil
            screen = .unavailable
        }
    }

    func refresh() async {
        guard let connection, !refreshing else { return }
        let previous: HubReader.Portfolio?
        if case let .portfolio(pair) = screen {
            previous = pair
        } else {
            previous = nil
            screen = .loading
        }
        let attempt = generation
        refreshing = true
        do {
            let pair = try await connection.reader.read(connection.session, previous: previous)
            guard generation == attempt else { return }
            refreshing = false
            screen = .portfolio(pair)
        } catch {
            await handle(error, attempt: attempt)
        }
    }

    func checkSession() async {
        guard let connection else { return }
        let attempt = generation
        do {
            try await connection.reader.validate(connection.session)
        } catch {
            if !Task.isCancelled { await handle(error, attempt: attempt) }
        }
    }

    func loadMarkets() async {
        guard let connection else { return }
        let attempt = generation
        do {
            let result = try await connection.reader.markets(connection.session)
            if attempt == generation && !Task.isCancelled { quotes = result }
        } catch HubReader.Failure.http(401) {
            if attempt == generation { await forget(revoked: true) }
        } catch {
            if attempt == generation && !Task.isCancelled { quotes = [] }
        }
    }
}
