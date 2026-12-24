# Hermes Agent PMO — Shared Deterministic Policy Bundle (Rego v1, ADR 0004)
#
# Evaluated identically on the Mac Studio hub and every worker node via `regopy`
# or `opa eval`. Default decision is strictly fail-closed (`deny`).

package hermes.policy

import rego.v1

agent_actors := {
	"claude",
	"codex",
	"gpt",
	"chatgpt",
	"gemini",
	"agy",
	"grok",
	"muse",
	"local",
	"antigravity",
	"model",
	"agent",
}

low_risk_actions := {
	"chat_read",
	"health_check",
	"run_tests",
	"pr_status_read",
	"search",
	"git_status",
	"lint_check",
	"read_audit",
	"isolated_delivery",
}

sensitive_actions := {
	"worktree_merge",
	"git_push",
	"file_write",
	"command_exec",
	"remote_dispatch_write",
	"deploy",
	"notify_external",
	"checklist_run_write",
	"aeil_apply",
	"chat_execute",
}

has_traversal(s) if {
	contains(s, "..")
}

has_traversal(s) if {
	contains(s, "/")
}

has_traversal(s) if {
	contains(s, "\\")
}

is_agent_actor if {
	lower(input.actor) in agent_actors
}

# Fail-closed default: unknown actions, malformed scope, or policy errors deny.
default result := {
	"decision": "deny",
	"rule_id": "default_fail_closed",
	"reason": "unsupported or unscoped action denied by default",
}

result := {
	"decision": "deny",
	"rule_id": "missing_scope",
	"reason": "action, project, and device are required",
} if {
	not input.action
} else := {
	"decision": "deny",
	"rule_id": "missing_scope",
	"reason": "action, project, and device are required",
} if {
	not input.project
} else := {
	"decision": "deny",
	"rule_id": "missing_scope",
	"reason": "action, project, and device are required",
} if {
	not input.device
} else := {
	"decision": "deny",
	"rule_id": "invalid_project",
	"reason": "project name contains forbidden path traversal characters",
} if {
	has_traversal(input.project)
} else := {
	"decision": "deny",
	"rule_id": "agent_self_authorization_blocked",
	"reason": "model or agent actor cannot authorize merge, push, or deploy",
} if {
	is_agent_actor
	input.action in {"worktree_merge", "git_push", "deploy"}
} else := {
	"decision": "require_approval",
	"rule_id": "sensitive_action_gate",
	"reason": sprintf("sensitive action '%s' requires explicit operator approval", [input.action]),
} if {
	input.action in sensitive_actions
} else := {
	"decision": "allow",
	"rule_id": "low_risk_allowlist",
	"reason": sprintf("low-risk action '%s' allowed outside the model", [input.action]),
} if {
	input.action in low_risk_actions
}
