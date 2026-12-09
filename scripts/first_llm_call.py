"""RCA-4: send 20 log lines around the incident to the LLM (via OpenRouter) and print a summary.

Needs OPENROUTER_API_KEY in the environment or in <repo>/.env; LLM_MODEL optionally picks the model.
Run: uv run python scripts/first_llm_call.py
"""

import sys

from rca.config import ConfigError, get_settings
from rca.core import llm

SYSTEM_PROMPT = (
    "You are an SRE reviewing application logs. "
    "Summarize what happened in 3-5 short bullet points (under 150 words total): "
    "what failed, when it started, which services were affected, and the most likely cause. "
    "Use only what is in the logs; say so if something is unclear."
)


def pick_lines(lines, n=20, before=5):
    """n lines starting a few lines before the first ERROR (or the start of the file if none)."""
    first_error = next((i for i, line in enumerate(lines) if " ERROR " in line), before)
    start = max(0, first_error - before)
    return lines[start:start + n]


def main():
    try:
        settings = get_settings()
    except ConfigError as e:
        sys.exit(str(e))
    excerpt = "\n".join(pick_lines(settings.log_file.read_text().splitlines()))
    try:
        reply = llm.complete(SYSTEM_PROMPT, f"<logs>\n{excerpt}\n</logs>", settings=settings)
    except llm.LLMError as e:
        sys.exit(str(e))
    print(f"[{reply.model}: {reply.tokens_in} tokens in, {reply.tokens_out} out]\n", file=sys.stderr)
    print(reply.text)


if __name__ == "__main__":
    main()
