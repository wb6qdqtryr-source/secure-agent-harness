import json
import logging
import os
from pathlib import Path
from uuid import UUID

from .adapters.llm.demo import DemoClient
from .adapters.llm.openai import ChatClient
from .api.app import build_app
from .runtime.service import Harness


def create_app():
    for logger in ("httpx", "httpcore"):
        logging.getLogger(logger).setLevel(logging.WARNING)
    if os.getenv("LLM_PROVIDER") == "mock":
        data = Path(os.getenv("HARNESS_DATA_DIR", ".harness")).resolve() / "mock"
        return build_app(Harness(data, DemoClient()), {}, mock=True)
    try:
        if not os.getenv("HARNESS_DATA_DIR"):
            raise ValueError
        keys = {
            UUID(uid): key
            for uid, key in json.loads(os.environ["HARNESS_API_KEYS"]).items()
        }
        secret = os.environ["LLM_API_KEY"]
        client = ChatClient(
            os.environ["LLM_PROVIDER"],
            os.environ["LLM_BASE_URL"].rstrip("/"),
            secret,
            os.environ["LLM_MODEL"],
            os.getenv("JUDGE_MODEL"),
            summary_model=os.getenv("SUMMARY_MODEL"),
            memory_model=os.getenv("MEMORY_MODEL"),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RuntimeError("invalid harness configuration") from None
    data = Path(os.getenv("HARNESS_DATA_DIR", ".harness")).resolve()
    harness = Harness(data, client, secrets=[secret])
    return build_app(harness, keys, close_client=client.aclose)
