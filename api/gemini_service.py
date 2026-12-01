import json
import os
import time

from google import genai
from google.genai import types

_client = None

# How long (seconds) to wait for Gemini before giving up on one call.
# The mobile app times out quickly too, so a short limit is better than waiting a minute.
DEFAULT_TIMEOUT_SECONDS = 12


def get_client():
    global _client
    if _client is None:
        api_key = os.environ.get('GEMINI_API_KEY')
        if not api_key:
            raise ValueError("GEMINI_API_KEY not set in environment")
        timeout = float(os.environ.get('GEMINI_TIMEOUT_SECONDS', DEFAULT_TIMEOUT_SECONDS))
        _client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=int(timeout * 1000),  # milliseconds
                retry_options=types.HttpRetryOptions(attempts=1),  # we retry ourselves below
            ),
        )
    return _client


def _models_to_try():
    """Main model first, then an optional fallback model (set GEMINI_FALLBACK_MODEL in .env)."""
    models = [os.environ.get('GEMINI_MODEL', 'gemini-3.5-flash-lite')]
    fallback = os.environ.get('GEMINI_FALLBACK_MODEL', '').strip()
    if fallback and fallback not in models:
        models.append(fallback)
    return models


def _generate(prompt: str) -> str:
    """Call Gemini with a short timeout. If it fails, retry once, or switch to the fallback model."""
    client = get_client()
    models = _models_to_try()
    # With a fallback model each model is tried once; with a single model we try it twice.
    attempts_per_model = 1 if len(models) > 1 else 2
    last_error = None
    for model in models:
        for attempt in range(attempts_per_model):
            try:
                response = client.models.generate_content(model=model, contents=prompt)
                return response.text.strip()
            except Exception as e:  # network error, timeout, 503 "high demand", ...
                last_error = e
                if getattr(e, 'code', None) == 429:
                    # Daily quota is used up for this model: retrying only wastes more quota.
                    break
                if attempt < attempts_per_model - 1:
                    time.sleep(1)
    raise last_error


def identify_medicine(medicine_name: str) -> dict:
    """
    Takes a medicine name (in any language) and returns structured info.
    Returns: { "standardName": str, "activeIngredient": str, "confidence": str }
    """
    prompt = f"""You are a pharmacist assistant. Given a medicine name, return ONLY a JSON object with no extra text.

Medicine name: "{medicine_name}"

Return exactly this JSON format:
{{
  "standardName": "the standard English medicine name",
  "activeIngredient": "the active ingredient(s)",
  "confidence": "high" or "medium" or "low"
}}

If the name is misspelled (e.g. "Asprin"), correct it.
If the name is in Arabic or Turkish, translate it to the standard English name.
Return ONLY the JSON, nothing else."""

    text = _generate(prompt)

    # Remove markdown code blocks if present
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()

    return json.loads(text)
