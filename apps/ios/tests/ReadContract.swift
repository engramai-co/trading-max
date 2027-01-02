import Foundation

@main
struct ReadContract {
    static func main() async throws {
        let input = FileHandle.standardInput.readDataToEndOfFile()
        let replies = try JSONDecoder().decode([String: String].self, from: input)
        await verifyWorkspace(replies)
        let hub = URL(string: "https://hub.example.test")!
        let reader = try HubReader(hub: hub) { request in
            let url = request.url!
            precondition(url.host == hub.host)
            if request.httpMethod == "POST" {
                precondition(url.path == "/v1/device-sessions")
                precondition(request.value(forHTTPHeaderField: "Authorization") == nil)
                let body = try JSONDecoder().decode([String: String].self, from: request.httpBody!)
                precondition(body == ["client": "ios", "label": "iPhone"])
                return (201, Data(replies["registration"]!.utf8), nil)
            }
            precondition(request.httpMethod == "GET")
            precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer synthetic-secret")
            precondition(request.value(forHTTPHeaderField: "X-Trading-Max-Session") == "ios")
            let query = URLComponents(url: url, resolvingAgainstBaseURL: false)!.queryItems ?? []
            let params = Dictionary(uniqueKeysWithValues: query.map { ($0.name, $0.value!) })
            let tag = replies[url.path + ".tag"]
            if tag != nil {
                precondition(params == ["run_id": replies["runId"]!, "detail": "summary"])
                precondition(request.value(forHTTPHeaderField: "If-None-Match") == nil)
            } else {
                precondition(params.isEmpty)
            }
            return (200, Data(replies[url.path]!.utf8), tag)
        }
        let session = try await reader.enroll()
        try await reader.validate(session)
        let removed = try HubReader(hub: hub) { _ in
            (200, Data(#"{"currentId":"\#(session.id)","sessions":[]}"#.utf8), nil)
        }
        do {
            try await removed.validate(session)
            preconditionFailure("Accepted a session missing from the active list")
        } catch HubReader.Failure.http(401) {}
        let pair = try await reader.read(session)
        let recheck = try HubReader(hub: hub) { request in
            let path = request.url!.path
            if path == "/v1/snapshots/latest" { return (200, Data(replies[path]!.utf8), nil) }
            let tag = replies[path + ".tag"]!
            precondition(request.value(forHTTPHeaderField: "If-None-Match") == tag)
            return (304, Data(), tag)
        }
        let cached = try await recheck.read(session, previous: pair)
        precondition(cached.overview.citedAccount?.totalValueGbp == 2000)
        precondition(Set(cached.holdings.holdings!.map(\.account)) == ["A", "B"])
        let denied = try HubReader(hub: hub) { _ in (401, Data(), nil) }
        do {
            _ = try await denied.read(session, previous: pair)
            preconditionFailure("Denied read returned a snapshot")
        } catch HubReader.Failure.http(401) {}
        let wrong = try HubReader(hub: hub) { request in
            let path = request.url!.path
            let other = path == "/v2/dashboard/lens/overview" ? "/v2/dashboard/lens/holdings-positions" : path
            return (200, Data(replies[other]!.utf8), nil)
        }
        do {
            _ = try await wrong.read(session)
            preconditionFailure("Accepted another view")
        } catch HubReader.Failure.inconsistentSnapshot {}
    }
}
