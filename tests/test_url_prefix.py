"""Hinter einem Reverse Proxy unter einem Unterpfad (z. B. /spy3-app/) müssen alle Links der
Seite den Pfad tragen, während die App selbst weiter unter "/" antwortet."""
import importlib
import json
import re
import sys

import pandas as pd
import pytest

from tests.test_app_import import synthetic_prices  # noqa: F401  (Fixture)


def _load_app(monkeypatch, synthetic_prices, prefix):
    import spy3.data as d
    monkeypatch.setattr(d, "load_prices", lambda **k: synthetic_prices)
    monkeypatch.setattr(d, "load_assets", lambda **k: pd.DataFrame())
    monkeypatch.setattr(d, "load_short_treasury_returns", lambda: pd.Series(dtype=float))
    if prefix is None:
        monkeypatch.delenv("SPY3_URL_PREFIX", raising=False)
    else:
        monkeypatch.setenv("SPY3_URL_PREFIX", prefix)
    sys.modules.pop("app", None)
    return importlib.import_module("app")


@pytest.mark.parametrize("prefix, expected", [(None, "/"), ("/spy3-app/", "/spy3-app/"),
                                              ("spy3-app", "/spy3-app/"), ("/", "/")])
def test_prefix_reaches_links_and_dash(monkeypatch, synthetic_prices, prefix, expected):
    app = _load_app(monkeypatch, synthetic_prices, prefix)
    assert app.PREFIX == expected
    assert app.app.config.requests_pathname_prefix == expected
    assert app.app.get_asset_url("robot.svg") == expected + "assets/robot.svg"
    assert app.download_url("pdf").startswith(expected + "download/pdf?")
    client = app.server.test_client()           # Routen bleiben unter "/" (Proxy kürzt den Pfad)
    assert client.get("/").status_code == 200
    assert client.get("/_dash-layout").status_code == 200
    page = client.get("/").get_data(as_text=True)  # downloads.js liest den Pfad hieraus
    cfg = json.loads(re.search(r'id="_dash-config"[^>]*>(.*?)</script>', page, re.S).group(1))
    assert cfg["requests_pathname_prefix"] == expected
