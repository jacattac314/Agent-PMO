import SwiftUI

@main
struct HermesApp: App {
    @StateObject private var store = HermesURLStore()

    var body: some Scene {
        WindowGroup {
            HermesRootView()
                .environmentObject(store)
                .preferredColorScheme(.dark)
        }
    }
}

final class HermesURLStore: ObservableObject {
    /// Set `HermesBaseURL` in Info.plist to your hub address. Keep the real hostname out of git.
    @Published var baseURL: URL = {
        let configured = Bundle.main.object(forInfoDictionaryKey: "HermesBaseURL") as? String
        return configured.flatMap { URL(string: $0) } ?? URL(string: "http://127.0.0.1:8765/home")!
    }()
}
