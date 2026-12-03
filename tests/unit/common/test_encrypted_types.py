import pytest
from cryptography.fernet import Fernet, InvalidToken

from neurorulegen.common.encrypted_types import Encrypted, EncryptedBytes


@pytest.fixture
def encryption_key():
    return Fernet.generate_key().decode()


def test_encrypted_value_round_trips(encryption_key):
    column_type = Encrypted(encryption_key)
    original = {"provider": "example", "enabled": True}

    stored_value = column_type.process_bind_param(original, None)

    assert stored_value != original
    assert column_type.process_result_value(stored_value, None) == original


def test_encrypted_bytes_round_trip(encryption_key):
    column_type = EncryptedBytes(encryption_key)
    original = b"private-token"

    stored_value = column_type.process_bind_param(original, None)

    assert stored_value != original
    assert column_type.process_result_value(stored_value, None) == original


def test_encrypted_types_preserve_null_values(encryption_key):
    encrypted_value = Encrypted(encryption_key)
    encrypted_bytes = EncryptedBytes(encryption_key)

    assert encrypted_value.process_bind_param(None, None) is None
    assert encrypted_value.process_result_value(None, None) is None
    assert encrypted_bytes.process_bind_param(None, None) is None
    assert encrypted_bytes.process_result_value(None, None) is None


def test_encrypted_bytes_cannot_be_decrypted_with_another_key(encryption_key):
    encrypted = EncryptedBytes(encryption_key)
    other_key = EncryptedBytes(Fernet.generate_key().decode())
    stored_value = encrypted.process_bind_param(b"private-token", None)

    with pytest.raises(InvalidToken):
        other_key.process_result_value(stored_value, None)
