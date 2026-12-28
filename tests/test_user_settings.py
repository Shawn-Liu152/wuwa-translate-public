import json

import pytest

from web.user_settings import DEFAULT_PROXY, UserSettingsStore


class FakeCredentialStore:
    def __init__(self):
        self.secret = ""

    def read(self) -> str:
        return self.secret

    def write(self, secret: str) -> None:
        self.secret = secret

    def delete(self) -> None:
        self.secret = ""


class FailingCredentialStore:
    def read(self) -> str:
        raise OSError("credential backend unavailable")

    def write(self, secret: str) -> None:
        raise OSError("credential backend unavailable")

    def delete(self) -> None:
        raise OSError("credential backend unavailable")


class ReadFailingCredentialStore(FakeCredentialStore):
    def read(self) -> str:
        raise OSError("credential read unavailable")


class WriteFailingCredentialStore(FakeCredentialStore):
    def write(self, secret: str) -> None:
        raise OSError("credential write unavailable")


def test_first_read_has_fixed_proxy_and_no_model_or_endpoint(tmp_path):
    store = UserSettingsStore(
        tmp_path / "settings.json", credential_store=FakeCredentialStore()
    )

    public = store.get_public_settings()

    assert public == {
        **__import__("web.performance_options",fromlist=["PERFORMANCE_DEFAULTS"]).PERFORMANCE_DEFAULTS,
        "task_root":"", "task_disk_limit_gb":20,
        "version": 1,
        "proxy": DEFAULT_PROXY,
        "base_url": "",
        "model": "",
        "round2_model": "",
        "batch_size": 28,
        "local_whisper": False,
        "api_key_configured": False,
        "api_key_persistence": "none",
        "credential_warning": "",
    }


def test_non_secret_settings_survive_a_new_store_instance(tmp_path):
    path = tmp_path / "settings.json"
    credentials = FakeCredentialStore()
    first = UserSettingsStore(path, credential_store=credentials)

    first.update({
        "proxy": "http://127.0.0.1:9000",
        "base_url": "https://api.example.test/v1",
        "model": "chosen-model",
        "round2_model": "review-model",
        "batch_size": 12,
        "local_whisper": True,
    })

    second = UserSettingsStore(path, credential_store=credentials)
    public = second.get_public_settings()
    assert public["proxy"] == "http://127.0.0.1:9000"
    assert public["base_url"] == "https://api.example.test/v1"
    assert public["model"] == "chosen-model"
    assert public["round2_model"] == "review-model"
    assert public["batch_size"] == 12
    assert public["local_whisper"] is True


def test_unknown_fields_are_not_written_and_corrupt_json_falls_back(tmp_path):
    path = tmp_path / "settings.json"
    store = UserSettingsStore(path, credential_store=FakeCredentialStore())
    store.update({"model": "kept-model", "workflow_mode": "quality"})

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["model"] == "kept-model"
    assert "workflow_mode" not in stored

    path.write_text("{not valid json", encoding="utf-8")
    recovered = UserSettingsStore(
        path, credential_store=FakeCredentialStore()
    ).get_public_settings()
    assert recovered["proxy"] == DEFAULT_PROXY
    assert recovered["model"] == ""


def test_api_key_uses_credential_store_and_never_enters_public_json(tmp_path):
    path = tmp_path / "settings.json"
    credentials = FakeCredentialStore()
    first = UserSettingsStore(path, credential_store=credentials)

    public = first.update({
        "model": "chosen-model",
        "base_url": "https://api.example.test/v1",
        "api_key": "super-secret-value",
    })

    assert public["api_key_configured"] is True
    assert public["api_key_persistence"] == "secure"
    assert "super-secret-value" not in json.dumps(public)
    assert "super-secret-value" not in path.read_text(encoding="utf-8")
    second = UserSettingsStore(path, credential_store=credentials)
    assert second.get_public_settings()["api_key_configured"] is True
    assert second.resolve_api_key() == "super-secret-value"


def test_explicit_session_key_does_not_write_credential_or_settings(tmp_path):
    path = tmp_path / "settings.json"
    credentials = FakeCredentialStore()
    store = UserSettingsStore(path, credential_store=credentials)
    store.update({"base_url": "https://api.example.test/v1", "api_key": "older-saved", "api_key_storage": "secure"})

    public = store.update({"base_url": "https://api.example.test/v1", "api_key": "current-session", "api_key_storage": "session"})

    assert public["api_key_persistence"] == "session"
    assert store.resolve_api_key() == "current-session"
    assert json.loads(credentials.read())["key"] == "older-saved"
    assert "current-session" not in path.read_text(encoding="utf-8")
    restarted = UserSettingsStore(path, credential_store=credentials)
    assert restarted.resolve_api_key() == "older-saved"


