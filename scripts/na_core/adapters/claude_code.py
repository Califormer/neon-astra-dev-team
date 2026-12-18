"""Claude Code print mode. Only the terminal result contains the final answer."""
from .base import Event, StructuredAdapter, _parse_token_val


class ClaudeCodeAdapter(StructuredAdapter):
    name = "claude"

    def build_command(self, prompt, *, review=False):
        return ["claude", "--print", "--verbose", "--output-format", "stream-json",
                "--no-session-persistence", "--permission-mode", "plan" if review else "acceptEdits",
                "--", prompt]

    def decode_event(self, obj):
        if obj.get("type") != "result":
            return Event(diagnostic=True)
        if (obj.get("subtype") != "success" or obj.get("is_error", False) is not False
                or obj.get("parent_tool_use_id") or obj.get("stream") == "stderr" or obj.get("role") in ("tool", "user", "system")
                or not isinstance(obj.get("result"), str)):
            return Event(error="invalid Claude result")
        return Event(obj["result"], assistant_stream=True)

    def final_response(self, objects):
        model = None
        for obj in objects[:-1]:
            if obj.get("type") not in ("system", "assistant", "user", "stream_event",
                                       "tool_progress", "tool_use_summary", "rate_limit_event"):
                raise ValueError
            if obj.get("type") == "system" and obj.get("subtype") == "init":
                model = obj.get("model")
            if obj.get("type") == "assistant" and not obj.get("parent_tool_use_id"):
                message = obj.get("message")
                if isinstance(message, dict):
                    model = message.get("model") or model
        result = objects[-1]
        models = result.get("modelUsage")
        if not model and isinstance(models, dict) and len(models) == 1:
            model = next(iter(models))
        return model, self.decode_event(result).assistant_text

    def usage(self, obj):
        data = obj.get("usage", {})
        if not isinstance(data, dict):
            raise ValueError("invalid Claude usage")
        counts = dict(data)
        counts["input_tokens"] = sum(_parse_token_val(data.get(key)) or 0 for key in
                                     ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        return self.usage_fields([*counts.items(), ("cost_usd", obj.get("total_cost_usd"))],
                                 obj.get("duration_ms"))
