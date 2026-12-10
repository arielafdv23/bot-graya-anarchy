from __future__ import annotations

from stella import mentions


def test_identity_from_object_rejects_generic_id_by_default():
    assert mentions.identity_from_object({
        "id": "record-id",
        "nickname": "Visible Name",
    }) is None


def test_anarchy_structured_mentions_accept_uid_aliases_and_common_wrapper():
    message = {
        "mentions": {
            "items": [
                {"user": {"userId": "target-uid", "displayName": "Target"}}
            ]
        }
    }
    assert mentions.structured_targets(message) == [
        {"uid": "target-uid", "name": "Target"}
    ]


def test_anarchy_structured_mentions_use_native_uid_and_nickname_directly():
    message = {
        "mentions": [
            {"uid": "first-uid", "nickname": "First"},
            {"userId": "second-uid", "username": "Second"},
            {"id": "third-uid", "displayName": "Third"},
        ]
    }
    assert mentions.structured_targets(message) == [
        {"uid": "first-uid", "name": "First"},
        {"uid": "second-uid", "name": "Second"},
    ]


def test_structured_mentions_exclude_sender_and_stella():
    message = {
        "mentions": [
            {"uid": "sender-uid", "nickname": "Sender"},
            {"uid": "stella-uid", "nickname": "Stella"},
            {"uid": "target-uid", "nickname": "Target"},
        ]
    }
    assert mentions.structured_targets(
        message,
        sender_uid="sender-uid",
        excluded_uids={"stella-uid"},
    ) == [{"uid": "target-uid", "name": "Target"}]


def test_zero_and_boolean_mention_uids_are_rejected():
    assert mentions.structured_targets({
        "mentions": [
            {"uid": 0, "nickname": "Nobody"},
            {"uid": False, "nickname": "Nobody"},
        ]
    }) == []


def test_native_uid_is_authoritative_even_when_visible_label_differs():
    message = {
        "mentions": [{"uid": "real-target-uid", "nickname": "Actual Account"}],
        "content": "!acariciar @different-visible-label",
    }
    assert mentions.target_from_message(
        message, message["content"], store=None, sender_uid="sender-uid"
    ) == {"uid": "real-target-uid", "name": "Actual Account"}


def test_visible_at_label_never_becomes_an_account_uid():
    assert mentions.target_from_message(
        {"mentions": []},
        "!acariciar @Some Person",
        store=None,
        sender_uid="sender-uid",
    ) is None


def test_one_word_visible_label_without_native_uid_is_not_resolved():
    assert mentions.target_from_message(
        {"mentions": []},
        "!acariciar @Destino",
        store=None,
        sender_uid="sender-uid",
    ) is None


def test_uid_only_native_mention_is_not_lost_when_name_is_missing():
    assert mentions.targets_from_message(
        {"mentions": [{"uid": "target-uid"}]},
        "!acariciar @Decorated User",
        store=None,
        sender_uid="sender-uid",
    ) == [{"uid": "target-uid", "name": "usuario"}]


def test_multiple_native_mentions_keep_anarchy_order_for_ship():
    message = {
        "mentions": [
            {"uid": "first-uid", "nickname": "First"},
            {"uid": "second-uid", "nickname": "Second"},
        ]
    }
    assert mentions.targets_from_message(
        message, "!ship @First + @Second", store=None, sender_uid="sender-uid"
    ) == [
        {"uid": "first-uid", "name": "First"},
        {"uid": "second-uid", "name": "Second"},
    ]


def test_opaque_scalar_uid_is_only_read_from_anarchy_user_id_list():
    assert mentions.structured_targets({
        "mentions": {
            "users": ["opaque-target-uid", "opaque-target-uid", "12345"],
        }
    }) == [
        {"uid": "opaque-target-uid", "name": "usuario"},
        {"uid": "12345", "name": "usuario"},
    ]


def test_plain_string_inside_mentions_is_not_an_account_uid():
    assert mentions.structured_targets({
        "mentions": ["Stella", "Nombre visible"],
    }) == []


def test_native_mention_resolution_does_not_query_profile_store():
    class ForbiddenStore:
        def get_profile(self, *_args):
            raise AssertionError("recipient UID must come from Anarchy mentions")

        def find_user_by_normalized_nickname(self, *_args):
            raise AssertionError("recipient must not be guessed from a nickname")

    assert mentions.structured_targets(
        {"mentions": [{"uid": "target-uid"}]},
        store=ForbiddenStore(),
        sender_uid="sender-uid",
    ) == [{"uid": "target-uid", "name": "usuario"}]


