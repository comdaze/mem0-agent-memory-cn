"""自定义模型 Endpoint: openai_compatible / siliconflow 的配置构造。"""
from __future__ import annotations

import pytest

from config import mem0_config

s = mem0_config.settings


@pytest.fixture
def cfg(monkeypatch):
    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setattr(s, k, v)
    set_(llm_base_url="", embedder_base_url="", embedder_send_dimensions=None, embedder_dims=1024)
    return set_


def test_idc_endpoint_uses_given_url_and_key(cfg):
    cfg(llm_provider="openai_compatible", llm_model="Qwen3-32B",
        llm_base_url="http://10.0.0.5:8000/v1", llm_api_key="idc-key")
    c = mem0_config.build_mem0_llm_config()["config"]
    assert c["openai_base_url"] == "http://10.0.0.5:8000/v1"
    assert c["api_key"] == "idc-key" and c["model"] == "Qwen3-32B"


def test_openai_compatible_without_url_fails_loudly(cfg):
    cfg(llm_provider="openai_compatible")
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        mem0_config.build_mem0_llm_config()
    cfg(embedder_provider="openai_compatible")
    with pytest.raises(ValueError, match="EMBEDDER_BASE_URL"):
        mem0_config.build_mem0_embedder_config()


def test_siliconflow_default_url(cfg):
    cfg(llm_provider="siliconflow", llm_model="deepseek-ai/DeepSeek-V3",
        embedder_provider="siliconflow", embedder_model="BAAI/bge-m3")
    assert mem0_config.build_mem0_llm_config()["config"]["openai_base_url"] == "https://api.siliconflow.cn/v1"
    e = mem0_config.build_mem0_embedder_config()["config"]
    assert e["openai_base_url"] == "https://api.siliconflow.cn/v1"
    assert e["embedding_dims"] is None          # 默认不传 dimensions


@pytest.mark.parametrize("provider,override,expected", [
    ("qwen", None, 1024),
    ("openai_compatible", None, None),
    ("openai_compatible", True, 1024),
    ("qwen", False, None),
])
def test_send_dimensions(cfg, provider, override, expected):
    cfg(embedder_provider=provider, embedder_base_url="http://x/v1", embedder_send_dimensions=override)
    assert mem0_config.build_mem0_embedder_config()["config"]["embedding_dims"] == expected
