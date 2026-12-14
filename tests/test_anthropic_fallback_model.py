"""Tier 1 Anthropic fallback: default model, and no `temperature` for Claude 5
models (they reject it with a 400). Each case imports agent.py in a fresh
interpreter, since the fallback chain is built at import time."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PROBE = """
import json, agent
provider, llm = agent._fallback_specs[0]
print(json.dumps({"provider": provider, "model": llm.model, "temperature": llm.temperature}))
"""


def _fallback(**env: str) -> dict:
    run_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ANTHROPIC_", "OPENAI_", "OPENROUTER_", "PRIMARY_PROVIDER"))
    }
    run_env.update(
        PRIMARY_PROVIDER="anthropic",
        ANTHROPIC_API_KEY="test-key",
        ANTHROPIC_MODEL="claude-opus-4-5",
        LLM_TEMPERATURE="0.2",
        **env,
    )
    result = subprocess.run(
        [sys.executable, "-c", PROBE], cwd=ROOT, env=run_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_default_fallback_is_sonnet_5_5_without_temperature():
    assert _fallback() == {"provider": "anthropic", "model": "claude-sonnet-5-5", "temperature": None}


def test_older_fallback_model_keeps_temperature():
    assert _fallback(ANTHROPIC_FALLBACK_MODEL="claude-sonnet-4-6")["temperature"] == 0.2