def test_bot_can_be_addressed_by_exact_visible_name_or_structured_uid():
    assert mentions.identity_mentioned(
        {"mentions": []}, "@Stella, ¿puedes ayudar?", {"stella-uid"}, {"Stella"}
    )
    assert mentions.identity_mentioned(
        {"mentions": [{"user": {"userId": "stella-uid"}}]},
        "hola", {"stella-uid"}, {"Stella"}
    )
    assert not mentions.identity_mentioned(
        {"mentions": []}, "@NotStella", {"stella-uid"}, {"Stella"}
    )


def test_reply_wrapper_message_id_is_never_author_uid():
    reference = {"replyMessage": {"id": "quoted-message-id"}}
    assert mentions.author_from_reply_objects(reference) is None
    assert mentions.reply_message_ids(reference) == ["quoted-message-id"]


def test_reply_author_uid_is_extracted_from_embedded_author_object():
    reference = {
        "replyMessage": {
            "id": "quoted-message-id",
            "author": {"userId": "target-uid", "nickname": "Target"},
        }
    }
    assert mentions.author_from_reply_objects(reference) == {
        "uid": "target-uid", "name": "Target"
    }


def test_message_read_response_returns_author_uid_not_message_id():
    record = {
        "message": {
            "id": "quoted-message-id",
            "sender": {"uid": "target-uid", "nickname": "Target"},
        }
    }
    assert mentions.author_from_message_record(record) == {
        "uid": "target-uid", "name": "Target"
    }


def test_reply_author_objects_reject_generic_author_id_without_explicit_uid():
    reference = {
        "replyMessage": {
            "id": "quoted-message-id",
            "author": {"id": "author-record-id", "nickname": "Target"},
        }
    }
    assert mentions.author_from_reply_objects(reference) is None
    assert mentions.reply_message_ids(reference) == ["quoted-message-id"]


def test_reply_author_objects_accept_documented_uid_aliases():
    for uid_field in ("uid", "userId", "user_id", "userID"):
        reference = {
            "replyMessage": {
                "author": {uid_field: f"target-{uid_field}", "nickname": "Target"},
            }
        }
        assert mentions.author_from_reply_objects(reference) == {
            "uid": f"target-{uid_field}", "name": "Target"
        }


def test_message_read_response_rejects_generic_author_and_sender_ids():
    for author_field in ("author", "sender"):
        record = {
            "message": {
                "id": "quoted-message-id",
                author_field: {"id": "account-looking-but-unverified", "nickname": "Target"},
            }
        }
        assert mentions.author_from_message_record(record) is None


def test_message_read_response_accepts_explicit_uid_aliases():
    for uid_field in ("uid", "userId", "user_id", "userID"):
        record = {
            "message": {
                "id": "quoted-message-id",
                "author": {uid_field: f"target-{uid_field}", "nickname": "Target"},
            }
        }
        assert mentions.author_from_message_record(record) == {
            "uid": f"target-{uid_field}", "name": "Target"
        }


def test_nested_mention_user_uid_wins_over_generic_wrapper_id():
    message = {
        "mentions": [{
            "id": "mention-record-id",
            "nickname": "Wrapper",
            "user": {"uid": "actual-user-uid", "nickname": "Actual User"},
        }]
    }
    assert mentions.structured_targets(message) == [
        {"uid": "actual-user-uid", "name": "Actual User"}
    ]


def test_generic_mention_record_id_without_user_uid_is_not_assumed_to_be_account_uid():
    assert mentions.structured_targets({
        "mentions": [{"id": "mention-record-id", "nickname": "Visible Name"}],
    }) == []


def test_reply_message_id_is_not_mixed_with_native_mention_uid():
    message = {
        "mentions": [{"uid": "target-uid"}],
        "replyMessageId": "quoted-message-id",
    }
    assert mentions.structured_targets(message) == [
        {"uid": "target-uid", "name": "usuario"}
    ]
    assert mentions.reply_message_ids(message) == ["quoted-message-id"]


def test_opaque_scalar_uid_in_anarchy_mentions_is_resolved_when_distinct_from_visible_label():
    message = {
        "content": "!acariciar @VisibleName",
        "mentions": ["opaque-target-uid"],
    }
    assert mentions.structured_targets(message) == [
        {"uid": "opaque-target-uid", "name": "usuario"}
    ]


def test_scalar_display_label_is_not_mistaken_for_native_uid():
    message = {
        "content": "!acariciar @VisibleName",
        "mentions": ["VisibleName"],
    }
    assert mentions.structured_targets(message) == []


def test_identity_from_object_sanitizes_markdown_in_display_name():
    raw_name = f"Name{chr(96)}*_[C]{chr(10)}Other"
    result = mentions.identity_from_object({
        "uid": "target-uid",
        "nickname": raw_name,
    })
    assert result == {"uid": "target-uid", "name": "Nameˋ＊＿［C］ Other"}
