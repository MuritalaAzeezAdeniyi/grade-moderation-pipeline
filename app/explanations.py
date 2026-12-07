import json
import os
import re
from decimal import Decimal
from typing import Any

import httpx


class ExplanationApiError(RuntimeError):
    pass


def build_facts(stat: Any, adjustments: list[Any]) -> dict:
    adjustment_facts = json.loads(adjustments[0].facts_json) if adjustments else {}
    return {
        "n": stat.n if stat else adjustment_facts.get("n"),
        "marker_mean": str(stat.mean) if stat else adjustment_facts.get("marker_mean"),
        "cohort_mean": str(stat.cohort_mean) if stat else adjustment_facts.get("cohort_mean"),
        "deviation": str(stat.deviation) if stat else adjustment_facts.get("deviation"),
        "threshold": adjustment_facts.get("threshold"),
        "adjustment_count": len(adjustments),
        "delta_values": sorted({int(row.delta) for row in adjustments}),
        "adjusted_score_values": sorted({int(row.adjusted_score) for row in adjustments}),
    }


def template_explanation(facts: dict) -> str:
    return (
        f"For this marker and subject, the marker mean is {facts['marker_mean']} versus a cohort mean of "
        f"{facts['cohort_mean']}; the deviation is {facts['deviation']} across {facts['n']} scripts. "
        f"The rule threshold is {facts['threshold']} and proposes {facts['adjustment_count']} adjustment(s)."
    )


def _extract_api_text(payload: dict) -> str:
    if isinstance(payload.get("text"), str):
        return payload["text"]
    choices = payload.get("choices")
    if choices and isinstance(choices, list):
        message = choices[0].get("message") or {}
        if isinstance(message.get("content"), str):
            return message["content"]
        if isinstance(choices[0].get("text"), str):
            return choices[0]["text"]
    raise ValueError("API response contained no generated text")


def api_explanation(facts: dict) -> str:
    api_key = os.getenv("EXPLANATION_API_KEY")
    if not api_key:
        raise RuntimeError("EXPLANATION_API_KEY is not configured")

    api_url = os.getenv("EXPLANATION_API_URL", "https://api.openai.com/v1/chat/completions")
    model = os.getenv("EXPLANATION_API_MODEL", "gpt-4o-mini")
    prompt = (
        "Draft a factual explanation using only these facts: "
        + json.dumps(facts, sort_keys=True)
        + ". Do not add any number outside these facts."
    )
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }
    response = httpx.post(api_url, headers=headers, json=payload, timeout=30.0)
    if response.status_code >= 400:
        raise ExplanationApiError(f"Explanation API returned HTTP {response.status_code}")
    return _extract_api_text(response.json())


def generate_explanation(facts: dict) -> tuple[str, str]:
    provider = os.getenv("EXPLANATION_PROVIDER", "template").strip().lower()
    if provider == "api":
        return api_explanation(facts), "api"
    return template_explanation(facts), "template"


def number_tokens(text: str) -> set[str]:
    return set(re.findall(r"(?<![\w.])-?\d+(?:\.\d+)?", text))


def facts_number_tokens(facts: dict) -> set[str]:
    tokens: set[str] = set()
    for value in facts.values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            tokens.update(number_tokens(str(value)))
        elif isinstance(value, str):
            tokens.update(number_tokens(value))
        elif isinstance(value, list):
            for item in value:
                tokens.update(number_tokens(str(item)))
    return tokens


def passes_number_check(text: str, facts: dict) -> bool:
    text_numbers = number_tokens(text)
    fact_numbers = facts_number_tokens(facts)

    try:
        text_values = {Decimal(number) for number in text_numbers}
        fact_values = {Decimal(number) for number in fact_numbers}
    except Exception:
        return False

    return text_values.issubset(fact_values)
