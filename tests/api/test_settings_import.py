import copy

import pytest

from apps.api.services import model_provider_service as models
from apps.api.services import search_provider_service as search
from apps.api.services import settings_export_service as export

MODEL_KEY = "sk-test-MODEL-12345"
BRAVE_KEY = "brave-test-KEY-67890"


def _install(monkeypatch, folder):
    """Act as a separate installation using this folder."""
    monkeypatch.setenv("ALPHALAB_RUNTIME_DIR", str(folder))
    for name in ("CONEXUS_MODEL_BASE_URL", "CONEXUS_MODEL_ID",
                 "CONEXUS_MODEL_API_KEY", "BRAVE_SEARCH_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def _save_sample():
    models.save_profile(
        {"id": "p1", "name": "My model", "base_url": "https://openrouter.ai/api/v1",
         "model": "some/model", "api_key": MODEL_KEY}, activate=True)
    search.save_settings({"provider": "brave", "brave_api_key": BRAVE_KEY})


def test_import_into_fresh_install_reports_missing_keys(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path / "a")
    _save_sample()
    bundle = export.export_settings()

    _install(monkeypatch, tmp_path / "b")
    report = export.apply_import(bundle)

    assert report["added"] == ["p1"]
    assert report["needs_key"] == ["p1"]
    assert report["active_id"] is None
    assert models.read_settings()["profiles"][0]["api_key"] == ""
    assert report["search_applied"] is False  # no Brave key on this installation


def test_unchanged_profile_keeps_its_stored_key(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path)
    _save_sample()
    bundle = export.export_settings()

    report = export.apply_import(bundle)

    assert report["unchanged"] == ["p1"]
    assert report["needs_key"] == []
    assert models.read_settings()["profiles"][0]["api_key"] == MODEL_KEY
    assert report["search_applied"] is True


def test_changed_url_does_not_keep_old_key(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path)
    _save_sample()
    bundle = export.export_settings()
    bundle["models"]["profiles"][0]["base_url"] = "https://other.example/v1"

    report = export.apply_import(bundle)

    assert report["changed"] == ["p1"]
    assert report["needs_key"] == ["p1"]
    assert models.read_settings()["profiles"][0]["api_key"] == ""
    assert models.read_settings()["active_id"] is None


def test_preview_writes_nothing(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path / "a")
    _save_sample()
    bundle = export.export_settings()

    _install(monkeypatch, tmp_path / "b")
    report = export.preview_import(bundle)

    assert report["added"] == ["p1"]
    assert not models.settings_path().exists()
    assert not search.settings_path().exists()


@pytest.mark.parametrize("break_it", [
    lambda b: b.update(version=2),
    lambda b: b["models"]["profiles"][0].update(base_url="http://remote.example/v1"),
    lambda b: b["models"]["profiles"][0].update(api_key="sk-leak"),
    lambda b: b["models"].update(active_id="does-not-exist"),
    lambda b: b["search"].update(provider="bing"),
    lambda b: b["models"]["profiles"][0].update(name=None),
    lambda b: b["models"]["profiles"][0].update(model=123),
    lambda b: b["models"]["profiles"][0].update(base_url=[]),
    lambda b: b["models"]["profiles"][0].update(id=True),
])
def test_invalid_import_leaves_settings_untouched(monkeypatch, tmp_path, break_it):
    _install(monkeypatch, tmp_path)
    _save_sample()
    before = (models.settings_path().read_bytes(), search.settings_path().read_bytes())
    bundle = copy.deepcopy(export.export_settings())
    break_it(bundle)

    with pytest.raises(ValueError):
        export.apply_import(bundle)

    assert (models.settings_path().read_bytes(), search.settings_path().read_bytes()) == before



def test_failure_midway_rolls_back(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path)
    _save_sample()

    model_path = models.settings_path()
    search_path = search.settings_path()

    before_model = model_path.read_bytes()
    before_search = search_path.read_bytes()

    bundle = export.export_settings()
    bundle["models"]["profiles"][0]["name"] = "Renamed"

    def boom(_settings):
        raise RuntimeError("disk full")

    monkeypatch.setattr(search, "save_settings", boom)

    with pytest.raises(RuntimeError):
        export.apply_import(bundle)

    assert model_path.read_bytes() == before_model
    assert search_path.read_bytes() == before_search

def test_import_preview_reports_existing_profiles_not_in_bundle(
    monkeypatch, tmp_path
):
    _install(monkeypatch, tmp_path)

    _save_sample()
    models.save_profile(
    {
        "id": "p2",
        "name": "Another model",
        "base_url": "http://localhost:1234/v1",
        "model": "local-model",
        "api_key": "",
    },
    activate=False,
    )

    bundle = export.export_settings()

    # Import only p1, while p2 already exists locally.
    bundle["models"]["profiles"] = [
        profile
        for profile in bundle["models"]["profiles"]
        if profile["id"] == "p1"
    ]

    report = export.preview_import(bundle)

    assert report["preserved"] == ["p2"]
    assert report["unchanged"] == ["p1"]

    # Preview must not remove or modify the existing profile.
    assert len(models.read_settings()["profiles"]) == 2

