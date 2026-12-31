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
                TabView {
                    NavigationStack {
                        Overview(account: pair.overview.citedAccount)
                            .refreshable { await workspace.refresh() }
                            .toolbar {
                                Menu {
                                    Button("Lock", action: workspace.lock)
                                    Button("Forget Hub", role: .destructive) { confirmForget = true }
                                } label: {
                                    Label("Device", systemImage: "person.crop.circle")
                                }
                            }
                    }
                    .tabItem { Label("Overview", systemImage: "chart.pie") }
                    NavigationStack {
                        Holdings(rows: pair.holdings.holdings ?? [])
                            .refreshable { await workspace.refresh() }
                    }
                    .tabItem { Label("Holdings", systemImage: "list.bullet") }
                    NavigationStack {
                        Markets(quotes: workspace.quotes)
                            .task { await workspace.loadMarkets() }
                            .refreshable { await workspace.loadMarkets() }
                    }
                    .tabItem { Label("Markets", systemImage: "globe") }
                }
                .privacySensitive()
                .task {
                    while !Task.isCancelled {
                        do { try await Task.sleep(for: .seconds(20)) } catch { return }
                        await workspace.checkSession()
                    }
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
}
