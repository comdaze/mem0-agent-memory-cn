"""让 mem0 的 aws_bedrock LLM 对所有模型都走 Bedrock Converse API。

mem0 2.x 的 AWSBedrockLLM 只对 anthropic / minimax / amazon nova 用 Converse,
其他提供方 (deepseek, qwen, openai gpt-oss ...) 走 InvokeModel + 一套猜测的
请求体和返回字段, DeepSeek-V3.1 这类模型会得到无法解析的结果, 事实抽取失败。

Converse 是 Bedrock 的统一对话接口, 所有对话模型都支持, 所以这里对这些
提供方统一改用 Converse; anthropic / minimax / nova 维持 mem0 原逻辑。

用法: 在 Memory.from_config 之前调用 ``install()`` (memory/long_term.py 已调用)。
"""
from __future__ import annotations

from typing import Dict, List

from mem0.llms.aws_bedrock import AWSBedrockLLM

_NATIVE_CONVERSE = {"anthropic", "minimax"}


class ConverseBedrockLLM(AWSBedrockLLM):
    def _uses_mem0_native_path(self) -> bool:
        return self.provider in _NATIVE_CONVERSE or (
            self.provider == "amazon" and "nova" in self.config.model.lower()
        )

    def _generate_standard(self, messages: List[Dict[str, str]], stream: bool = False) -> str:
        if self._uses_mem0_native_path():
            return super()._generate_standard(messages, stream)

        system_parts: List[str] = []
        converse_messages: List[Dict] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            if role == "system":
                system_parts.append(content)
                continue
            role = "assistant" if role == "assistant" else "user"
            # Converse 要求 user / assistant 交替, 相邻同角色合并
            if converse_messages and converse_messages[-1]["role"] == role:
                converse_messages[-1]["content"][0]["text"] += "\n\n" + content
            else:
                converse_messages.append({"role": role, "content": [{"text": content}]})
        if not converse_messages or converse_messages[0]["role"] != "user":
            converse_messages.insert(0, {"role": "user", "content": [{"text": "\n".join(system_parts) or "."}]})
            system_parts = []

        params = {
            "modelId": self.config.model,
            "messages": converse_messages,
            "inferenceConfig": self._build_inference_config(),
        }
        if system_parts:
            params["system"] = [{"text": "\n".join(system_parts)}]
        response = self.client.converse(**params)
        # 推理模型可能先返回 reasoningContent 块, 取第一个文本块
        for block in response["output"]["message"]["content"]:
            if "text" in block:
                return block["text"]
        return ""


_installed = False


def install() -> None:
    """把 mem0 LlmFactory 里的 aws_bedrock 指向 ConverseBedrockLLM。"""
    global _installed
    if _installed:
        return
    from mem0.configs.llms.aws_bedrock import AWSBedrockConfig
    from mem0.utils.factory import LlmFactory

    LlmFactory.register_provider(
        "aws_bedrock", f"{__name__}.ConverseBedrockLLM", AWSBedrockConfig
    )
    _installed = True
