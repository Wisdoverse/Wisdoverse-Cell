"""
Tests for SecretStr migration in shared.config.Settings.

Verifies that sensitive fields are wrapped in SecretStr so that
str(field) never leaks the actual value, while .get_secret_value()
still returns the plaintext when needed.
"""

import os

import pytest
from pydantic import SecretStr, ValidationError


@pytest.fixture()
def secret_settings(monkeypatch):
    """Create a Settings instance with known secret values."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key-12345")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key-12345")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key-12345")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-12345")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key-12345")
    monkeypatch.setenv("POSTGRES_PASSWORD", "pg-pass-secret")
    monkeypatch.setenv("REDIS_PASSWORD", "redis-pass-secret")
    monkeypatch.setenv("MILVUS_TOKEN", "milvus-tok-secret")
    monkeypatch.setenv("FEISHU_APP_SECRET", "fs-app-secret")
    monkeypatch.setenv("FEISHU_ENCRYPT_KEY", "fs-enc-key")
    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "fs-verify-tok")
    monkeypatch.setenv("WECOM_SECRET", "wc-secret")
    monkeypatch.setenv("WECOM_TOKEN", "wc-token")
    monkeypatch.setenv("WECOM_ENCODING_AES_KEY", "wc-aes-key")
    monkeypatch.setenv("GITLAB_QA_TOKEN", "gl-qa-tok")
    monkeypatch.setenv("OPENPROJECT_API_KEY", "op-api-key")
    monkeypatch.setenv("OPENCLAW_GATEWAY_TOKEN", "oc-gw-tok")
    monkeypatch.setenv("SECRET_KEY", "my-secret-key-value")
    monkeypatch.setenv("A2A_JWT_SECRET", "my-a2a-jwt-secret")

    from shared.config import Settings

    return Settings()


class TestSecretStrFields:
    """Ensure secret fields are SecretStr and never leak via str()."""

    def test_anthropic_api_key_is_secret(self, secret_settings):
        assert isinstance(secret_settings.anthropic_api_key, SecretStr)
        assert "test-anthropic-key-12345" not in str(secret_settings.anthropic_api_key)
        assert "**********" in str(secret_settings.anthropic_api_key)

    def test_secret_value_accessible(self, secret_settings):
        assert secret_settings.anthropic_api_key.get_secret_value() == "test-anthropic-key-12345"

    def test_litellm_provider_keys_are_secret(self, secret_settings):
        assert isinstance(secret_settings.openai_api_key, SecretStr)
        assert isinstance(secret_settings.openrouter_api_key, SecretStr)
        assert isinstance(secret_settings.gemini_api_key, SecretStr)
        assert isinstance(secret_settings.google_api_key, SecretStr)
        assert secret_settings.openai_api_key.get_secret_value() == "test-openai-key-12345"

    def test_postgres_password_is_secret(self, secret_settings):
        assert isinstance(secret_settings.postgres_password, SecretStr)
        assert secret_settings.postgres_password.get_secret_value() == "pg-pass-secret"

    def test_redis_password_is_secret(self, secret_settings):
        assert isinstance(secret_settings.redis_password, SecretStr)
        assert secret_settings.redis_password.get_secret_value() == "redis-pass-secret"

    def test_milvus_token_is_secret(self, secret_settings):
        assert isinstance(secret_settings.milvus_token, SecretStr)

    def test_feishu_app_secret_is_secret(self, secret_settings):
        assert isinstance(secret_settings.feishu_app_secret, SecretStr)

    def test_wecom_secret_is_secret(self, secret_settings):
        assert isinstance(secret_settings.wecom_secret, SecretStr)

    def test_secret_key_is_secret(self, secret_settings):
        assert isinstance(secret_settings.secret_key, SecretStr)

    def test_a2a_jwt_secret_is_secret(self, secret_settings):
        assert isinstance(secret_settings.a2a_jwt_secret, SecretStr)

    def test_all_secret_fields_are_secretstr(self, secret_settings):
        """All secret fields must be SecretStr."""
        secret_fields = [
            "anthropic_api_key",
            "openai_api_key",
            "openrouter_api_key",
            "gemini_api_key",
            "google_api_key",
            "postgres_password",
            "redis_password",
            "milvus_token",
            "feishu_app_secret",
            "feishu_encrypt_key",
            "feishu_verification_token",
            "wecom_secret",
            "wecom_token",
            "wecom_encoding_aes_key",
            "gitlab_qa_token",
            "openproject_api_key",
            "openclaw_gateway_token",
            "secret_key",
            "a2a_jwt_secret",
        ]
        for field_name in secret_fields:
            val = getattr(secret_settings, field_name)
            assert isinstance(val, SecretStr), f"{field_name} should be SecretStr, got {type(val)}"


class TestEmptySecrets:
    """SecretStr with empty string must be valid."""

    def test_empty_secret_works(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "")
        from shared.config import Settings

        s = Settings()
        assert isinstance(s.anthropic_api_key, SecretStr)
        assert s.anthropic_api_key.get_secret_value() == ""


class TestDatabaseUrl:
    """database_url property must still embed the actual password."""

    def test_database_url_contains_password(self, secret_settings):
        url = secret_settings.database_url
        assert "pg-pass-secret" in url
        assert "postgresql+asyncpg://" in url

    def test_database_read_url_contains_password(self, secret_settings, monkeypatch):
        monkeypatch.setattr(secret_settings, "db_read_host", "replica-host")
        url = secret_settings.database_read_url
        assert "pg-pass-secret" in url


class TestRedisUrl:
    """redis_url property must still embed the actual password."""

    def test_redis_url_with_password(self, secret_settings):
        url = secret_settings.redis_url
        assert "redis-pass-secret" in url
        assert url.startswith("redis://:")

    def test_redis_url_without_password(self, monkeypatch):
        from shared.config import Settings

        s = Settings()
        # redis_password defaults to None
        url = s.redis_url
        assert "redis://" in url
        # No password segment
        assert ":@" not in url

    def test_redis_event_bus_url_with_password(self, secret_settings):
        url = secret_settings.redis_event_bus_url
        assert "redis-pass-secret" in url


class TestNatsConfig:
    """NATS settings must support both single-node and clustered JetStream."""

    def test_nats_stream_replicas_defaults_to_single_node(self, monkeypatch):
        from shared.config import Settings

        for key in tuple(os.environ):
            if key.upper() == "NATS_STREAM_REPLICAS":
                monkeypatch.delenv(key)
        settings = Settings(_env_file=None)

        assert settings.nats_stream_replicas == 1

    def test_nats_stream_replicas_uses_configured_cluster_size(self, monkeypatch):
        from shared.config import Settings

        monkeypatch.setenv("NATS_STREAM_REPLICAS", "3")

        assert Settings(_env_file=None).nats_stream_replicas == 3

    @pytest.mark.parametrize("replicas", [0, -1])
    def test_nats_stream_replicas_must_be_positive(self, replicas):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="nats_stream_replicas"):
            Settings(_env_file=None, nats_stream_replicas=replicas)


class TestEnvFileContract:
    """Repository-level .env files include non-Python operational keys."""

    def test_settings_ignores_unowned_env_file_keys(self, monkeypatch, tmp_path):
        from shared.config import Settings

        monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)

        env_file = tmp_path / "cell.env"
        env_file.write_text(
            "\n".join(
                [
                    "COMPOSE_PROJECT_NAME=wisdoverse-cell",
                    "NEXTAUTH_URL=http://localhost:3000",
                    "WEBUI_BOOTSTRAP_ADMIN_ENABLED=false",
                    "POSTGRES_REPLICATION_PASSWORD=replicator",
                    "POSTGRES_PASSWORD=pg-secret",
                ]
            ),
            encoding="utf-8",
        )

        settings = Settings(_env_file=env_file)

        assert settings.postgres_password.get_secret_value() == "pg-secret"
        assert not hasattr(settings, "compose_project_name")

    def test_standard_otlp_endpoint_env_is_supported(self, monkeypatch):
        from shared.config import Settings

        monkeypatch.delenv("OTEL_ENDPOINT", raising=False)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo:4317")

        settings = Settings(_env_file=None)

        assert settings.otel_exporter_otlp_endpoint == "http://tempo:4317"
        assert settings.resolved_otel_endpoint == "http://tempo:4317"

    def test_repo_otel_endpoint_alias_takes_precedence(self, monkeypatch):
        from shared.config import Settings

        monkeypatch.setenv("OTEL_ENDPOINT", "http://otel-collector:4317")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo:4317")

        settings = Settings(_env_file=None)

        assert settings.resolved_otel_endpoint == "http://otel-collector:4317"


class TestNonSecretFieldsUnchanged:
    """pm_api_key and internal_service_key stay as plain str."""

    def test_pm_api_key_is_str(self, secret_settings):
        assert isinstance(secret_settings.pm_api_key, str)

    def test_internal_service_key_is_str(self, secret_settings):
        assert isinstance(secret_settings.internal_service_key, str)

    def test_internal_transport_protection_is_str(self, secret_settings):
        assert isinstance(secret_settings.internal_transport_protection, str)


class TestProductionSecretValidation:
    """Production config must fail closed when required secrets are default or empty."""

    def test_production_rejects_default_or_empty_secrets(self):
        from shared.config import Settings

        with pytest.raises(
            ValidationError, match="production settings require explicit security values"
        ):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="",
                redis_password="",
                anthropic_api_key="",
                openai_api_key="",
                openrouter_api_key="",
                gemini_api_key="",
                google_api_key="",
                secret_key="change-me-in-production",
                pm_api_key="",
                internal_service_key="",
                a2a_jwt_secret="change-me-in-production-a2a",
            )

    def test_production_accepts_required_secrets(self):
        from shared.config import Settings

        settings = Settings(
            _env_file=None,
            app_env="production",
            postgres_password="pg-secret",
            redis_password="redis-secret",
            anthropic_api_key="llm-secret",
            secret_key="secret-key",
            pm_api_key="pm-key",
            internal_service_key="internal-key",
            internal_transport_protection="trusted_private_network",
            otel_endpoint="http://tempo:4317",
            control_plane_enabled=True,
            control_plane_approval_enforced=True,
            a2a_jwt_secret="a2a-secret",
        )
        assert settings.app_env == "production"

    def test_production_rejects_missing_internal_transport_protection(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="INTERNAL_TRANSPORT_PROTECTION"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="llm-secret",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                control_plane_enabled=True,
                control_plane_approval_enforced=True,
                a2a_jwt_secret="a2a-secret",
            )

    def test_production_rejects_disabled_control_plane_approval(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="CONTROL_PLANE_APPROVAL_ENFORCED"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="llm-secret",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                control_plane_enabled=True,
                control_plane_approval_enforced=False,
                a2a_jwt_secret="a2a-secret",
            )

    def test_production_accepts_openai_litellm_models_without_anthropic_key(self):
        from shared.config import Settings

        settings = Settings(
            _env_file=None,
            app_env="production",
            postgres_password="pg-secret",
            redis_password="redis-secret",
            anthropic_api_key="",
            openai_api_key="openai-secret",
            default_model="openai/gpt-5",
            chat_model="openai/gpt-5",
            decompose_model="openai/gpt-5",
            summary_model="openai/gpt-5-mini",
            secret_key="secret-key",
            pm_api_key="pm-key",
            internal_service_key="internal-key",
            internal_transport_protection="trusted_private_network",
            otel_endpoint="http://tempo:4317",
            control_plane_enabled=True,
            control_plane_approval_enforced=True,
            a2a_jwt_secret="a2a-secret",
        )
        assert settings.openai_api_key.get_secret_value() == "openai-secret"

    def test_production_accepts_litellm_proxy_key_for_any_model_route(self):
        from shared.config import Settings

        settings = Settings(
            _env_file=None,
            app_env="production",
            postgres_password="pg-secret",
            redis_password="redis-secret",
            anthropic_api_key="",
            openai_api_key="proxy-secret",
            litellm_api_base="https://litellm.internal/v1",
            default_model="anthropic/claude-sonnet-4-20250514",
            chat_model="anthropic/claude-sonnet-4-20250514",
            decompose_model="openrouter/google/gemini-2.5-pro",
            summary_model="gemini/gemini-2.5-flash",
            secret_key="secret-key",
            pm_api_key="pm-key",
            internal_service_key="internal-key",
            internal_transport_protection="service_mesh",
            otel_exporter_otlp_endpoint="http://tempo:4317",
            control_plane_enabled=True,
            control_plane_approval_enforced=True,
            a2a_jwt_secret="a2a-secret",
        )
        assert settings.litellm_api_base == "https://litellm.internal/v1"

    def test_production_rejects_missing_otel_endpoint(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="OTEL_ENDPOINT"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="llm-secret",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                internal_transport_protection="trusted_private_network",
                control_plane_enabled=True,
                control_plane_approval_enforced=True,
                a2a_jwt_secret="a2a-secret",
            )

    def test_production_rejects_selected_openai_model_without_openai_key(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="",
                openai_api_key="",
                default_model="openai/gpt-5",
                chat_model="openai/gpt-5",
                decompose_model="openai/gpt-5",
                summary_model="openai/gpt-5-mini",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                control_plane_enabled=True,
                control_plane_approval_enforced=True,
                a2a_jwt_secret="a2a-secret",
            )

    def test_production_rejects_enabled_feishu_without_signature_secret(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="FEISHU"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="llm-secret",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                control_plane_enabled=True,
                control_plane_approval_enforced=True,
                a2a_jwt_secret="a2a-secret",
                feishu_enabled=True,
                feishu_verify_signature=False,
                feishu_encrypt_key="",
            )

    def test_production_rejects_enabled_wecom_without_callback_secrets(self):
        from shared.config import Settings

        with pytest.raises(ValidationError, match="WECOM"):
            Settings(
                _env_file=None,
                app_env="production",
                postgres_password="pg-secret",
                redis_password="redis-secret",
                anthropic_api_key="llm-secret",
                secret_key="secret-key",
                pm_api_key="pm-key",
                internal_service_key="internal-key",
                control_plane_enabled=True,
                control_plane_approval_enforced=True,
                a2a_jwt_secret="a2a-secret",
                wecom_enabled=True,
                wecom_token="",
                wecom_encoding_aes_key="",
            )
