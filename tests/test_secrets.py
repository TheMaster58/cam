"""Encrypted secrets, ${secret:NAME} resolution, key rotation and redaction."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cam.errors import NotFound, SecretError
from cam.secrets import DbSecretBackend, find_placeholders, redact, resolve_placeholders, rotate

OLD_DATE = datetime(2020, 1, 1, tzinfo=UTC)


def new_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def backend() -> DbSecretBackend:
    return DbSecretBackend(new_key())


async def raw_row(session: AsyncSession, name: str) -> dict[str, object]:
    result = await session.execute(text("SELECT * FROM cam_secrets WHERE name = :n"), {"n": name})
    return dict(result.mappings().one())


async def backdate(session: AsyncSession) -> None:
    await session.execute(text("UPDATE cam_secrets SET updated_at = :d"), {"d": OLD_DATE})


# --------------------------------------------------------------------------- storage


async def test_round_trip(session: AsyncSession, backend: DbSecretBackend) -> None:
    await backend.set(session, "JIRA_TOKEN", "s3cret-ü")
    assert await backend.get(session, "JIRA_TOKEN") == "s3cret-ü"


async def test_database_holds_only_ciphertext(session: AsyncSession, backend: DbSecretBackend) -> None:
    await backend.set(session, "JIRA_TOKEN", "s3cret-value", "Jira")
    assert "s3cret-value" not in str(await raw_row(session, "JIRA_TOKEN"))


async def test_set_overwrites_value_and_bumps_updated_at(
    session: AsyncSession, backend: DbSecretBackend
) -> None:
    await backend.set(session, "A", "one")
    await backdate(session)
    await backend.set(session, "A", "two")
    assert await backend.get(session, "A") == "two"
    [info] = await backend.list_names(session)
    assert info.updated_at > OLD_DATE


async def test_set_without_description_keeps_the_existing_one(
    session: AsyncSession, backend: DbSecretBackend
) -> None:
    await backend.set(session, "A", "one", "first")
    await backend.set(session, "A", "two")
    assert (await raw_row(session, "A"))["description"] == "first"
    await backend.set(session, "A", "two", "second")
    assert (await raw_row(session, "A"))["description"] == "second"


async def test_list_names_is_sorted_and_never_exposes_values(
    session: AsyncSession, backend: DbSecretBackend
) -> None:
    await backend.set(session, "B", "value-b", "desc b")
    await backend.set(session, "A", "value-a")
    infos = await backend.list_names(session)
    assert [(i.name, i.description) for i in infos] == [("A", None), ("B", "desc b")]
    assert "value-" not in repr(infos)
    assert str((await raw_row(session, "A"))["ciphertext"]) not in repr(infos)


async def test_delete_removes_the_secret(session: AsyncSession, backend: DbSecretBackend) -> None:
    await backend.set(session, "A", "one")
    await backend.delete(session, "A")
    with pytest.raises(NotFound):
        await backend.get(session, "A")


async def test_missing_secret_is_both_secret_error_and_not_found(
    session: AsyncSession, backend: DbSecretBackend
) -> None:
    for call in (backend.get, backend.delete):
        with pytest.raises(SecretError, match="Secret 'NOPE' not found") as exc:
            await call(session, "NOPE")
        assert isinstance(exc.value, NotFound)


@pytest.mark.parametrize("name", ["", "has space", "a}b", "x" * 129, "trailing\n"])
async def test_invalid_names_are_rejected(session: AsyncSession, backend: DbSecretBackend, name: str) -> None:
    with pytest.raises(SecretError, match="Invalid secret name"):
        await backend.set(session, name, "v")


# --------------------------------------------------------------------------- keys


async def test_wrong_key_raises_secret_error_naming_the_secret(session: AsyncSession) -> None:
    await DbSecretBackend(new_key()).set(session, "A", "one")
    with pytest.raises(SecretError, match="Secret 'A' cannot be decrypted") as exc:
        await DbSecretBackend(new_key()).get(session, "A")
    assert not isinstance(exc.value, NotFound)


@pytest.mark.parametrize("keys", ["", " , ", []])
def test_no_keys_is_an_error(keys: str | list[str]) -> None:
    with pytest.raises(SecretError, match="No secret key"):
        DbSecretBackend(keys)


def test_malformed_key_error_does_not_reveal_the_key() -> None:
    with pytest.raises(SecretError, match="Secret key #2 is not a valid Fernet key") as exc:
        DbSecretBackend([new_key(), "my-bad-key"])
    assert "my-bad-key" not in str(exc.value)


async def test_first_key_encrypts_and_all_keys_decrypt(session: AsyncSession) -> None:
    old, new = new_key(), new_key()
    await DbSecretBackend(old).set(session, "OLD", "one")
    both = DbSecretBackend(f"{new}, {old}")  # the comma-separated env format
    assert await both.get(session, "OLD") == "one"
    await both.set(session, "NEW", "two")
    assert await DbSecretBackend(new).get(session, "NEW") == "two"


async def test_rotate_reencrypts_everything_with_the_newest_key(session: AsyncSession) -> None:
    old, new = new_key(), new_key()
    old_backend = DbSecretBackend(old)
    await old_backend.set(session, "A", "one")
    await old_backend.set(session, "B", "two")
    await backdate(session)

    assert await rotate(session, DbSecretBackend([new, old])) == 2

    new_backend = DbSecretBackend(new)
    assert await new_backend.get(session, "A") == "one"
    assert await new_backend.get(session, "B") == "two"
    # the value did not change, so neither does its "last updated" date
    assert (await raw_row(session, "A"))["updated_at"] == OLD_DATE


async def test_rotate_changes_nothing_if_any_secret_is_unreadable(session: AsyncSession) -> None:
    old, new = new_key(), new_key()
    await DbSecretBackend(old).set(session, "A", "one")
    await DbSecretBackend(new_key()).set(session, "LOST", "two")
    with pytest.raises(SecretError, match="Secret 'LOST' cannot be decrypted"):
        await rotate(session, DbSecretBackend([new, old]))
    assert await DbSecretBackend(old).get(session, "A") == "one"


# --------------------------------------------------------------------------- placeholders


async def test_resolves_nested_values(session: AsyncSession, backend: DbSecretBackend) -> None:
    await backend.set(session, "TOKEN", "abc")
    await backend.set(session, "my.user-1", "bob")
    value = {
        "headers": {"Authorization": "Bearer ${secret:TOKEN}"},
        "args": ["${secret:my.user-1}:${secret:TOKEN}", 5, None, True],
    }
    assert await resolve_placeholders(session, backend, value) == {
        "headers": {"Authorization": "Bearer abc"},
        "args": ["bob:abc", 5, None, True],
    }
    assert value["headers"] == {"Authorization": "Bearer ${secret:TOKEN}"}  # input is not mutated


@pytest.mark.parametrize(
    "value", ["$secret", "${secret}", "${secret:}", "${env:A}", "secret:A", "${secret:a b}"]
)
async def test_lookalikes_are_left_alone(session: AsyncSession, backend: DbSecretBackend, value: str) -> None:
    assert find_placeholders(value) == set()
    assert await resolve_placeholders(session, backend, value) == value


async def test_secret_values_are_not_expanded_again(session: AsyncSession, backend: DbSecretBackend) -> None:
    await backend.set(session, "A", r"${secret:B} \1")
    await backend.set(session, "B", "leaked")
    assert await resolve_placeholders(session, backend, "${secret:A}") == r"${secret:B} \1"


async def test_missing_secrets_are_all_reported_with_where_they_are_used(
    session: AsyncSession, backend: DbSecretBackend
) -> None:
    await backend.set(session, "OK", "fine")
    with pytest.raises(NotFound) as one:
        await resolve_placeholders(session, backend, "${secret:X}", where="mcp server 'jira'")
    assert str(one.value) == "Secret 'X' not found (referenced in mcp server 'jira')"
    with pytest.raises(SecretError) as many:
        await resolve_placeholders(session, backend, ["${secret:Y}", "${secret:OK}", "${secret:X}"])
    assert str(many.value) == "Secrets 'X', 'Y' not found"


def test_find_placeholders_walks_nested_values() -> None:
    assert find_placeholders({"a": ["${secret:A}-${secret:B}", {"b": "${secret:A}"}], "c": 1}) == {"A", "B"}


# --------------------------------------------------------------------------- redaction


def test_redact_replaces_every_occurrence() -> None:
    assert redact("a=abc b=xyz abc", ["abc", "xyz"]) == "a=*** b=*** ***"


def test_redact_handles_overlapping_secrets_and_special_characters() -> None:
    assert redact("tok-long.+ tok", ["tok", "tok-long.+"]) == "*** ***"


def test_redact_ignores_empty_secrets() -> None:
    assert redact("hello", ["", ""]) == "hello"
