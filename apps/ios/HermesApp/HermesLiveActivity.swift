import Foundation
#if canImport(ActivityKit)
import ActivityKit
import SwiftUI
import WidgetKit

struct HermesGoalAttributes: ActivityAttributes {
    public struct ContentState: Codable, Hashable {
        var stage: String
        var agent: String
        var checksLabel: String
    }
    var goalTitle: String
}
#endif

final class HermesLiveActivityManager {
    static let shared = HermesLiveActivityManager()
    private init() {}

    func update(from payload: [String: Any]) {
        #if canImport(ActivityKit)
        let title = (payload["goal"] as? String) ?? "Hermes Goal"
        let stage = (payload["stage"] as? String) ?? "Working"
        let agent = (payload["agent"] as? String) ?? "local"
        let checks = (payload["checksLabel"] as? String) ?? "Running"
        Task {
            let state = HermesGoalAttributes.ContentState(stage: stage, agent: agent, checksLabel: checks)
            if let existing = Activity<HermesGoalAttributes>.activities.first {
                await existing.update(ActivityContent(state: state, staleDate: nil))
            } else if ActivityAuthorizationInfo().areActivitiesEnabled {
                _ = try? Activity.request(
                    attributes: HermesGoalAttributes(goalTitle: title),
                    content: ActivityContent(state: state, staleDate: nil)
                )
            }
        }
        #endif
    }
}
