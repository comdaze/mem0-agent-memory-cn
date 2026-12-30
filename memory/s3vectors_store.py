"""修正 mem0 2.2.1 的 S3 Vectors 向量库: 多条件过滤要用 $and 包起来。

mem0 把 ``{"user_id": "u", "agent_id": "a"}`` 原样传给 QueryVectors, S3 Vectors
只接受单个键的简写, 多个键直接并列会报 ``ValidationException: Invalid filter``
(已在 cn-northwest-1 实测)。这里把多键过滤改写成
``{"$and": [{"user_id": "u"}, {"agent_id": "a"}]}``。

用法: 在 Memory.from_config 之前调用 ``install()`` (memory/long_term.py 已调用)。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from mem0.vector_stores.s3_vectors import S3Vectors


def to_s3vectors_filter(filters: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not filters:
        return None
    if len(filters) == 1:
        return dict(filters)
    if set(filters) == {"$and"}:
        return dict(filters)
    return {"$and": [{k: v} for k, v in filters.items()]}


class PatchedS3Vectors(S3Vectors):
    def search(self, query, vectors, top_k=5, filters=None):
        return super().search(query, vectors, top_k=top_k, filters=to_s3vectors_filter(filters))


_installed = False


def install() -> None:
    global _installed
    if _installed:
        return
    from mem0.utils.factory import VectorStoreFactory

    VectorStoreFactory.provider_to_class["s3_vectors"] = f"{__name__}.PatchedS3Vectors"
    _installed = True
