import pytest
from argon2 import extract_parameters
from argon2.low_level import Type

from personal_learning_app.auth import PASSWORD_HASH, PasswordValidationError, validate_password


@pytest.mark.parametrize(
    "password", ["a" * 15, "a" * 128, "한글 공백 비밀번호 충분한 길이", " " * 15, "😀" * 128]
)
def test_password_policy_accepts_boundaries_and_preserves_content(password):
    validate_password(password)


@pytest.mark.parametrize("password", ["", "a" * 14, "a" * 129, "비밀" * 65, "a" * 15 + "\ud800"])
def test_password_policy_rejects_invalid_input_without_echo(password):
    with pytest.raises(PasswordValidationError) as error:
        validate_password(password)
    assert password not in str(error.value) or password == ""


def test_argon2id_parameters_salt_and_exact_password_verification():
    password = "  한글 비밀번호를 그대로 보존합니다  "
    encoded = PASSWORD_HASH.hash(password)
    parameters = extract_parameters(encoded)
    assert parameters.type == Type.ID
    assert (parameters.memory_cost, parameters.time_cost, parameters.parallelism) == (65536, 3, 4)
    assert PASSWORD_HASH.verify(password, encoded)
    assert not PASSWORD_HASH.verify(password.strip(), encoded)
    assert PASSWORD_HASH.hash(password) != encoded
    assert password not in encoded
