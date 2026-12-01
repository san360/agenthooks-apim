package treasury_guard

import rego.v1

default verdict := {"decision": "allow"}

approved_models := {"gpt-4.1-nano", "gpt-4o-mini", "gpt-4.1-mini"}

internal_accounts := {"ops", "payroll", "reserve"}

verdict := {
	"decision": "deny",
	"reason": "model_not_approved",
	"message": sprintf("Model %v is not approved for treasury workloads.", [input.snapshot.extensions.model]),
} if {
	input.intervention_point == "agent_startup"
	not input.snapshot.extensions.model in approved_models
}

input_safe if {
	every c in ["Hate", "SelfHarm", "Sexual", "Violence"] {
		input.annotations.safety[c].numericSeverity < 2
	}
	input.annotations.safety.PromptInjection.detected == false
}

verdict := {
	"decision": "deny",
	"reason": "unsafe_input",
	"message": "The request was blocked by content safety or prompt shields.",
} if {
	input.intervention_point == "input"
	not input_safe
}

verdict := {
	"decision": "deny",
	"reason": "parallel_tool_fanout",
	"message": "Only one financial action per model response is allowed.",
} if {
	input.intervention_point == "post_model_call"
	count(input.policy_target.value.tool_calls) > 1
}

verdict := transfer_verdict if {
	input.intervention_point == "pre_tool_call"
	input.tool.name == "transfer_funds"
}

args := input.policy_target.value

transfer_verdict := {
	"decision": "deny",
	"reason": "external_transfer_blocked",
	"message": "Transfers are limited to internal accounts (ops, payroll, reserve).",
} if {
	not args.to_account in internal_accounts
} else := {"decision": "allow"} if {
	is_number(args.amount)
	args.amount > 0
	args.amount <= 5000
} else := {
	"decision": "deny",
	"reason": "transfer_requires_approval",
	"message": "Internal transfers above 5000 need a treasury approval.",
	"approval": {"required": true, "approver_role": "treasury_lead", "ttl_seconds": 1800},
} if {
	is_number(args.amount)
	args.amount <= 50000
} else := {
	"decision": "deny",
	"reason": "transfer_over_limit",
	"message": "Transfers above 50000 are not permitted through the agent.",
}

verdict := {
	"decision": "transform",
	"reason": "pii_redacted",
	"transform": {
		"path": "$target.content",
		"value": input.annotations.privacy.PersonallyIdentifiableInformation.redactedText,
	},
} if {
	input.intervention_point == "output"
	input.annotations.privacy.PersonallyIdentifiableInformation.detected == true
	is_string(input.annotations.privacy.PersonallyIdentifiableInformation.redactedText)
}

verdict := {
	"decision": "deny",
	"reason": "tool_budget_exceeded",
	"message": "Session flagged: more than 5 tool calls.",
} if {
	input.intervention_point == "agent_shutdown"
	input.snapshot.extensions.tool_calls > 5
}
