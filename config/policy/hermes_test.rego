package hermes.policy_test

import rego.v1

import data.hermes.policy

test_low_risk_allowed if {
	res := policy.result with input as {
		"action": "run_tests",
		"project": "Agent-PMO",
		"device": "mac-studio",
		"actor": "operator",
	}
	res.decision == "allow"
}

test_sensitive_requires_approval if {
	res := policy.result with input as {
		"action": "worktree_merge",
		"project": "Agent-PMO",
		"device": "mac-studio",
		"actor": "jack",
	}
	res.decision == "require_approval"
}

test_agent_cannot_merge if {
	res := policy.result with input as {
		"action": "worktree_merge",
		"project": "Agent-PMO",
		"device": "mac-studio",
		"actor": "claude",
	}
	res.decision == "deny"
}

test_path_traversal_denied if {
	res := policy.result with input as {
		"action": "chat_read",
		"project": "../secrets",
		"device": "mac-studio",
		"actor": "operator",
	}
	res.decision == "deny"
}

test_unknown_action_fails_closed if {
	res := policy.result with input as {
		"action": "drop_database",
		"project": "Agent-PMO",
		"device": "mac-studio",
		"actor": "operator",
	}
	res.decision == "deny"
}
