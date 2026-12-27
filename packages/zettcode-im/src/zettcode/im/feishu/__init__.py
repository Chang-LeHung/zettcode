"""Feishu / Lark WebSocket long-connection adapter."""

from .adapter import (
    DOMAIN_FEISHU,
    DOMAIN_LARK,
    FeishuAdapter,
    FeishuBotInfo,
    FeishuError,
    decode_pbbp2_frame,
    encode_pbbp2_frame,
    feishu_api_base,
    verify_feishu_credentials,
)

__all__ = [
    "DOMAIN_FEISHU",
    "DOMAIN_LARK",
    "FeishuAdapter",
    "FeishuBotInfo",
    "FeishuError",
    "decode_pbbp2_frame",
    "encode_pbbp2_frame",
    "feishu_api_base",
    "verify_feishu_credentials",
]
