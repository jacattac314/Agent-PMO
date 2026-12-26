# Hermes iOS Shell (SwiftUI + WKWebView)

Thin native iOS wrapper around `https://<hub-host>.<tailnet>.ts.net/home` with:

- `WKWebView` + safe-area handling (`HermesWebView.swift`)
- `ActivityKit` Live Activities bridge for Lock Screen / Dynamic Island status (`HermesLiveActivity.swift`)
- `AppIntents` Action Button shortcut (`HermesAppIntents.swift`)

## Build in Xcode (macOS with Xcode 15+ / iOS 17+)

1. Open Xcode -> **File -> New -> Project -> iOS App** (`HermesApp`, SwiftUI).
2. Add the 4 `.swift` files from this folder and enable **Push Notifications** + **Live Activities** (`NSSupportsLiveActivities = YES` in `Info.plist`).
3. Add `NSMicrophoneUsageDescription` in `Info.plist` for `/chat/voice` capture.
4. Add a `HermesBaseURL` string in `Info.plist` with your hub address, such as `https://<hub-host>.<tailnet>.ts.net/home`. Do not commit the real hostname.
5. Build & run on your iPhone connected over Tailscale.
