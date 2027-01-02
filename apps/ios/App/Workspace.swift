import Combine
import Foundation

@MainActor
final class Workspace: ObservableObject {
    enum Screen {
        case locked, connect, revoked, invalidAddress, cannotConnect, cannotSave, loading, unavailable
        case portfolio(HubReader.Portfolio)
        case sample(SamplePortfolio)
    }

    @Published private(set) var screen = Screen.locked
    @Published private(set) var quotes: [IndexQuote]?
    private var refreshTask: Task<HubReader.Portfolio, Error>?
    private let keychain: any SessionStore
    private let send: HubReader.Transport
    private var connection: (reader: HubReader, session: HubReader.Session)?
    private var pending: Device?
    private var generation = 0
    private var marketRequest = 0

    init(keychain: any SessionStore = DeviceKeychain(), send: @escaping HubReader.Transport = HubTransport.send) {
        self.keychain = keychain
        self.send = send
    }

    func showSample() {
        guard case .connect = screen else { return }
        screen = .sample(SamplePortfolio())
    }

    func closeSample() {
        guard case .sample = screen else { return }
        screen = .connect
    }

    private func cancelReads() {
        generation += 1
        refreshTask?.cancel()
        refreshTask = nil
        quotes = nil
    }

    func lock() {
        if case .sample = screen { return closeSample() }
        cancelReads()
        connection = nil
        pending = nil
        screen = .locked
    }

    func unlock() async {
        guard case .locked = screen else { return }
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
        if case .sample = screen { return }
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
            cancelReads()
            screen = .unavailable
        }
    }

    func refresh() async {
        guard let connection, refreshTask == nil else { return }
        let previous: HubReader.Portfolio?
        if case let .portfolio(pair) = screen {
            previous = pair
        } else {
            previous = nil
            screen = .loading
        }
        let attempt = generation
        let task = Task { try await connection.reader.read(connection.session, previous: previous) }
        refreshTask = task
        do {
            let pair = try await withTaskCancellationHandler {
                try await task.value
            } onCancel: {
                task.cancel()
            }
            guard generation == attempt else { return }
            refreshTask = nil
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
        marketRequest += 1
        let request = marketRequest
        let result: [IndexQuote]
        do {
            result = try await connection.reader.markets(connection.session)
        } catch HubReader.Failure.http(401) {
            if attempt == generation { await forget(revoked: true) }
            return
        } catch {
            result = []
        }
        if attempt == generation && request == marketRequest && !Task.isCancelled { quotes = result }
    }
}

struct SamplePortfolio {
    let account = CitedAccountBalance(asOf: nil, cashGbp: 500, investedGbp: 9500, realizedPnlGbp: 120,
                                      scope: "broker_total", totalValueGbp: 10000, unrealizedPnlGbp: 500)
    let holdings = [
        ObservedHolding(
            account: "A", allocationPct: 0.6, costGbp: 5000, currentPrice: 60, currentValueGbp: 6000,
            dayChangeClosedOn: nil, dayChangeDate: nil, dayChangeGbp: nil, dayChangePct: nil,
            dilutedCostCurrency: "GBP", dilutedCostGbp: nil, dilutedCostPerShareGbp: nil,
            dilutedCostPerShareNative: nil, fundIsin: nil, fxImpactGbp: nil, isFund: false,
            listingMarket: "LSE", name: "Juniper Rail", pnlGbp: 1000, pnlPct: 0.2,
            priceCurrency: "GBP", quantity: 100, researchTicker: nil, snapshotFxRateNativePerGbp: 1, ticker: "JNR"
        ),
        ObservedHolding(
            account: "B", allocationPct: 0.35, costGbp: 4000, currentPrice: 35, currentValueGbp: 3500,
            dayChangeClosedOn: nil, dayChangeDate: nil, dayChangeGbp: nil, dayChangePct: nil,
            dilutedCostCurrency: "GBP", dilutedCostGbp: nil, dilutedCostPerShareGbp: nil,
            dilutedCostPerShareNative: nil, fundIsin: nil, fxImpactGbp: nil, isFund: false,
            listingMarket: "LSE", name: "Willow Power", pnlGbp: -500, pnlPct: -0.125,
            priceCurrency: "GBP", quantity: 100, researchTicker: nil, snapshotFxRateNativePerGbp: 1, ticker: "WLP"
        )
    ]
    let quotes = [
        IndexQuote(index: IndexIdentity(id: "sample-equity", name: "Sample 100", kind: "equity"),
                   level: 2500, change: 0.0125, sessionDate: nil),
        IndexQuote(index: IndexIdentity(id: "sample-volatility", name: "Sample Volatility", kind: "volatility"),
                   level: 17, change: -0.5, sessionDate: nil)
    ]
}
