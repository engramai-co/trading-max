import Foundation

@MainActor
private func revocationWorkspace() -> Workspace {
    let fixture = RevocationFixture()
    return Workspace(keychain: fixture) { await fixture.send($0) }
}

private actor RevocationFixture: SessionStore {
    private enum Phase { case stored, revoked(ContinuousClock.Instant), denied(ContinuousClock.Instant), cleared }
    private var phase = Phase.stored

    func load() -> Device? {
        if case .cleared = phase { return nil }
        guard case .stored = phase else { preconditionFailure("Unexpected reload") }
        return Device(hub: URL(string: "https://hub.example.test")!,
                      session: .init(id: "phone", token: "synthetic-secret"))
    }

    func save(_ device: Device) { preconditionFailure("Unexpected enrollment") }

    func clear() {
        guard case let .denied(revokedAt) = phase else { preconditionFailure("Cleared before denial") }
        phase = .cleared
        print("phone phase=cleared elapsed=\(revokedAt.duration(to: .now))")
    }

    func send(_ request: URLRequest) -> HubReader.Reply {
        precondition(request.httpMethod == "GET", "Unexpected enrollment")
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer synthetic-secret")
        precondition(request.value(forHTTPHeaderField: "X-Trading-Max-Session") == "ios")
        let path = request.url!.path
        if case let .revoked(revokedAt) = phase {
            precondition(path == "/api/ios/v1/device-sessions")
            phase = .denied(revokedAt)
            print("phone phase=denied elapsed=\(revokedAt.duration(to: .now))")
            if ProcessInfo.processInfo.arguments.contains("-MissingDevice") {
                let body = #"{"currentId":"phone","sessions":[]}"#
                return (200, Data(body.utf8), nil)
            }
            return (401, Data(), nil)
        }
        guard case .stored = phase else { preconditionFailure("Unexpected request after denial") }
        let json: String
        switch path {
        case "/api/ios/v1/snapshots/latest":
            json = #"{"runId":"one","createdAt":"now"}"#
        case "/api/ios/v2/dashboard/lens/overview":
            json = #"{"runId":"one","view":"overview","generatedAt":"now","brokerAsOf":"now","citedAccount":{"scope":"broker_total","totalValueGbp":1234}}"#
        case "/api/ios/v2/dashboard/lens/holdings-positions":
            json = #"{"runId":"one","view":"holdings-positions","generatedAt":"now","brokerAsOf":"now","holdings":[{"account":"A","costGbp":500,"currentPrice":60,"currentValueGbp":600,"dilutedCostCurrency":"GBP","isFund":false,"name":"Synthetic Rail","pnlGbp":100,"pnlPct":0.2,"priceCurrency":"GBP","quantity":10,"snapshotFxRateNativePerGbp":1,"ticker":"SYN"}]}"#
            phase = .revoked(.now)
            print("phone phase=revoked")
        default:
            preconditionFailure("Unexpected route")
        }
        return (200, Data(json.utf8), nil)
    }
}
