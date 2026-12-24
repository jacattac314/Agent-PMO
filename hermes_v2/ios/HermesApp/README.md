# Hermes iOS Shell (SwiftUI + WKWebView)

Thin native iOS wrapper around `https://jacks-mac-studio.tail653cf4.ts.net/home` with:
- `WKWebView` + safe-area handling (`HermesWebView.swift`)
- `ActivityKit` Live Activities bridge for Lock Screen / Dynamic Island status (`HermesLiveActivity.swift`)
- `AppIntents` Action Button shortcut (`HermesAppIntents.swift`)

## Build in Xcode (macOS with Xcode 15+ / iOS 17+)
1. Open Xcode -> **File -> New -> Project -> iOS App** (`HermesApp`, SwiftUI).
2. Add the 4 `.swift` files from this folder and enable **Push Notifications** + **Live Activities** (`NSSupportsLiveActivities = YES` in `Info.plist`).
3. Add `NSMicrophoneUsageDescription` in `Info.plist` for `/chat/voice` capture.
4. Build & run on your iPhone (`iphone192`) connected over Tailscale.
