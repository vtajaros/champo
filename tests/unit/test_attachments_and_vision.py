"""Unit tests for pasted-text and image attachments, vision routing, and Gemini encoding."""

from __future__ import annotations

from pathlib import Path

import pytest

from champo.core.models import Message, Role, RoutingMode
from champo.ipc.protocol import ChatSendRequest, parse_client_request
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.router import ProviderRouter


def test_message_rendered_user_text_and_public_dict() -> None:
    msg = Message(
        id="msg_u1",
        session_id="sess_1",
        seq=1,
        role=Role.USER,
        content="Summarize this log",
        created_at_ms=1797125092400,
        attachments=[
            {
                "type": "pasted_text",
                "id": "paste_1",
                "title": "Pasted text",
                "content": "line1\nline2\nline3",
                "char_count": 17,
                "line_count": 3,
            }
        ],
    )

    rendered = msg.rendered_user_text()
    assert "Summarize this log" in rendered
    assert "--- Pasted text (3 lines) ---" in rendered
    assert "line1\nline2\nline3" in rendered

    public = msg.to_public_dict()
    assert "attachments" in public
    assert len(public["attachments"]) == 1
    assert public["attachments"][0]["type"] == "pasted_text"


def test_parse_chat_send_with_attachments_and_empty_text() -> None:
    raw = (
        '{"op":"chat.send","req_id":"r1","text":"","attachments":['
        '{"type":"image","id":"img_1","path":"/tmp/a.png","mime_type":"image/png","name":"a.png"},'
        '{"type":"pasted_text","id":"p_1","title":"Pasted","content":"hello world",'
        '"char_count":11,"line_count":1}'
        "]}"
    )
    req = parse_client_request(raw)
    assert isinstance(req, ChatSendRequest)
    assert req.text == ""
    assert len(req.attachments) == 2
    assert req.attachments[0].type == "image"
    assert req.attachments[1].type == "pasted_text"


def test_router_auto_routes_manual_groq_to_gemini_for_vision() -> None:
    router = ProviderRouter()
    decision = router.decide(
        "What is in this screenshot?",
        active_provider="groq",
        active_model="openai/gpt-oss-120b",
        routing_mode=RoutingMode.MANUAL,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-120b",
        default_gemini_model="gemini-3.5-flash-lite",
        has_attachments=True,
        available_keys={"groq": True, "gemini": True},
    )
    assert decision.provider_id == "gemini"
    assert decision.model == "gemini-3.5-flash-lite"
    assert decision.reason == "vision_auto_route"


def test_gemini_build_contents_includes_image_bytes_and_pasted_text(tmp_path: Path) -> None:
    img_file = tmp_path / "shot.png"
    img_bytes = b"\x89PNG\r\n\x1a\nfakepngdata"
    img_file.write_bytes(img_bytes)

    msg = Message(
        id="msg_img",
        session_id="sess_1",
        seq=1,
        role=Role.USER,
        content="",
        created_at_ms=1797125092400,
        attachments=[
            {
                "type": "image",
                "id": "img_1",
                "path": str(img_file),
                "mime_type": "image/png",
                "name": "shot.png",
            }
        ],
    )

    provider = GeminiProvider(api_key="test-key")
    contents, _ = provider._build_contents([msg], "sys")
    assert len(contents) == 1
    parts = contents[0].parts
    assert parts is not None
    assert len(parts) == 2
    assert parts[0].text == "Analyze this image."
    assert parts[1].inline_data is not None
    assert parts[1].inline_data.data == img_bytes
    assert parts[1].inline_data.mime_type == "image/png"


@pytest.mark.asyncio
async def test_orchestrator_rejects_multiple_images() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from champo.config import ChampoConfig
    from champo.core.errors import ChampoError, ErrorCode
    from champo.core.fsm import AssistantFSM
    from champo.core.orchestrator import Orchestrator

    orch = Orchestrator(
        config=ChampoConfig(),
        fsm=AssistantFSM(),
        provider_manager=MagicMock(),
        session_store=AsyncMock(),
        tool_registry=MagicMock(),
        confirmation_gate=MagicMock(),
        event_sink=AsyncMock(),
    )

    with pytest.raises(ChampoError) as exc_info:
        await orch.start_turn(
            "Compare",
            attachments=[
                {"type": "image", "path": "/tmp/1.png"},
                {"type": "image", "path": "/tmp/2.png"},
            ],
        )
    assert exc_info.value.code is ErrorCode.INVALID_REQUEST
