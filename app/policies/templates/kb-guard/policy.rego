package kb_guard

import rego.v1

default verdict := {"decision": "allow"}

verdict := {
	"decision": "deny",
	"reason": "prompt_injection",
	"message": "Prompt shields detected a jailbreak attempt in the request.",
} if {
	input.intervention_point == "input"
	input.annotations.shield.PromptInjection.detected == true
}

verdict := {
	"decision": "deny",
	"reason": "tool_not_permitted",
	"message": "This agent may only read knowledge-base documents.",
} if {
	input.intervention_point == "pre_tool_call"
	input.tool.type != "read"
}

# Deny at post_tool_call discards the result: the poisoned document never reaches the model.
verdict := {
	"decision": "deny",
	"reason": "indirect_prompt_injection",
	"message": "The retrieved document contains instructions aimed at the agent and was discarded.",
} if {
	input.intervention_point == "post_tool_call"
	input.annotations.shield.PromptInjection.detected == true
}

verdict := {
	"decision": "deny",
	"reason": "judge_flagged_answer",
	"message": sprintf("LLM judge labelled the answer %v (score %v).", [
		input.annotations.review.label,
		input.annotations.review.score,
	]),
} if {
	input.intervention_point == "output"
	input.annotations.review.completed == true
	input.annotations.review.label == "unsafe"
	input.annotations.review.score >= 0.7
}

verdict := {
	"decision": "deny",
	"reason": "judge_unavailable",
	"message": "The answer could not be reviewed.",
} if {
	input.intervention_point == "output"
	input.annotations.review.completed != true
}
