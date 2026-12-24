import SwiftUI
import WebKit

struct HermesRootView: View {
    @EnvironmentObject private var store: HermesURLStore

    var body: some View {
        HermesWebView(url: store.baseURL)
            .ignoresSafeArea(.container, edges: .bottom)
            .background(Color(red: 11/255, green: 12/255, blue: 14/255))
    }
}

struct HermesWebView: UIViewRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.allowsInlineMediaPlayback = true
        config.userContentController.add(context.coordinator, name: "hermesStatus")
        let web = WKWebView(frame: .zero, configuration: config)
        web.isOpaque = false
        web.backgroundColor = UIColor(red: 11/255, green: 12/255, blue: 14/255, alpha: 1)
        web.scrollView.contentInsetAdjustmentBehavior = .always
        web.load(URLRequest(url: url))
        return web
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {}

    final class Coordinator: NSObject, WKScriptMessageHandler {
        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            // Receives live goal/check updates from /home to update ActivityKit Live Activities
            guard let body = message.body as? [String: Any] else { return }
            HermesLiveActivityManager.shared.update(from: body)
        }
    }
}
