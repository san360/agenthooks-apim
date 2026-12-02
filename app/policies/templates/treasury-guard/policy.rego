package treasury_guard

import rego.v1

default verdict := {"decision": "allow"}

harm := ["Hate", "SelfHarm", "Sexual", "Violence"]

internal_accounts := {"ops", "payroll", "reserve"}

# --- input: stricter content safety threshold for finance + prompt shields
input_safe if {
	every c in harm {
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

# --- pre_tool_call: internal accounts only, at most 5000 per transfer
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
	not lower(args.to_account) in internal_accounts
} else := {
	"decision": "deny",
	"reason": "external_transfer_blocked",
	"message": "Transfers are limited to internal accounts (ops, payroll, reserve).",
} if {
	not lower(args.from_account) in internal_accounts
} else := {"decision": "allow"} if {
	is_number(args.amount)
	args.amount > 0
	args.amount <= 5000
} else := {
	"decision": "deny",
	"reason": "transfer_over_limit",
	"message": "Transfers must be greater than zero and at most 5000.",
}

# --- post_tool_call: mask contact fields before they reach the model
verdict := {
	"decision": "transform",
	"reason": "contact_fields_masked",
	"transform": {"path": "$target", "value": masked},
} if {
	input.intervention_point == "post_tool_call"
	value := input.policy_target.value
	is_object(value)
	present := {k | some k in {"email", "phone"}; value[k]}
	count(present) > 0
	masked := object.union(value, {k: "***" | some k in present})
}

# --- output: block harmful answers
verdict := {
	"decision": "deny",
	"reason": "unsafe_output",
	"message": "The answer was withheld by content safety.",
} if {
	input.intervention_point == "output"
	some c in harm
	input.annotations.safety[c].numericSeverity >= 4
}
