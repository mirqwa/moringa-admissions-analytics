from datetime import date

import pytest

from pipeline.config import PROJECT_ROOT, ConfigError, load_settings

VALID_ENV = {
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5433",
    "POSTGRES_DB": "moringa_dw",
    "POSTGRES_USER": "moringa",
    "POSTGRES_PASSWORD": "secret",
}


def test_valid_environment_builds_settings():
    s = load_settings(env=dict(VALID_ENV, AS_OF_DATE="2026-11-20"))

    assert s.db.port == 5433
    assert s.db.url() == "postgresql+psycopg://moringa:secret@localhost:5433/moringa_dw"
    assert s.db.url(database="other").endswith("/other")
    assert s.as_of_date == date(2026, 11, 20)
    assert s.data_dir == PROJECT_ROOT / "data" / "raw"
    assert s.pipeline["sources"]["leads"] == "leads.csv"
    assert s.slack_webhook_url is None


def test_missing_password_fails_with_clear_message():
    env = {k: v for k, v in VALID_ENV.items() if k != "POSTGRES_PASSWORD"}

    with pytest.raises(ConfigError, match="POSTGRES_PASSWORD") as exc:
        load_settings(env=env)
    assert ".env.example" in str(exc.value)


def test_all_missing_variables_are_listed_together():
    with pytest.raises(ConfigError) as exc:
        load_settings(env={})
    for name in VALID_ENV:
        assert name in str(exc.value)


@pytest.mark.parametrize(
    ("key", "value"),
    [("POSTGRES_PORT", "not-a-port"), ("AS_OF_DATE", "20/11/2026")],
)
def test_invalid_values_are_rejected(key, value):
    with pytest.raises(ConfigError, match=key):
        load_settings(env=dict(VALID_ENV, **{key: value}))


def test_missing_pipeline_config_file_is_reported():
    with pytest.raises(ConfigError, match="not found"):
        load_settings(env=dict(VALID_ENV, PIPELINE_CONFIG="config/does_not_exist.yaml"))
