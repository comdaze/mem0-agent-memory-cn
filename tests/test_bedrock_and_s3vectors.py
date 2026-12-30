"""Bedrock DeepSeek 走 Converse 的补丁, 以及 S3 Vectors 配置。不连 AWS。"""
from __future__ import annotations

import boto3
import pytest
from botocore.stub import ANY, Stubber

from memory import bedrock_converse
from memory.bedrock_converse import ConverseBedrockLLM


def _llm(model, monkeypatch):
    client = boto3.client("bedrock-runtime", region_name="us-west-2",
                          aws_access_key_id="x", aws_secret_access_key="x")

    def fake_init(self):
        self.client = client
    monkeypatch.setattr(ConverseBedrockLLM, "_initialize_aws_client", fake_init)
    return ConverseBedrockLLM({"model": model, "aws_region": "us-west-2"}), client


def _converse_reply(*blocks):
    return {
        "output": {"message": {"role": "assistant", "content": list(blocks)}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        "metrics": {"latencyMs": 1},
    }


def test_deepseek_uses_converse(monkeypatch):
    llm, client = _llm("deepseek.v3-v1:0", monkeypatch)
    assert llm.provider == "deepseek"
    with Stubber(client) as st:
        st.add_response(
            "converse",
            _converse_reply({"reasoningContent": {"reasoningText": {"text": "think"}}},
                            {"text": '{"facts": ["不吃香菜"]}'}),
            {
                "modelId": "deepseek.v3-v1:0",
                "system": [{"text": "extract facts"}],
                "messages": [{"role": "user", "content": [{"text": "a\n\nb"}]}],
                "inferenceConfig": ANY,
            },
        )
        out = llm.generate_response([
            {"role": "system", "content": "extract facts"},
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},     # 相邻同角色合并
        ], response_format={"type": "json_object"})
    assert out == '{"facts": ["不吃香菜"]}'


def test_conversation_must_start_with_user(monkeypatch):
    llm, client = _llm("deepseek.v3-v1:0", monkeypatch)
    with Stubber(client) as st:
        st.add_response("converse", _converse_reply({"text": "ok"}), {
            "modelId": ANY, "inferenceConfig": ANY,
            "messages": [{"role": "user", "content": [{"text": "sys"}]},
                         {"role": "assistant", "content": [{"text": "hi"}]}],
        })
        assert llm.generate_response([{"role": "system", "content": "sys"},
                                      {"role": "assistant", "content": "hi"}]) == "ok"


def test_anthropic_keeps_mem0_path(monkeypatch):
    llm, _ = _llm("us.anthropic.claude-sonnet-4-5-20250929-v1:0", monkeypatch)
    assert llm._uses_mem0_native_path()


def test_install_registers_factory():
    from mem0.utils.factory import LlmFactory

    bedrock_converse.install()
    path, _ = LlmFactory.provider_to_class["aws_bedrock"]
    assert path.endswith("bedrock_converse.ConverseBedrockLLM")


def test_s3vectors_config(monkeypatch):
    from config import mem0_config

    s = mem0_config.settings
    monkeypatch.setattr(s, "vector_store_provider", "s3_vectors")
    monkeypatch.setattr(s, "s3vectors_bucket", "my-vectors")
    monkeypatch.setattr(s, "s3vectors_index", "memories")
    monkeypatch.setattr(s, "s3vectors_region", "")
    monkeypatch.setattr(s, "aws_region", "cn-northwest-1")
    monkeypatch.setattr(s, "embedder_dims", 1024)
    cfg = mem0_config.build_mem0_vector_store_config()
    assert cfg == {"provider": "s3_vectors", "config": {
        "vector_bucket_name": "my-vectors", "collection_name": "memories",
        "embedding_model_dims": 1024, "distance_metric": "cosine",
        "region_name": "cn-northwest-1"}}

    monkeypatch.setattr(s, "s3vectors_bucket", "")
    with pytest.raises(ValueError):
        mem0_config.build_mem0_vector_store_config()


@pytest.mark.anyio
async def test_delete_uses_get_not_full_scan(fake):
    from memory_service import core

    row = fake.add("x", user_id="alice")["results"][0]

    def no_scan(**_):
        raise AssertionError("get_all must not be used for ownership checks")
    fake.get_all = no_scan
    tok = core.set_identity(core.Identity("bob"))
    try:
        assert await core.delete_memory(row["id"]) is False
    finally:
        core.reset_identity(tok)
    tok = core.set_identity(core.Identity("alice"))
    try:
        assert await core.delete_memory(row["id"]) is True
    finally:
        core.reset_identity(tok)
    assert fake.rows == []


def test_s3vectors_filter_rewrite():
    from memory.s3vectors_store import to_s3vectors_filter

    assert to_s3vectors_filter(None) is None
    assert to_s3vectors_filter({"user_id": "u"}) == {"user_id": "u"}
    assert to_s3vectors_filter({"user_id": "u", "agent_id": "a"}) == {
        "$and": [{"user_id": "u"}, {"agent_id": "a"}]}
    already = {"$and": [{"user_id": "u"}]}
    assert to_s3vectors_filter(already) == already


def test_s3vectors_factory_patched():
    from mem0.utils.factory import VectorStoreFactory
    from memory import s3vectors_store

    s3vectors_store.install()
    assert VectorStoreFactory.provider_to_class["s3_vectors"].endswith("PatchedS3Vectors")
