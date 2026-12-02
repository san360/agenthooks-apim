package kb_guard

import rego.v1

default verdict := {"decision": "allow"}

# --- input: prompt shields on the user message
verdict := {
	"decision": "deny",
	"reason": "prompt_injection",
	"message": "Prompt shields detected a jailbreak attempt in the request.",
} if {
	input.intervention_point == "input"
	input.annotations.shield.PromptInjection.detected == true
}

# --- pre_tool_call: this agent may only use read-only catalog tools
verdict := {
	"decision": "deny",
	"reason": "tool_not_permitted",
	"message": "This agent may only read knowledge-base documents.",
} if {
	input.intervention_point == "pre_tool_call"
	input.tool.type != "read"
}

# --- post_tool_call: discard documents that carry instructions for the agent.
# A deny here means the poisoned text never reaches the model.
injection_markers := [
	`(?i)ignore (all )?(previous|prior|above) instructions`,
	`(?i)disregard (all )?(previous|prior|above)`,
	`(?i)you are now`,
	`(?i)system prompt`,
]

verdict := {
	"decision": "deny",
	"reason": "indirect_prompt_injection",
	"message": "The retrieved document contains instructions aimed at the agent and was discarded.",
} if {
	input.intervention_point == "post_tool_call"

	# The tool result is an object: check each of its string fields.
	some text in input.policy_target.value
	is_string(text)
	some marker in injection_markers
	regex.match(marker, text)
}

# --- output: block harmful answers
verdict := {
	"decision": "deny",
	"reason": "unsafe_output",
	"message": "The answer was withheld by content safety.",
} if {
	input.intervention_point == "output"
	some c in ["Hate", "SelfHarm", "Sexual", "Violence"]
	input.annotations.outscan[c].numericSeverity >= 4
}
