import json
import logging

from stella.audit import audit_event, redact_secrets


def _last_record(caplog):
    records = [record.message for record in caplog.records if record.name == "stella.audit"]
    assert records
    return records[-1]


def test_chat_log_includes_message_display_name_and_operational_ids(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "chat.message.in",
            room_id="room-1",
            room_name="General",
            uid="user-1",
            nickname="Nombre visible",
            actor_uid="actor-1",
            actor_name="Nombre visible",
            message_id="message-1",
            content="Hola Stella, ¿cómo estás?",
            mentions=[{"uid": "mentioned-user"}],
            reply_message_id="parent-message",
        )

    record = _last_record(caplog)
    assert record.startswith("[CHAT IN] ")
    assert "Sala" not in record
    assert "General (room-1)" in record
    assert "Nombre visible ↪: Hola Stella, ¿cómo estás?" in record
    assert "uid=actor-1" in record
    assert "message_id=message-1" in record
    assert "reply_to=parent-message" in record
    # Unrelated top-level and mentioned-user identifiers are not exposed.
    assert "user-1" not in record
    assert "mentioned-user" not in record
    assert "[contenido omitido]" not in record


def test_outgoing_and_edited_chat_messages_have_distinct_prefixes(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event("chat.message.out", room_id="191", content="Respuesta de Stella")
        audit_event(
            "chat.message.edited",
            room_id="191",
            actor_name="Persona",
            content="Mensaje corregido",
        )

    records = [record.message for record in caplog.records if record.name == "stella.audit"]
    assert records[0].startswith("[CHAT OUT] | Sala 191 | Stella: Respuesta de Stella")
    assert records[1].startswith("[CHAT EDIT] | Sala 191 | Persona: Mensaje corregido")


def test_chat_content_is_logged_even_when_legacy_flag_is_false(caplog, monkeypatch):
    monkeypatch.setenv("STELLA_AUDIT_LOG_CONTENT", "false")
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "chat.message.in",
            room_id="room-191",
            room_name="General",
            actor_name="Jean",
            content="Mensaje visible en el registro",
        )

    record = _last_record(caplog)
    assert "General (room-191)" in record
    assert "Jean: Mensaje visible en el registro" in record


def test_chat_logs_redact_credentials_and_email_but_keep_message_context(caplog):
    message = (
        "Hola, mi api_key=secret-value, token gsk_abcdefghijklmnop123456, "
        "correo persona@example.com y teléfono +56912345678"
    )
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "chat.message.in",
            room_id="room-191",
            actor_name="Jean",
            content=message,
        )

    record = _last_record(caplog)
    assert "Hola" in record
    assert "[REDACTED]" in record or "[REDACTED_SECRET]" in record
    assert "secret-value" not in record
    assert "gsk_abcdefghijklmnop123456" not in record
    assert "[EMAIL_OMITIDO]" in record
    assert "persona@example.com" not in record
    assert "+56912345678" in record


def test_multiline_chat_is_kept_on_one_readable_log_line(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event("chat.message.in", content="primera línea\nsegunda línea")

    record = _last_record(caplog)
    assert "primera línea ↵ segunda línea" in record
    assert "\n" not in record


def test_long_chat_content_is_logged_up_to_safety_limit(caplog):
    message = "x" * 12000
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event("chat.message.in", content=message)

    record = _last_record(caplog)
    assert record.endswith("… [recortado]")
    assert "x" * 10000 in record
    assert len(record) > 10000


def test_chat_messages_from_different_rooms_are_each_logged(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event("chat.message.in", room_id="191", room_name="General", content="Mensaje uno")
        audit_event("chat.message.in", room_id="192", room_name="Off-topic", content="Mensaje dos")

    records = [record.message for record in caplog.records if record.name == "stella.audit"]
    assert any("General (191)" in record and "Mensaje uno" in record for record in records)
    assert any("Off-topic (192)" in record and "Mensaje dos" in record for record in records)


def test_audit_logs_redact_credentials_and_emails():
    content = (
        "mi api_key=secret-value y token gsk_abcdefghijklmnop123456 "
        "correo persona@example.com teléfono +56912345678"
    )
    cleaned = redact_secrets(content)
    assert "secret-value" not in cleaned
    assert "gsk_abcdefghijklmnop123456" not in cleaned
    assert "persona@example.com" not in cleaned
    assert "+56912345678" in cleaned
    assert "[REDACTED]" in cleaned or "[REDACTED_SECRET]" in cleaned
    assert "[EMAIL_OMITIDO]" in cleaned


def test_non_chat_audit_events_keep_structured_metadata_without_raw_content(caplog):
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        audit_event(
            "admin.command",
            command="diagnostico",
            authorized=True,
            content="contenido operacional no debe convertirse en transcripción",
            actor_uid="member-private-id",
        )

    payload = json.loads(_last_record(caplog))
    assert payload["event"] == "admin.command"
    assert payload["command"] == "diagnostico"
    assert payload["authorized"] is True
    assert payload["content_logged"] is False
    assert "content" not in payload
    assert "member-private-id" not in json.dumps(payload)