def test_updating_other_fields_does_not_delete_saved_api_key(tmp_path):
    credentials = FakeCredentialStore()
    store = UserSettingsStore(
        tmp_path / "settings.json", credential_store=credentials
    )
    store.update({"base_url": "https://api.example.test/v1", "api_key": "super-secret-value"})

    store.update({"model": "new-model", "api_key": ""})

    assert store.resolve_api_key() == "super-secret-value"
    assert store.get_public_settings()["api_key_configured"] is True


def test_delete_api_key_removes_secure_credential(tmp_path):
    credentials = FakeCredentialStore()
    store = UserSettingsStore(
        tmp_path / "settings.json", credential_store=credentials
    )
    store.update({"base_url": "https://api.example.test/v1", "api_key": "super-secret-value"})

    public = store.delete_api_key()

    assert public["api_key_configured"] is False
    assert public["api_key_persistence"] == "none"
    assert store.resolve_api_key() == ""


def test_unavailable_secure_store_keeps_key_in_session_only(tmp_path):
    path = tmp_path / "settings.json"
    store = UserSettingsStore(path, credential_store=FailingCredentialStore())

    public = store.update({
        "model": "chosen-model",
        "base_url": "https://api.example.test/v1",
        "api_key": "session-only-secret",
    })

    assert public["api_key_configured"] is True
    assert public["api_key_persistence"] == "session"
    assert "仅本次会话" in public["credential_warning"]
    assert store.resolve_api_key() == "session-only-secret"
    assert "session-only-secret" not in path.read_text(encoding="utf-8")
    restarted = UserSettingsStore(path, credential_store=FailingCredentialStore())
    assert restarted.get_public_settings()["api_key_configured"] is False
    assert restarted.resolve_api_key() == ""


def test_session_only_key_can_be_forgotten_when_secure_store_is_unavailable(tmp_path):
    store = UserSettingsStore(
        tmp_path / "settings.json", credential_store=FailingCredentialStore()
    )
    store.update({"base_url": "https://api.example.test/v1", "api_key": "session-only-secret"})

    public = store.delete_api_key()

    assert public["api_key_configured"] is False
    assert public["api_key_persistence"] == "none"
    assert store.resolve_api_key() == ""


def test_secure_store_read_failure_is_exposed_without_returning_a_secret(tmp_path):
    store = UserSettingsStore(
        tmp_path / "settings.json",
        credential_store=ReadFailingCredentialStore(),
    )

    public = store.get_public_settings()

    assert public["api_key_configured"] is False
    assert public["api_key_persistence"] == "none"
    assert "系统安全存储不可用" in public["credential_warning"]


def test_forgetting_session_fallback_also_deletes_an_older_secure_key(tmp_path):
    credentials = WriteFailingCredentialStore()
    credentials.secret = "older-secure-secret"
    store = UserSettingsStore(
        tmp_path / "settings.json", credential_store=credentials
    )

    public = store.update({"base_url": "https://api.example.test/v1", "api_key": "new-session-secret"})
    assert public["api_key_persistence"] == "session"

    public = store.delete_api_key()

    assert credentials.secret == ""
    assert public["api_key_configured"] is False
    assert public["api_key_persistence"] == "none"
    assert store.resolve_api_key() == ""


@pytest.mark.parametrize("other", [
    "https://other.example.test/v1", "https://api.example.test:444/v1",
    "https://api.example.test/tenant-b/v1", "https://api.example.test/V1",
])
def test_saved_key_cannot_follow_endpoint_change(tmp_path, other):
    credentials = FakeCredentialStore()
    store = UserSettingsStore(tmp_path / "settings.json", credential_store=credentials)
    store.update({"base_url": "https://api.example.test/v1", "api_key": "fake-a"})
    original_record = credentials.read()
    assert store.resolve_api_key(base_url=other) == ""
    store.update({"base_url": other})
    assert not store.get_public_settings()["api_key_configured"]
    assert store.resolve_api_key() == ""
    assert credentials.read() == original_record
    assert store.resolve_api_key(base_url="https://API.EXAMPLE.TEST/v1/") == "fake-a"


