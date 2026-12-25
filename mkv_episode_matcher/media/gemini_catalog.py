"""Discover selectable Gemini model IDs without sending media or prompts."""

from __future__ import annotations

import re

import requests

MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_MODEL = re.compile(r"models/(gemini-[a-z0-9][a-z0-9._-]{0,71})")


class GeminiCatalogError(RuntimeError):
    pass


def _sort_key(model: dict[str, str]) -> tuple:
    return tuple(
        (1, int(part)) if part.isdecimal() else (0, part)
        for part in re.split(r"(\d+)", model["value"])
    )


def _models_from_page(rows: list) -> dict[str, dict[str, str]]:
    models = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        match = _MODEL.fullmatch(row["name"])
        methods = row.get("supportedGenerationMethods")
        if (
            not match
            or not isinstance(methods, list)
            or "generateContent" not in methods
        ):
            continue
        model = match[1]
        # Keep out modality-specific models that don't produce text JSON.
        if {"image", "tts", "audio", "live", "robotics"}.intersection(model.split("-")):
            continue
        models[model] = {"value": model, "label": model}
    return models


def list_gemini_models(api_key: str, *, get=requests.get) -> list[dict[str, str]]:
    if not api_key:
        raise GeminiCatalogError("Save a Gemini API key before updating models.")
    models: dict[str, dict[str, str]] = {}
    page_token = None
    seen_tokens = set()
    for _ in range(6):
        params = {"pageSize": 1000}
        if page_token:
            params["pageToken"] = page_token
        try:
            response = get(
                MODELS_URL,
                params=params,
                headers={"x-goog-api-key": api_key},
                timeout=(3, 7),
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise GeminiCatalogError(
                    f"Gemini model update failed (HTTP {response.status_code})."
                )
            payload = response.json()
        except (requests.RequestException, ValueError):
            raise GeminiCatalogError(
                "Could not retrieve the Gemini model catalog."
            ) from None
        if not isinstance(payload, dict) or not isinstance(
            payload.get("models", []), list
        ):
            raise GeminiCatalogError("Gemini returned an invalid model catalog.")
        models.update(_models_from_page(payload.get("models", [])))
        page_token = payload.get("nextPageToken")
        if not page_token:
            if not models:
                raise GeminiCatalogError(
                    "Gemini returned no compatible text generation models."
                )
            return sorted(models.values(), key=_sort_key, reverse=True)
        if (
            not isinstance(page_token, str)
            or len(page_token) > 2048
            or page_token in seen_tokens
        ):
            raise GeminiCatalogError("Gemini returned an invalid model catalog page.")
        seen_tokens.add(page_token)
    raise GeminiCatalogError("Gemini returned too many model catalog pages.")
