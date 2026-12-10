from __future__ import annotations

import logging

from stella.audit import audit_event


def test_render_chat_transcript_includes_author_uid_and_message_references(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "chat.message.in",
            room_id="191",
            actor_name="Persona de prueba",
            actor_uid="synthetic-author-uid",
            message_id="synthetic-message-id",
            reply_message_id="synthetic-reply-message-id",
            content="!acariciar",
        )

    rendered = "\\n".join(record.getMessage() for record in caplog.records)
    assert "uid=synthetic-author-uid" in rendered
    assert "message_id=synthetic-message-id" in rendered
    assert "reply_to=synthetic-reply-message-id" in rendered


def test_render_chat_transcript_omits_absent_identity_fields(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "chat.message.in",
            room_id="191",
            actor_name="Persona de prueba",
            content="hola",
        )

    rendered = "\\n".join(record.getMessage() for record in caplog.records)
    assert "uid=" not in rendered
    assert "message_id=" not in rendered
    assert "reply_to=" not in rendered
