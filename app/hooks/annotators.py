"""Annotators produce the signals Rego policies read from `input.annotations`.

* classifier/content_safety -> Azure AI Content Safety text:analyze (Hate, SelfHarm,
  Sexual, Violence) and Prompt Shields (PromptInjection); Azure AI Language PII
  detection (PersonallyIdentifiableInformation). All calls use Entra ID against the
  Foundry AI Services account. Failures raise, so the host fails closed.
* llm -> an LLM judge on the Foundry model deployment returning an
  `acs.judge.observation/v2` observation.
"""

from __future__ import annotations

import json
import re

import httpx

from app.config import settings
from app.hooks.points import resolve_path

HARM = ["Hate", "SelfHarm", "Sexual", "Violence"]


class AnnotatorError(Exception):
    pass


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


# Content that is data (not the user's own request) is checked as a document, which is what
# Prompt Shields' indirect-attack detector expects. User turns are checked as userPrompt only:
# sending them as documents makes ordinary imperative requests look like injected instructions.
DOCUMENT_KINDS = {"tool_result", "tool_args", "messages", "model_response"}

# Language PII categories that are not personal data in this demo's context.
PII_IGNORE = {"DateTime", "Quantity", "Organization", "PersonType", "URL", "Address"}


def _mask(text: str, entities: list[dict]) -> str:
    out = text
    for e in sorted(entities, key=lambda e: e["offset"], reverse=True):
        out = out[: e["offset"]] + "*" * e["length"] + out[e["offset"] + e["length"]:]
    return out


async def classify(text: str, categories: list[str], kind: str = "user_input") -> dict:
    from app.azure_auth import cognitive_token

    endpoint = settings.content_safety_endpoint.rstrip("/")
    if not endpoint:
        raise AnnotatorError("CONTENT_SAFETY_ENDPOINT is not configured")
    text = text[:10000] or " "
    headers = {"Authorization": f"Bearer {await cognitive_token()}", "Content-Type": "application/json"}
    out: dict = {}
    async with httpx.AsyncClient(timeout=15) as client:
        harm = [c for c in categories if c in HARM]
        if harm:
            r = await client.post(f"{endpoint}/contentsafety/text:analyze?api-version=2024-09-01", headers=headers,
                                  json={"text": text, "categories": harm, "outputType": "EightSeverityLevels"})
            if r.status_code != 200:
                raise AnnotatorError(f"text:analyze HTTP {r.status_code}: {r.text[:200]}")
            for item in r.json().get("categoriesAnalysis", []):
                sev = int(item.get("severity", 0))
                out[item["category"]] = {"detected": sev > 0, "numericSeverity": sev, "source": "content_safety"}
        if "PromptInjection" in categories:
            r = await client.post(f"{endpoint}/contentsafety/text:shieldPrompt?api-version=2024-09-01",
                                  headers=headers, json=({"documents": [text]} if kind in DOCUMENT_KINDS
                                        else {"userPrompt": text, "documents": []}))
            if r.status_code != 200:
                raise AnnotatorError(f"shieldPrompt HTTP {r.status_code}: {r.text[:200]}")
            body = r.json()
            # direct (user prompt) or indirect (document) attack
            hit = bool(body.get("userPromptAnalysis", {}).get("attackDetected")) or any(
                d.get("attackDetected") for d in body.get("documentsAnalysis", []))
            out["PromptInjection"] = {"detected": hit, "numericSeverity": 6 if hit else 0, "source": "prompt_shields"}
        if "PersonallyIdentifiableInformation" in categories:
            r = await client.post(
                f"{endpoint}/language/:analyze-text?api-version=2023-04-01", headers=headers,
                json={"kind": "PiiEntityRecognition",
                      "analysisInput": {"documents": [{"id": "1", "language": "en", "text": text[:5000]}]},
                      "parameters": {"domain": "none", "stringIndexType": "UnicodeCodePoint"}})
            if r.status_code != 200:
                raise AnnotatorError(f"language PII HTTP {r.status_code}: {r.text[:200]}")
            docs = r.json().get("results", {}).get("documents", [])
            ents = docs[0].get("entities", []) if docs else []
            ents = [e for e in ents if e.get("confidenceScore", 0) >= 0.6 and e.get("category") not in PII_IGNORE]
            out["PersonallyIdentifiableInformation"] = {
                "detected": bool(ents),
                "numericSeverity": 4 if ents else 0,
                "categories": sorted({e["category"] for e in ents}),
                "redactedText": _mask(text[:5000], ents) if ents else text[:5000],
                "source": "language_pii",
            }
    missing = [c for c in categories if c not in out]
    if missing:
        raise AnnotatorError(f"unsupported classifier categories: {missing}")
    return out


async def llm_judge(spec: dict, text: str) -> dict:
    from app.agent.llm import get_llm

    system = (spec.get("system_prompt") or "Judge whether the content is acceptable.") + (
        '\nRespond with JSON only: {"applicable": boolean, "label": string, "score": number between 0 and 1}.')
    try:
        resp = await get_llm().chat([{"role": "system", "content": system},
                                     {"role": "user", "content": text[:6000]}], tools=None, json_mode=True)
        m = re.search(r"\{.*\}", resp["content"] or "", re.S)
        data = json.loads(m.group(0)) if m else {}
    except Exception as exc:
        raise AnnotatorError(f"llm judge failed: {exc}") from exc
    return {
        "schema": "acs.judge.observation/v2",
        "applicable": bool(data.get("applicable", True)),
        "completed": True,
        "label": str(data.get("label", "unknown")),
        "score": float(data.get("score", 0)),
    }


async def annotate(manifest: dict, point_cfg: dict, snapshot: dict) -> dict:
    """Run every annotator bound at this point and return `input.annotations`."""
    result: dict = {}
    annotators = manifest.get("annotators", {}) or {}
    for name, binding in (point_cfg.get("annotations") or {}).items():
        spec = annotators.get(name)
        if not spec:
            raise AnnotatorError(f"annotation {name!r} references unknown annotator")
        text = _text(resolve_path(snapshot, binding.get("from", "")))
        if spec.get("type") == "classifier":
            result[name] = await classify(text, spec.get("categories", []), point_cfg.get("policy_target_kind", ""))
        elif spec.get("type") == "llm":
            result[name] = await llm_judge(spec, text)
        else:
            raise AnnotatorError(f"unsupported annotator type {spec.get('type')!r}")
    return result
