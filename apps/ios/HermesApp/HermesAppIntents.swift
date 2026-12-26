import AppIntents
import Foundation

struct AskHermesVoiceIntent: AppIntent {
    static var title: LocalizedStringResource = "Ask Hermes by Voice"
    static var description = IntentDescription("Open Hermes ready for voice capture on your iPhone Action Button.")
    static var openAppWhenRun: Bool = true

    func perform() async throws -> some IntentResult {
        return .result()
    }
}
