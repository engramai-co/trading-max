import SwiftUI

private let pounds = Decimal.FormatStyle.Currency(code: "GBP")

struct Overview: View {
    let account: CitedAccountBalance?

    var body: some View {
        List {
            if let account {
                Section {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("Portfolio value").foregroundStyle(.secondary)
                        Text(account.totalValueGbp, format: pounds).font(.largeTitle.bold())
                    }
                    .accessibilityElement(children: .combine)
                    .listRowBackground(Color.clear)
                    if let amount = account.investedGbp { LabeledContent("Invested", value: amount, format: pounds) }
                    if let amount = account.cashGbp { LabeledContent("Cash", value: amount, format: pounds) }
                }
                if account.realizedPnlGbp != nil || account.unrealizedPnlGbp != nil {
                    Section("Profit and loss") {
                        if let amount = account.unrealizedPnlGbp { LabeledContent("Unrealised", value: amount, format: pounds) }
                        if let amount = account.realizedPnlGbp { LabeledContent("Realised", value: amount, format: pounds) }
                    }
                }
            } else {
                Text("No account balance available")
            }
        }
        .navigationTitle("Overview")
        .monospacedDigit()
    }
}

struct Holdings: View {
    let rows: [ObservedHolding]
    @Environment(\.dynamicTypeSize) private var textSize
    @State private var search = ""

    var body: some View {
        let matches = rows.filter {
            search.isEmpty || $0.name.localizedCaseInsensitiveContains(search)
                || $0.ticker.localizedCaseInsensitiveContains(search)
        }
        List {
            HStack {
                Image(systemName: "magnifyingglass")
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
                TextField(textSize.isAccessibilitySize ? "Search" : "Name or ticker", text: $search)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                    .submitLabel(.search)
                    .accessibilityLabel("Name or ticker")
                    .accessibilityAddTraits(.isSearchField)
                    .frame(minHeight: 44)
                if !search.isEmpty {
                    Button {
                        search = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .frame(minWidth: 44, minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Clear search")
                }
            }
            if matches.isEmpty { Text(search.isEmpty ? "No holdings" : "No matches") }
            ForEach(matches.indices, id: \.self) { index in
                let row = matches[index]
                DisclosureGroup {
                    LabeledContent("Quantity", value: row.quantity, format: .number)
                    LabeledContent("Cost", value: row.costGbp, format: pounds)
                    LabeledContent("Profit and loss", value: row.pnlGbp, format: pounds)
                    if let weight = row.allocationPct {
                        LabeledContent("Weight", value: weight, format: .percent.precision(.fractionLength(2)))
                    }
                } label: {
                    QuoteRow(name: row.name, detail: "\(row.ticker) · \(row.account)",
                             value: row.currentValueGbp.formatted(pounds))
                }
            }
        }
        .navigationTitle("Holdings")
    }
}

struct Markets: View {
    let quotes: [IndexQuote]?

    var body: some View {
        List {
            if let quotes {
                if quotes.isEmpty { Text("No index quotes available") }
                ForEach(quotes, id: \.index.id) { quote in
                    QuoteRow(name: quote.index.name, detail: change(quote),
                             value: quote.level?.formatted(.number.precision(.fractionLength(2))) ?? "—")
                }
            } else {
                ProgressView("Loading markets")
            }
        }
        .navigationTitle("Markets")
    }

    private func change(_ quote: IndexQuote) -> String {
        guard let move = quote.change else { return "" }
        if quote.index.kind == "volatility" {
            return move.formatted(.number.sign(strategy: .always()).precision(.fractionLength(2))) + " pts"
        }
        return move.formatted(.percent.sign(strategy: .always()).precision(.fractionLength(2)))
    }
}

private struct QuoteRow: View {
    let name: String
    let detail: String
    let value: String

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack {
                title.fixedSize()
                Spacer(minLength: 8)
                Text(value).fixedSize()
            }
            VStack(alignment: .leading) {
                title
                Text(value)
            }
        }
        .monospacedDigit()
        .accessibilityElement(children: .combine)
    }

    private var title: some View {
        VStack(alignment: .leading) {
            Text(name).font(.headline)
            if !detail.isEmpty { Text(detail).font(.subheadline).foregroundStyle(.secondary) }
        }
    }
}
