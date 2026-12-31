import Foundation

private actor MemoryStore: SessionStore {
    var device: Device?
    private var failures: Int
    var accesses = 0

    init(failures: Int = 0) { self.failures = failures }
    func load() -> Device? {
        accesses += 1
        return device
    }
    func save(_ device: Device) throws {
        accesses += 1
        if failures > 0 {
            failures -= 1
            throw CocoaError(.fileWriteNoPermission)
        }
        self.device = device
    }
    func clear() {
        accesses += 1
        device = nil
    }
}

private actor PrivateWeb {
    let replies: [String: String]
    var nextStatus: Int?
    var registrations = 0
    var reads = 0
    var paused: CheckedContinuation<Void, Never>?

    init(_ replies: [String: String]) { self.replies = replies }
    func respond(_ status: Int) { nextStatus = status }
    func resume() { paused?.resume() }

    func send(_ request: URLRequest) async -> HubReader.Reply {
        let url = request.url!
        precondition(url.scheme == "https" && url.host == "hub.example.test")
        precondition(url.path.hasPrefix("/api/ios/"))
        precondition(request.value(forHTTPHeaderField: "X-Trading-Max-Session") == "ios")
        let path = String(url.path.dropFirst("/api/ios".count))
        if request.httpMethod == "POST" {
            precondition(path == "/v1/device-sessions")
            registrations += 1
            return (201, Data(replies["registration"]!.utf8), nil)
        }
        reads += 1
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer synthetic-secret")
        if let status = nextStatus {
            nextStatus = nil
            if status != 200 { return (status, Data(), nil) }
            await withCheckedContinuation { paused = $0 }
        }
        if path == "/v1/indices" {
            precondition(url.query == "scope=global")
            return (200, Data(#"{"scope":"global","quotes":[{"index":{"id":"test","name":"Example","kind":"equity"},"level":100}]}"#.utf8), nil)
        }
        return (200, Data(replies[path]!.utf8), replies[path + ".tag"])
    }
}

@MainActor
func verifyWorkspace(_ replies: [String: String]) async {
    let store = MemoryStore(failures: 2)
    let web = PrivateWeb(replies)
    let app = Workspace(keychain: store) { await web.send($0) }
    let hub = "https://hub.example.test"
    app.showSample()
    guard case .locked = app.screen else { preconditionFailure("Bypassed lock") }
    await app.unlock()
    app.showSample()
    await app.unlock()
    await app.connect(hub)
    await app.loadMarkets()
    await app.checkSession()
    await app.refresh()
    guard case let .sample(sample) = app.screen else { preconditionFailure("Left sample") }
    precondition(sample.account.totalValueGbp == 10000 && sample.holdings.count == 2)
    precondition(sample.quotes.map(\.index.kind) == ["equity", "volatility"])
    app.closeSample()
    guard case .connect = app.screen else { preconditionFailure("Did not leave sample") }
    app.showSample()
    app.lock()
    guard case .connect = app.screen else { preconditionFailure("Locked a sample") }
    let accesses = await store.accesses
    let registrationsBeforeConnect = await web.registrations
    let readsBeforeConnect = await web.reads
    precondition(accesses == 1 && app.quotes == nil)
    precondition(registrationsBeforeConnect == 0 && readsBeforeConnect == 0)

    for invalid in ["http://hub.example.test", hub + "/other", hub + "?k=v", "https://user@hub.example.test"] {
        await app.connect(invalid)
        guard case .invalidAddress = app.screen else { preconditionFailure("Accepted an unexpected root") }
    }
    let untrusted = Workspace(keychain: store) { _ in throw URLError(.serverCertificateUntrusted) }
    await untrusted.connect(hub)
    guard case .cannotConnect = untrusted.screen else { preconditionFailure("Accepted an untrusted Hub") }
    let redirect = URL(string: "https://other.example.test/api/ios/v1/snapshots/latest")!
    let source = URL(string: hub + "/api/ios/v1/snapshots/latest")!
    let session = URLSession(configuration: .ephemeral)
    let response = HTTPURLResponse(url: source, statusCode: 307, httpVersion: nil, headerFields: nil)!
    HubTransport().urlSession(session, task: session.dataTask(with: source), willPerformHTTPRedirection: response,
                              newRequest: URLRequest(url: redirect)) { precondition($0 == nil) }
    session.invalidateAndCancel()
    for address in [hub, hub + ":443/"] {
        await app.connect(address)
        guard case .cannotSave = app.screen else { preconditionFailure("Expected a Keychain retry") }
        let device = await store.load()
        let count = await web.registrations
        let reads = await web.reads
        precondition(device == nil && count == 1 && reads == 0)
    }
    await app.connect(hub)
    app.showSample()
    app.closeSample()
    guard case .portfolio = app.screen else { preconditionFailure("Replaced a personal portfolio") }
    await app.loadMarkets()
    precondition(app.quotes?.first?.level == 100)
    await web.respond(503)
    await app.checkSession()
    guard case .unavailable = app.screen else { preconditionFailure("Kept displaying an unverified balance") }
    precondition(app.quotes == nil)
    await web.respond(404)
    await app.refresh()
    guard case .portfolio = app.screen else { preconditionFailure("Did not recover") }
    await web.respond(200)
    let delayed = Task { await app.refresh() }
    while await web.paused == nil { await Task.yield() }
    app.lock()
    await web.resume()
    await delayed.value
    guard case .locked = app.screen else { preconditionFailure("Unlocked after late reply") }
    await app.unlock()
    await app.checkSession()
    guard case .portfolio = app.screen else { preconditionFailure("Failed to resume") }
    await web.respond(401)
    await app.checkSession()
    guard case .revoked = app.screen else { preconditionFailure("Ignored revocation") }
    let device = await store.load()
    let count = await web.registrations
    precondition(device == nil && count == 1)

    let retry = Workspace(keychain: MemoryStore(failures: 3)) { await web.send($0) }
    await retry.connect(hub)
    await retry.connect(hub + ":8443")
    retry.lock()
    await retry.connect(hub + ":8443")
    let registrations = await web.registrations
    precondition(registrations == count + 3)
}
