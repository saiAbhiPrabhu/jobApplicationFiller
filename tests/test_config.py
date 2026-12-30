from decimal import Decimal

import pytest

from app.config import ConfigError, load_config


def write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


def test_missing_file_gives_defaults(tmp_path):
    c = load_config(tmp_path / "none.toml")
    assert c.confidence == 0.85 and c.spending_cap == Decimal("0.50")
    assert c.drafting is False and c.time_limits.model_call_s == 20 and c.time_limits.max_pages == 30
    assert c.hotkeys.talk == "Ctrl+Alt+Shift+T"
    assert c.provider and c.model and c.price_in is not None  # filled from the adapter


def test_values_override(tmp_path):
    c = load_config(write(tmp_path, 'confidence = 0.9\ndrafting = true\n[time_limits]\nmodel_call_s = 10\n'))
    assert c.confidence == 0.9 and c.drafting and c.time_limits.model_call_s == 10


@pytest.mark.parametrize("text,name", [
    ("confidence = 2", "confidence"),
    ('spending_cap = "lots"', "spending_cap"),
    ("[time_limits]\nmodel_call_s = 0", "time_limits.model_call_s"),
    ('verbosity = "loud"', "verbosity"),
    ("surprise = 1", "surprise"),
    ('provider = "nope"', "provider"),
])
def test_bad_value_names_setting(tmp_path, text, name):
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, text))
    assert name in str(e.value)


def test_bad_toml(tmp_path):
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(write(tmp_path, "this is = = bad"))


@pytest.mark.parametrize("text", ['api_key = "x"', '[model_options]\nsecret = "x"', 'model = "AIza' + "x" * 35 + '"'])
def test_refuses_api_key(tmp_path, text):
    with pytest.raises(ConfigError, match="API key") as e:
        load_config(write(tmp_path, text))
    assert "AIza" not in str(e.value)
