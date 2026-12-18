"""Gemini CLI headless JSON and streaming message deltas."""
from .base import Event, StructuredAdapter


class GeminiCliAdapter(StructuredAdapter):
    name = "gemini"

    def build_command(self, prompt, *, review=False):
        return ["gemini", "--output-format", "stream-json", "--approval-mode",
                "plan" if review else "auto_edit", "--prompt", prompt]

    def decode_event(self, obj):
        kind = obj.get("type")
        if kind == "error" or (kind in (None, "result") and obj.get("error")) or (
                kind == "result" and obj.get("status") != "success"):
            return Event(error="Gemini CLI failure")
        if obj.get("stream") != "stderr" and obj.get("role") in (None, "assistant"):
            if kind is None and isinstance(obj.get("response"), str):
                return Event(obj["response"], assistant_stream=True)
            if kind == "message" and obj.get("role") == "assistant" and isinstance(obj.get("content"), str):
                return Event(obj["content"], assistant_stream=True)
        return Event(diagnostic=True)

    def final_response(self, objects):
        first = objects[0]
        if len(objects) == 1 and "type" not in first:
            return None, self.decode_event(first).assistant_text
        if first.get("type") != "init" or objects[-1].get("type") != "result":
            raise ValueError
        parts = []
        for obj in objects[1:]:
            kind = obj.get("type")
            event = self.decode_event(obj)
            if event.error or kind not in ("message", "tool_use", "tool_result", "result"):
                raise ValueError
            if kind == "result":
                if obj is not objects[-1]:
                    raise ValueError
                break
            if kind != "message" or obj.get("role") == "user":
                parts.clear()
            elif event.assistant_text is None:
                raise ValueError
            else:
                if obj.get("delta") is not True:
                    parts.clear()
                parts.append(event.assistant_text)
        return first.get("model"), "".join(parts)

    def usage(self, obj):
        stats = obj.get("stats", {})
        if not isinstance(stats, dict) or not isinstance(stats.get("models", {}), dict):
            raise ValueError("invalid Gemini stats")
        tokens = 0
        for model in stats.get("models", {}).values():
            if not isinstance(model, dict):
                raise ValueError("invalid Gemini model")
            if "tokens" not in model:
                tokens += self.usage_fields(model.items()).tokens
                continue
            if not isinstance(model["tokens"], dict):
                raise ValueError("invalid Gemini model tokens")
            counts = model["tokens"]
            tokens += self.usage_fields([("total_tokens", counts.get("total")),
                                         ("input_tokens", counts.get("prompt")),
                                         ("output_tokens", counts.get("candidates"))]).tokens
        return self.usage_fields([*stats.items(), ("tokens", tokens)], stats.get("duration_ms"))
