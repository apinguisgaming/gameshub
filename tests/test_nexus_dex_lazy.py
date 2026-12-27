import re
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "games" / "singleplayer" / "nexus_dex" / "static" / "app.js"


def _read_app_js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_encounter_data_is_deferred_out_of_load_all_data():
    src = _read_app_js()
    match = re.search(r"async function loadAllData\(\)\s*\{.*?\n    \}", src, re.DOTALL)
    assert match, "loadAllData() not found in app.js"
    load_all_body = match.group(0)
    assert "EncounterData.json" not in load_all_body, (
        "EncounterData.json must not be fetched eagerly in loadAllData()"
    )


def test_ensure_encounter_data_loader_is_memoized_and_used():
    src = _read_app_js()
    assert "async function ensureEncounterData()" in src
    assert "EncounterData.json" in src
    assert "encounterDataPromise = null" in src

    bento_match = re.search(r"async function renderBentoEncounters\(p\)\s*\{.*?\n    \}", src, re.DOTALL)
    assert bento_match, "renderBentoEncounters(p) must be async"
    assert "await ensureEncounterData()" in bento_match.group(0)

    page_match = re.search(r"async function renderEncountersPage\(\)\s*\{.*?\n    \}", src, re.DOTALL)
    assert page_match, "renderEncountersPage() must be async"
    assert "await ensureEncounterData()" in page_match.group(0)


def test_all_dynamic_images_are_lazy_and_async_decoded():
    src = _read_app_js()
    img_tags = re.findall(r"<img\b[^>]*>", src)
    assert img_tags, "Expected dynamic <img> tags in app.js"
    for tag in img_tags:
        assert 'loading="lazy"' in tag, f"Missing loading=\"lazy\" on {tag}"
        assert 'decoding="async"' in tag, f"Missing decoding=\"async\" on {tag}"


def test_cloud_save_uses_gamehub_storage_with_debounce_and_flush():
    src = _read_app_js()
    assert "GameHub.storage.save" in src
    assert "GameHub.storage.load" in src
    assert "CLOUD_SAVE_DEBOUNCE_MS" in src
    assert "flushCloudSave(true)" in src
    assert "addEventListener('pagehide'" in src
    assert "addEventListener('visibilitychange'" in src
