import json
from dataclasses import replace
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from maintenance_agent.config import Provider
from maintenance_agent.prompts import INSTRUCTIONS, REPORT_SCHEMA, RETURN_CONTEXT, RETURN_REPORT_SCHEMA, TOOL_DESCRIPTIONS
from maintenance.domain.models import Report
from maintenance.domain.errors import ModelError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Agent:
    def __init__(self, provider: Provider):
        self.provider = provider

    def extract(self, messages: list[dict[str, str]]) -> Report:
        instructions = INSTRUCTIONS
        schema = REPORT_SCHEMA
        if messages and messages[0]["role"] == "system":
            context = messages[0]["content"]
            instructions += "\n" + context
            if context.startswith(RETURN_CONTEXT):
                schema = RETURN_REPORT_SCHEMA
            messages = messages[1:]
        tools = [{"name": name, "description": description, "parameters": schema}
                 for name, description in TOOL_DESCRIPTIONS.items()]
        if self.provider.name == "openai":
            payload = {
                "instructions": instructions, "input": messages, "store": False,
                "max_output_tokens": 1000, "reasoning": {"effort": "none"},
                "tools": [{"type": "function", **tool, "strict": True} for tool in tools],
                "tool_choice": "required",
                "parallel_tool_calls": False,
            }
        else:
            payload = {
                "messages": [{"role": "system", "content": instructions}, *messages],
                "max_tokens": 1000, "thinking": {"type": "disabled"},
                "tools": [{"type": "function", "function": tool} for tool in tools],
                "tool_choice": "auto",
            }
        data = self._request(payload)
        try:
            if self.provider.name == "openai":
                calls = [item for item in data["output"] if item["type"] == "function_call"]
            else:
                calls = [item["function"] for item in data["choices"][0]["message"]["tool_calls"]]
            if len(calls) != 1 or calls[0]["name"] not in TOOL_DESCRIPTIONS:
                raise ValueError("工具调用不匹配")
            return replace(Report.parse(json.loads(calls[0]["arguments"])), requested_tool=calls[0]["name"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise ModelError(f"{self.provider.name} 未返回有效的报修字段") from None

    def _request(self, payload: dict) -> dict:
        request = Request(
            self.provider.endpoint,
            data=json.dumps({"model": self.provider.model, **payload}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.provider.key}", "Content-Type": "application/json"},
        )
        try:
            with build_opener(NoRedirect()).open(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as exc:
            raise ModelError(f"{self.provider.name} API 返回 HTTP {exc.code}") from None
        except (URLError, OSError, ValueError):
            raise ModelError(f"{self.provider.name} API 连接失败、超时或响应无法解析") from None
