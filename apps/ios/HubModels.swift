import Foundation

struct DeviceRegistration: Encodable {
    let client: String
    let label: String
}

struct IssuedSession: Decodable {
    let client: String
    let createdAt: String
    let expiresAt: String
    let id: String
    let label: String
    let token: String
}

struct DeviceSession: Decodable {
    let client: String
    let createdAt: String
    let expiresAt: String
    let id: String
    let label: String
}

struct ActiveSessions: Decodable {
    let currentId: String
    let sessions: [DeviceSession]
}

struct SnapshotManifest: Decodable {
    let runId: String
    let createdAt: String
}

struct DashboardLensV2: Decodable {
    let runId: String
    let view: String
    let generatedAt: String
    let brokerAsOf: String
    let citedAccount: CitedAccountBalance?
    let holdings: [ObservedHolding]?
    let positionAsOf: [String: String?]?
    let totalInvestedGbp: Decimal?
    let totalUnrealizedPnlGbp: Decimal?
}

struct CitedAccountBalance: Decodable {
    let asOf: String?
    let cashGbp: Decimal?
    let investedGbp: Decimal?
    let realizedPnlGbp: Decimal?
    let scope: String
    let totalValueGbp: Decimal
    let unrealizedPnlGbp: Decimal?
}

struct ObservedHolding: Decodable {
    let account: String
    let allocationPct: Decimal?
    let costGbp: Decimal
    let currentPrice: Decimal
    let currentValueGbp: Decimal
    let dayChangeClosedOn: String?
    let dayChangeDate: String?
    let dayChangeGbp: Decimal?
    let dayChangePct: Decimal?
    let dilutedCostCurrency: String
    let dilutedCostGbp: Decimal?
    let dilutedCostPerShareGbp: Decimal?
    let dilutedCostPerShareNative: Decimal?
    let fundIsin: String?
    let fxImpactGbp: Decimal?
    let isFund: Bool
    let listingMarket: String?
    let name: String
    let pnlGbp: Decimal
    let pnlPct: Decimal
    let priceCurrency: String
    let quantity: Decimal
    let researchTicker: String?
    let snapshotFxRateNativePerGbp: Decimal?
    let ticker: String
}

struct IndexMarket: Decodable {
    let scope: String
    let quotes: [IndexQuote]
}

struct IndexQuote: Decodable {
    let index: IndexIdentity
    let level: Decimal?
    let change: Decimal?
    let sessionDate: String?
}

struct IndexIdentity: Decodable {
    let id: String
    let name: String
    let kind: String
}
