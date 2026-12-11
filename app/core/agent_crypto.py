"""Encryption for a run's saved conversation.

`agent_runs.messages_encrypted` holds the employee's own words plus whatever
the agent read for them. It is written at every pause so a run can resume
from the database rather than from a process that may not still exist - which
means it sits at rest, in every backup, for as long as the run is kept.

Same Fernet helper and rotation rules as Env Sync and bank details: a list of
keys, newest first, so an old row still decrypts after a rotation.
"""

from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import InvalidToken, MultiFernet

from app.core.config import Settings
from app.core.fernet_keys import multi_fernet


class AgentCryptoError(RuntimeError):
    """The key is missing or malformed, or a row will not decrypt. The message
    never contains key material or plaintext."""


def _cipher(settings: Settings) -> MultiFernet:
    return multi_fernet(settings.agent_crypto_key, setting="AGENT_FERNET_KEY")


def encrypt_messages(settings: Settings, messages: list[dict[str, Any]]) -> str:
    return _cipher(settings).encrypt(json.dumps(messages).encode()).decode()


def decrypt_messages(settings: Settings, blob: str | None) -> list[dict[str, Any]]:
    """The saved conversation, or an empty one.

    A row that will not decrypt raises rather than silently returning nothing:
    resuming a run with an empty history would re-ask the model to do work it
    has already done, and some of that work is irreversible.
    """
    if not blob:
        return []
    try:
        decoded = json.loads(_cipher(settings).decrypt(blob.encode()).decode())
    except (InvalidToken, ValueError) as exc:
        raise AgentCryptoError("This run's saved conversation could not be read.") from exc
    if not isinstance(decoded, list):
        raise AgentCryptoError("This run's saved conversation is malformed.")
    return decoded
