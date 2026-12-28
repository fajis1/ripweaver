from types import SimpleNamespace

import pytest

from mkv_episode_matcher.media.gemini_catalog import (
    GeminiCatalogError,
    list_gemini_models,
)


def test_gemini_refresh_paginates_and_only_returns_compatible_ids():
    pages = iter([
        {
            "models": [
                {
                    "name": "models/gemini-2.9-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-2.9-tts",
                    "supportedGenerationMethods": ["generateContent"],
                },
            ],
            "nextPageToken": "next-page",
        },
        {
            "models": [
                {
                    "name": "models/gemini-2.10-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-embed",
                    "supportedGenerationMethods": ["embedContent"],
                },
            ]
        },
    ])
    calls = []

    def get(url, **options):
        calls.append((url, options))
        return SimpleNamespace(status_code=200, json=lambda: next(pages))

    result = list_gemini_models("fixture", get=get)
    assert [row["value"] for row in result] == ["gemini-2.10-flash", "gemini-2.9-flash"]
    assert calls[1][1]["params"]["pageToken"] == "next-page"
    assert all(not options["allow_redirects"] for _, options in calls)
    assert "fixture" not in str(result)


def test_gemini_refresh_does_not_return_provider_error_body():
    def get(*_args, **_kwargs):
        return SimpleNamespace(status_code=403, text="redacted fixture")

    with pytest.raises(GeminiCatalogError, match=r"HTTP 403\)\.$") as error:
        list_gemini_models("fixture", get=get)
    assert "fixture" not in str(error.value)


def test_gemini_refresh_requires_api_key():
    with pytest.raises(GeminiCatalogError, match="Save a Gemini API key"):
        list_gemini_models("")
