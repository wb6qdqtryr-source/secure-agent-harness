# Project Rules
- Language & Stack: Python 3.11+, FastAPI, Pydantic v2, asyncio, pytest. Do NOT use LangChain, LangGraph, or TypeScript.
- Architecture: Clean modular layout under `src/` and `tests/`.
- Testing: Every milestone must include runnable `pytest` tests that pass completely offline using Mock/Fake LLM clients (no external network calls in tests).
- Security: Never hardcode API keys; load from environment variables (`.env.example` only). Strict Pydantic validation (`extra="forbid"`) on all tool inputs.
