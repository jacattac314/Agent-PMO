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
    @Published var baseURL: URL = URL(string: "https://jacks-mac-studio.tail653cf4.ts.net/home")!
}
