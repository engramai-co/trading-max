import SwiftUI

@main
struct TradingMax: App {
    @Environment(\.scenePhase) private var phase
    @StateObject private var workspace = Workspace()

    var body: some Scene {
        WindowGroup {
            ReaderView(workspace: workspace)
                .task { await workspace.unlock() }
                .opacity(phase == .active ? 1 : 0)
                .accessibilityHidden(phase != .active)
                .onChange(of: phase) { value in
                    if value == .background {
                        workspace.lock()
                    } else if value == .inactive, case .portfolio = workspace.screen {
                        workspace.lock()
                    }
                }
        }
    }
}

struct ReaderView: View {
    @ObservedObject var workspace: Workspace
    @State private var address = ""
    @State private var confirmForget = false

    var body: some View {
        Group {
            switch workspace.screen {
            case let .portfolio(pair):
                tabs(
                    overview: Overview(account: pair.overview.citedAccount)
                        .refreshable { await workspace.refresh() }
                        .toolbar {
                            Menu {
                                Button("Lock", action: workspace.lock)
                                Button("Forget Hub", role: .destructive) { confirmForget = true }
                            } label: {
                                Label("Device", systemImage: "person.crop.circle")
                            }
                        },
                    holdings: Holdings(rows: pair.holdings.holdings ?? [])
                        .refreshable { await workspace.refresh() },
                    markets: Markets(quotes: workspace.quotes)
                        .task { await workspace.loadMarkets() }
                        .refreshable { await workspace.loadMarkets() }
                )
                .privacySensitive()
                .task {
                    while !Task.isCancelled {
                        do { try await Task.sleep(for: .seconds(20)) } catch { return }
                        await workspace.checkSession()
                    }
                }
            case let .sample(sample):
                VStack(spacing: 0) {
                    HStack {
                        Text("Sample data").font(.headline)
                        Spacer()
                        Button(action: workspace.closeSample) {
                            Text("Done").frame(minWidth: 44, minHeight: 44).contentShape(Rectangle())
                        }
                    }
                    .padding(.horizontal)
                    tabs(overview: Overview(account: sample.account),
                         holdings: Holdings(rows: sample.holdings),
                         markets: Markets(quotes: sample.quotes))
                }
            case .locked:
                Button("Unlock Trading Max") { Task { await workspace.unlock() } }
                    .buttonStyle(.borderedProminent)
            case .loading:
                ProgressView("Opening Trading Max")
            case .unavailable:
                VStack(spacing: 20) {
                    Text("Portfolio unavailable").font(.headline)
                    Button("Retry") { Task { await workspace.refresh() } }
                        .buttonStyle(.borderedProminent)
                    Button("Forget Hub", role: .destructive) { confirmForget = true }
                }
            default:
                NavigationStack {
                    Form {
                        Section {
                            TextField("https://hub.example", text: $address)
                                .accessibilityLabel("Hub address")
                                .keyboardType(.URL)
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                            Button("Connect") { Task { await workspace.connect(address) } }
                                .disabled(address.isEmpty)
                        } header: {
                            Text("Private Hub")
                        } footer: {
                            switch workspace.screen {
                            case .revoked: Text("Your session ended. Connect again to register this iPhone.")
                            case .invalidAddress: Text("Enter the private HTTPS web address without a path or credentials.")
                            case .cannotConnect: Text("Couldn’t connect. Check the Hub address.")
                            case .cannotSave: Text("Couldn’t save the session in Keychain. Check your iPhone passcode and try again.")
                            default: EmptyView()
                            }
                        }
                        if case .connect = workspace.screen {
                            Section {
                                Button("Explore sample portfolio", action: workspace.showSample)
                            }
                        }
                    }
                    .navigationTitle("Trading Max")
                }
            }
        }
        .confirmationDialog("Forget this Hub on your iPhone?", isPresented: $confirmForget, titleVisibility: .visible) {
            Button("Forget Hub", role: .destructive) {
                address = ""
                Task { await workspace.forget() }
            }
        } message: {
            Text("This removes the saved session here. Revoke it separately on another device.")
        }
    }

    private func tabs(overview: some View, holdings: some View, markets: some View) -> some View {
        TabView {
            NavigationStack { overview }
                .tabItem { Label("Overview", systemImage: "chart.pie") }
            NavigationStack { holdings }
                .tabItem { Label("Holdings", systemImage: "list.bullet") }
            NavigationStack { markets }
                .tabItem { Label("Markets", systemImage: "globe") }
        }
    }
}
