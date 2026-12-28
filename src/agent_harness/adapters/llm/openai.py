import json

import httpx

from agent_harness.ports.llm import Answer, ModelError, Proposal, Request, Verdict

ENDPOINTS = {
    "openai": ("https://api.openai.com/v1",),
    "deepseek": ("https://api.deepseek.com", "https://api.deepseek.com/v1"),
}


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def parse(choice, purpose):
    message = choice["message"]
    calls = message.get("tool_calls")
    if message.get("refusal") or message.get("function_call"):
        raise ValueError
    if calls:
        if (
            purpose != "planner"
            or len(calls) != 1
            or choice["finish_reason"] != "tool_calls"
        ):
            raise ValueError
        fn = calls[0]["function"]
        return Proposal(
            tool_call_id=calls[0].get("id"),
            name=fn["name"],
            arguments=json.loads(fn["arguments"], object_pairs_hook=_object),
        )
    if choice["finish_reason"] != "stop":
        raise ValueError
    if purpose in {"judge", "memory"}:
        return Verdict.model_validate(
            json.loads(message["content"], object_pairs_hook=_object)
        )
    return Answer(text=message["content"])


class ChatClient:
    """OpenAI and DeepSeek Chat Completions. No transport retries or redirects."""

    def __init__(
        self,
        provider,
        base_url,
        api_key,
        model,
        judge_model=None,
        *,
        transport=None,
        summary_model=None,
        memory_model=None,
    ):
        if (
            base_url not in ENDPOINTS.get(provider, ())
            or not api_key.strip()
            or not api_key.isascii()
            or not api_key.isprintable()
            or api_key != api_key.strip()
            or not model.strip()
        ):
            raise ValueError("invalid provider configuration")
        self.url = base_url + "/chat/completions"
        self.models = {
            "planner": model,
            "judge": judge_model or model,
            "summary": summary_model or model,
            "memory": memory_model or judge_model or model,
        }
        self.http = httpx.AsyncClient(
            headers={"Authorization": "Bearer " + api_key},
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    async def complete(self, request: Request):
        body = {
            "model": self.models[request.purpose],
            "messages": request.messages,
            "max_tokens": request.max_tokens,
            "stream": False,
        }
        if request.purpose in {"judge", "memory", "summary"}:
            body["response_format"] = {"type": "json_object"}
        elif request.tools:
            body["tools"] = list(request.tools)
        try:
            async with self.http.stream(
                "POST", self.url, json=body, timeout=request.timeout
            ) as response:
                code = response.status_code
                if code == 429:
                    raise ModelError("rate")
                if code >= 500 or code == 408:
                    raise ModelError("transient")
                if code != 200:
                    raise ModelError("auth" if code in (401, 403) else "provider")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 262144:
                        raise ModelError("format")
                return parse(
                    json.loads(data, object_pairs_hook=_object)["choices"][0],
                    request.purpose,
                )
        except httpx.HTTPError:
            kind = "transient"
        except (
            KeyError,
            ValueError,
            TypeError,
            IndexError,
            AttributeError,
            RecursionError,
        ):
            kind = "format"
        # Raise outside the handler so a malformed response cannot escape in the exception chain.
        raise ModelError(kind)

    async def aclose(self):
        await self.http.aclose()