def test_session_endpoint_and_key_expire_together(tmp_path):
    credentials = FakeCredentialStore()
    path = tmp_path / "settings.json"
    store = UserSettingsStore(path, credential_store=credentials)
    store.update({"base_url": "https://a.test/v1", "api_key": "fake-a"})
    record = credentials.read()
    store.update({"base_url": "https://b.test/v1", "api_key": "fake-b",
                  "api_key_storage": "session"})
    assert store.resolve_api_key(base_url="https://b.test/v1") == "fake-b"
    assert store.resolve_api_key(base_url="https://a.test/v1") == ""
    store.update({"model": "another-model"})
    assert store.get_public_settings()["base_url"] == "https://b.test/v1"
    assert json.loads(path.read_text())["base_url"] == "https://a.test/v1"
    restarted = UserSettingsStore(path, credential_store=credentials)
    assert restarted.get_public_settings()["base_url"] == "https://a.test/v1"
    assert restarted.resolve_api_key() == "fake-a"
    assert restarted.resolve_api_key(base_url="https://b.test/v1") == ""
    assert credentials.read() == record


def test_legacy_key_is_preserved_but_never_automatically_bound(tmp_path):
    credentials = FakeCredentialStore()
    credentials.secret = "legacy-fake-key"
    store = UserSettingsStore(tmp_path / "settings.json", credential_store=credentials)
    public = store.update({"base_url": "https://a.test/v1"})
    assert not public["api_key_configured"]
    assert "重新输入" in public["credential_warning"]
    assert store.resolve_api_key() == ""
    assert credentials.read() == "legacy-fake-key"


def test_failed_secure_write_keeps_previous_endpoint_on_disk(tmp_path):
    credentials = FakeCredentialStore()
    path = tmp_path / "settings.json"
    store = UserSettingsStore(path, credential_store=credentials)
    store.update({"base_url": "https://a.test/v1", "api_key": "fake-a"})
    failed = WriteFailingCredentialStore()
    failed.secret = credentials.secret
    store.credential_store = failed
    public = store.update({"base_url": "https://b.test/v1", "api_key": "fake-b"})
    assert public["api_key_persistence"] == "session"
    assert store.resolve_api_key() == "fake-b"
    restarted = UserSettingsStore(path, credential_store=failed)
    assert restarted.resolve_api_key() == "fake-a"
    assert restarted.resolve_api_key(base_url="https://b.test/v1") == ""


def test_invalid_key_update_does_not_mutate_settings_or_credentials(tmp_path):
    credentials = FakeCredentialStore()
    path = tmp_path / "settings.json"
    store = UserSettingsStore(path, credential_store=credentials)
    store.update({"base_url": "https://a.test/v1", "api_key": "fake-a"})
    before = path.read_bytes(), credentials.read()
    with pytest.raises(ValueError):
        store.update({"base_url": "https://b.test/v1", "api_key": "fake-b",
                      "api_key_storage": "invalid"})
    assert (path.read_bytes(), credentials.read()) == before


def test_new_and_legacy_credential_targets_are_separate_and_forget_is_explicit(tmp_path):
    from web.user_settings import CREDENTIAL_TARGET, LEGACY_CREDENTIAL_TARGET
    assert CREDENTIAL_TARGET != LEGACY_CREDENTIAL_TARGET
    current = FakeCredentialStore()
    legacy = FakeCredentialStore()
    legacy.secret = "old-fake-key"
    store = UserSettingsStore(tmp_path / "settings.json", credential_store=current,
                              legacy_credential_store=legacy)
    public = store.update({"base_url": "https://a.test/v1"})
    assert not public["api_key_configured"]
    assert "重新输入" in public["credential_warning"]
    assert store.resolve_api_key() == ""
    store.update({"base_url": "https://b.test/v1", "api_key": "new-fake-key"})
    assert legacy.secret == "old-fake-key"
    assert store.resolve_api_key() == "new-fake-key"
    restarted = UserSettingsStore(store.path, credential_store=current,
                                  legacy_credential_store=legacy)
    assert restarted.resolve_api_key() == "new-fake-key"
    restarted.delete_api_key()
    assert current.secret == legacy.secret == ""


def test_settings_write_failure_cannot_create_mismatched_pair(tmp_path, monkeypatch):
    current = FakeCredentialStore()
    store = UserSettingsStore(tmp_path / "settings.json", credential_store=current)
    store.update({"base_url": "https://a.test/v1", "api_key": "fake-a"})
    def fail_write(settings):
        raise OSError("synthetic disk failure")
    monkeypatch.setattr(store, "_write_non_secret", fail_write)
    with pytest.raises(OSError):
        store.update({"base_url": "https://b.test/v1", "api_key": "fake-b"})
    restarted = UserSettingsStore(store.path, credential_store=current)
    assert restarted.get_public_settings()["base_url"] == "https://a.test/v1"
    assert restarted.resolve_api_key() == ""
    assert restarted.resolve_api_key(base_url="https://b.test/v1") == "fake-b"
