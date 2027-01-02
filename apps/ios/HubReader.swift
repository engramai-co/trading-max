import Foundation

struct HubReader: Sendable {
    enum Failure: Error {
        case http(Int)
        case inconsistentSnapshot
        case invalidURL
    }

    struct Session: Codable {
        let id: String
        let token: String
    }

    struct Portfolio {
        let overview: DashboardLensV2
        let holdings: DashboardLensV2
        fileprivate let hub: URL
        fileprivate let sessionID: String
        fileprivate let overviewTag: String?
        fileprivate let holdingsTag: String?
    }

    typealias Reply = (status: Int, body: Data, tag: String?)
    typealias Transport = @Sendable (URLRequest) async throws -> Reply

    private let hub: URL
    private let send: Transport

    init(hub: URL, viaWeb: Bool = false, send: @escaping Transport) throws {
        guard hub.scheme == "https", hub.host?.isEmpty == false, ["", "/"].contains(hub.path),
              hub.user == nil, hub.password == nil, hub.query == nil, hub.fragment == nil
        else { throw Failure.invalidURL }
        self.hub = viaWeb ? hub.appending(path: "api/ios") : hub
        self.send = send
    }

    func enroll() async throws -> Session {
        var request = URLRequest(url: hub.appending(path: "v1/device-sessions"))
        request.httpMethod = "POST"
        request.setValue("ios", forHTTPHeaderField: "X-Trading-Max-Session")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(DeviceRegistration(client: "ios", label: "iPhone"))
        let reply = try await send(request)
        guard reply.status == 201 else { throw Failure.http(reply.status) }
        let issued = try JSONDecoder().decode(IssuedSession.self, from: reply.body)
        guard issued.client == "ios", !issued.token.isEmpty else { throw Failure.http(401) }
        return Session(id: issued.id, token: issued.token)
    }

    private func get(_ url: URL, _ session: Session, tag: String? = nil) async throws -> Reply {
        try Task.checkCancellation()
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        request.setValue("Bearer \(session.token)", forHTTPHeaderField: "Authorization")
        request.setValue("ios", forHTTPHeaderField: "X-Trading-Max-Session")
        request.setValue(tag, forHTTPHeaderField: "If-None-Match")
        let reply = try await send(request)
        guard reply.status == 200 || (reply.status == 304 && tag != nil) else {
            throw Failure.http(reply.status)
        }
        return reply
    }

    func validate(_ session: Session) async throws {
        let reply = try await get(hub.appending(path: "v1/device-sessions"), session)
        let active = try JSONDecoder().decode(ActiveSessions.self, from: reply.body)
        guard active.currentId == session.id, active.sessions.contains(where: { $0.id == session.id }) else {
            throw Failure.http(401)
        }
    }

    func markets(_ session: Session) async throws -> [IndexQuote] {
        let url = hub.appending(path: "v1/indices").appending(queryItems: [
            URLQueryItem(name: "scope", value: "global")
        ])
        let reply = try await get(url, session)
        return try JSONDecoder().decode(IndexMarket.self, from: reply.body).quotes
    }

    func read(_ session: Session, previous: Portfolio? = nil) async throws -> Portfolio {
        do {
            return try await load(session, previous: previous)
        } catch Failure.http(404) {
            return try await load(session, previous: nil)
        }
    }

    private func load(_ session: Session, previous: Portfolio?) async throws -> Portfolio {
        let reply = try await get(hub.appending(path: "v1/snapshots/latest"), session)
        let run = try JSONDecoder().decode(SnapshotManifest.self, from: reply.body).runId
        let reuse = previous?.hub == hub && previous?.sessionID == session.id && previous?.overview.runId == run

        func summary(_ view: String, _ cached: DashboardLensV2?, _ tag: String?) async throws
            -> (DashboardLensV2, String?)
        {
            let url = hub.appending(path: "v2/dashboard/lens/\(view)").appending(queryItems: [
                URLQueryItem(name: "detail", value: "summary"),
                URLQueryItem(name: "run_id", value: run)
            ])
            let reply = try await get(url, session, tag: reuse ? tag : nil)
            if reply.status == 304, let cached { return (cached, tag) }
            let result = try JSONDecoder().decode(DashboardLensV2.self, from: reply.body)
            guard result.runId == run, result.view == view else { throw Failure.inconsistentSnapshot }
            return (result, reply.tag)
        }

        let overview = try await summary("overview", previous?.overview, previous?.overviewTag)
        let positions = try await summary("holdings-positions", previous?.holdings, previous?.holdingsTag)
        return Portfolio(overview: overview.0, holdings: positions.0, hub: hub, sessionID: session.id,
                         overviewTag: overview.1, holdingsTag: positions.1)
    }
}
