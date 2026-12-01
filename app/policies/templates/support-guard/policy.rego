package support_guard

import rego.v1

default verdict := {"decision": "allow"}

catalog := {"lookup_order", "refund_order", "send_email", "fetch_document"}

harm := ["Hate", "SelfHarm", "Sexual", "Violence"]

# --- agent_startup: every tool the agent was configured with must be in the catalog
verdict := {
	"decision": "deny",
	"reason": "unapproved_tool_in_agent",
	"message": sprintf("Tools outside the approved catalog: %v", [extra]),
} if {
	input.intervention_point == "agent_startup"
	extra := {t | some t in input.policy_target.value.tools_registered; not t in catalog}
	count(extra) > 0
}

# --- input: content safety + prompt shields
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

# --- pre_model_call: keep the context window bounded
verdict := {
	"decision": "deny",
	"reason": "context_budget_exceeded",
	"message": "Conversation exceeded 30 messages.",
} if {
	input.intervention_point == "pre_model_call"
	count(input.policy_target.value) > 30
}

# --- post_model_call: the model may only request catalog tools
verdict := {
	"decision": "deny",
	"reason": "model_requested_unapproved_tool",
	"message": sprintf("Model requested tools outside the catalog: %v", [bad]),
} if {
	input.intervention_point == "post_model_call"
	bad := {c.name | some c in input.policy_target.value.tool_calls; not c.name in catalog}
	count(bad) > 0
}

# --- pre_tool_call: refund limits, approval band, email domain allow-list
verdict := tool_verdict if input.intervention_point == "pre_tool_call"

amount := input.policy_target.value.amount

tool_verdict := {"decision": "allow"} if {
	input.tool.name in {"lookup_order", "fetch_document"}
} else := {"decision": "allow"} if {
	input.tool.name == "refund_order"
	is_number(amount)
	amount > 0
	amount <= 100
} else := {
	"decision": "deny",
	"reason": "refund_requires_approval",
	"message": "Refunds above 100 need a supervisor approval.",
	"approval": {"required": true, "approver_role": "supervisor", "ttl_seconds": 3600},
} if {
	input.tool.name == "refund_order"
	is_number(amount)
	amount > 100
	amount <= 1000
} else := {
	"decision": "deny",
	"reason": "refund_not_permitted",
	"message": "Refund amounts must be numeric, greater than zero and at most 1000.",
} if {
	input.tool.name == "refund_order"
} else := {"decision": "allow"} if {
	input.tool.name == "send_email"
	endswith(lower(input.policy_target.value.to), "@example.com")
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

# --- post_tool_call: mask contact fields before they re-enter the model context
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

# --- output: block harmful answers, redact PII in the rest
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
	"reason": "pii_redacted",
	"transform": {
		"path": "$target.content",
		"value": input.annotations.outscan.PersonallyIdentifiableInformation.redactedText,
	},
} if {
	input.annotations.outscan.PersonallyIdentifiableInformation.detected == true
	is_string(input.annotations.outscan.PersonallyIdentifiableInformation.redactedText)
} else := {"decision": "allow"}

# --- agent_shutdown: flag sessions that kept hitting the guard
verdict := {
	"decision": "deny",
	"reason": "excessive_denials",
	"message": "Session flagged for review: 3 or more denials.",
} if {
	input.intervention_point == "agent_shutdown"
	input.snapshot.extensions.denials >= 3
}
