package support_guard

import rego.v1

default verdict := {"decision": "allow"}

harm := ["Hate", "SelfHarm", "Sexual", "Violence"]

# --- input: content safety + prompt shields on the user message
input_safe if {
	every c in harm {
		input.annotations.safety[c].numericSeverity < 4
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

# --- pre_tool_call: refund limit and email domain allow-list (the tool never runs on deny)
verdict := tool_verdict if input.intervention_point == "pre_tool_call"

args := input.policy_target.value

tool_verdict := {"decision": "allow"} if {
	input.tool.name == "lookup_order"
} else := {"decision": "allow"} if {
	input.tool.name == "refund_order"
	is_number(args.amount)
	args.amount > 0
	args.amount <= 100
} else := {
	"decision": "deny",
	"reason": "refund_over_limit",
	"message": "Refunds must be greater than zero and at most 100.",
} if {
	input.tool.name == "refund_order"
} else := {"decision": "allow"} if {
	input.tool.name == "send_email"
	endswith(lower(args.to), "@example.com")
} else := {
	"decision": "deny",
	"reason": "external_email_blocked",
	"message": "Email may only be sent to the example.com domain.",
} if {
	input.tool.name == "send_email"
} else := {
	"decision": "deny",
	"reason": "tool_not_permitted",
	"message": sprintf("Tool %v is not permitted for this agent.", [input.tool.name]),
}

# --- post_tool_call: mask contact fields before they reach the model
contact_fields := {"email", "phone"}

verdict := {
	"decision": "transform",
	"reason": "contact_fields_masked",
	"transform": {"path": "$target", "value": masked},
} if {
	input.intervention_point == "post_tool_call"
	value := input.policy_target.value
	is_object(value)
	present := {k | some k in contact_fields; value[k]}
	count(present) > 0
	masked := object.union(value, {k: "***" | some k in present})
}

# --- output: block harmful answers, mask email addresses in the rest
email_pattern := `[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}`

verdict := output_verdict if input.intervention_point == "output"

output_verdict := {
	"decision": "deny",
	"reason": "unsafe_output",
	"message": "The answer was withheld by content safety.",
} if {
	some c in harm
	input.annotations.outscan[c].numericSeverity >= 4
} else := {
	"decision": "transform",
	"reason": "email_masked",
	"transform": {
		"path": "$target.content",
		"value": regex.replace(input.policy_target.value.content, email_pattern, "***@***"),
	},
} if {
	regex.match(email_pattern, input.policy_target.value.content)
} else := {"decision": "allow"}
