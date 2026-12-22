"""Encrypted secrets and ``${secret:NAME}`` placeholders.

Values are encrypted with Fernet before they reach Postgres; the key is supplied by the app, so
the database alone never holds usable secrets. As everywhere in CAM, functions never commit.
"""

from __future__ import annotations

import builtins
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.models import NAME_LEN, Secret
from cam.errors import SecretError, SecretNotFound

_NAME_CHARS = r"[A-Za-z0-9_.-]"
_NAME_RE = re.compile(rf"{_NAME_CHARS}{{1,{NAME_LEN}}}")
_PLACEHOLDER_RE = re.compile(rf"\$\{{secret:({_NAME_CHARS}+)\}}")
_REDACTED = "***"


@dataclass(frozen=True)
class SecretInfo:
    """What may be shown about a secret. Never its value."""

    name: str
    description: str | None
    updated_at: datetime


class SecretBackend(Protocol):
    """Where secrets are stored. `get` and `delete` raise SecretNotFound for an unknown name."""

    async def get(self, session: AsyncSession, name: str) -> str: ...
    async def set(
        self, session: AsyncSession, name: str, value: str, description: str | None = None
    ) -> None: ...
    async def delete(self, session: AsyncSession, name: str) -> None: ...
    async def list_names(self, session: AsyncSession) -> list[SecretInfo]: ...


class DbSecretBackend:
    """Stores secrets in cam_secrets.

    `keys` is a list of Fernet keys or a comma-separated string, newest first: the first key
    encrypts, all of them decrypt.
    """

    def __init__(self, keys: str | list[str]) -> None:
        self._fernet = _build_fernet(keys)

    async def get(self, session: AsyncSession, name: str) -> str:
        # Selects the column, not the entity, so a stale object in the session is never used.
        ciphertext = await session.scalar(select(Secret.ciphertext).where(Secret.name == name))
        if ciphertext is None:
            raise SecretNotFound(f"Secret '{name}' not found")
        try:
            return self._fernet.decrypt(ciphertext).decode()
        except InvalidToken:
            raise _undecryptable(name) from None

    async def set(self, session: AsyncSession, name: str, value: str, description: str | None = None) -> None:
        """Create or overwrite a secret. Without a description, an existing one is kept."""
        if not _NAME_RE.fullmatch(name):
            raise SecretError(
                f"Invalid secret name {name!r}: use 1-{NAME_LEN} letters, digits, '_', '.' or '-'"
            )
        stmt = insert(Secret).values(
            name=name, ciphertext=self._fernet.encrypt(value.encode()).decode(), description=description
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[Secret.name],
                set_={
                    "ciphertext": stmt.excluded.ciphertext,
                    "description": func.coalesce(stmt.excluded.description, Secret.description),
                    "updated_at": func.now(),
                },
            )
        )

    async def delete(self, session: AsyncSession, name: str) -> None:
        deleted = await session.scalar(sql_delete(Secret).where(Secret.name == name).returning(Secret.id))
        if deleted is None:
            raise SecretNotFound(f"Secret '{name}' not found")

    async def list_names(self, session: AsyncSession) -> list[SecretInfo]:
        rows = await session.execute(
            select(Secret.name, Secret.description, Secret.updated_at).order_by(Secret.name)
        )
        return [SecretInfo(name, description, updated_at) for name, description, updated_at in rows]


async def rotate(session: AsyncSession, backend: DbSecretBackend) -> int:
    """Re-encrypt every secret with the backend's newest key and return how many there were.

    If any secret cannot be decrypted, raises before changing anything.
    """
    rows = (await session.execute(select(Secret.id, Secret.name, Secret.ciphertext).with_for_update())).all()
    rotated = []
    for id_, name, ciphertext in rows:
        try:
            rotated.append((id_, backend._fernet.rotate(ciphertext).decode()))
        except InvalidToken:
            raise _undecryptable(name) from None
    for id_, ciphertext in rotated:
        # The value is unchanged, so keep updated_at (its onupdate would bump it).
        await session.execute(
            update(Secret)
            .where(Secret.id == id_)
            .values(ciphertext=ciphertext, updated_at=Secret.updated_at)
            .execution_options(synchronize_session=False)
        )
    return len(rotated)


async def resolve_placeholders(
    session: AsyncSession, backend: SecretBackend, value: Any, *, where: str | None = None
) -> Any:
    """Return a copy of `value` with ${secret:NAME} replaced in every string in its dicts and lists.

    Dict keys are left alone, and secret values are not expanded again. `where` says what is being
    resolved (e.g. "mcp server 'jira'") for the error, which lists every missing secret.
    """
    values: dict[str, str] = {}
    missing: list[str] = []
    for name in sorted(find_placeholders(value)):
        try:
            values[name] = await backend.get(session, name)
        except SecretNotFound:
            missing.append(name)
    if missing:
        names = ", ".join(f"'{name}'" for name in missing)
        suffix = f" (referenced in {where})" if where else ""
        raise SecretNotFound(f"Secret{'s' if len(missing) > 1 else ''} {names} not found{suffix}")
    return _map_strings(value, lambda s: _PLACEHOLDER_RE.sub(lambda m: values[m[1]], s))


def find_placeholders(value: Any) -> builtins.set[str]:
    """Names of all secrets referenced anywhere in `value`."""
    found: builtins.set[str] = builtins.set()

    def collect(s: str) -> str:
        found.update(_PLACEHOLDER_RE.findall(s))
        return s

    _map_strings(value, collect)
    return found


async def get(session: AsyncSession, name: str) -> str:
    """The value of a secret, from the backend set up with cam.configure()."""
    return await _configured().get(session, name)


async def set(session: AsyncSession, name: str, value: str, description: str | None = None) -> None:
    """Create or overwrite a secret in the backend set up with cam.configure()."""
    await _configured().set(session, name, value, description)


async def delete(session: AsyncSession, name: str) -> None:
    await _configured().delete(session, name)


async def list_names(session: AsyncSession) -> list[SecretInfo]:
    return await _configured().list_names(session)


def _configured() -> SecretBackend:
    from cam.config import secret_backend  # cam.config imports this module

    return secret_backend()


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every secret value in `text` with ***."""
    # Longest first, so a secret that contains another one is replaced as a whole.
    ordered = sorted({s for s in secrets if s}, key=len, reverse=True)
    if not ordered:
        return text
    return re.sub("|".join(map(re.escape, ordered)), _REDACTED, text)


def _map_strings(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in value]
    return value


def _build_fernet(keys: str | list[str]) -> MultiFernet:
    parts = keys.split(",") if isinstance(keys, str) else keys
    cleaned = [k.strip() for k in parts if k.strip()]
    if not cleaned:
        raise SecretError("No secret key configured: at least one Fernet key is required")
    fernets = []
    for position, key in enumerate(cleaned, start=1):
        try:
            fernets.append(Fernet(key))
        except ValueError:
            raise SecretError(f"Secret key #{position} is not a valid Fernet key") from None
    return MultiFernet(fernets)


def _undecryptable(name: str) -> SecretError:
    return SecretError(f"Secret '{name}' cannot be decrypted with the configured key(s)")
