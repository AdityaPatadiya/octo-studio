import json
import logging
import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


class OpenRouterError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class OpenRouterClient:
    """Async client for the OpenRouter chat completions API."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._headers = {
            "Authorization": f"Bearer {settings.openrouter_api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://octo-studio.dev",
            "X-Title": "Octo Studio",
        }

    async def chat(
        self,
        system_prompt: str,
        user_message: str,
        model: str | None = None,
        json_mode: bool = False,
    ) -> str:
        """Send a chat completion request and return the assistant's message content."""
        model = model or self.settings.default_model

        payload: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "temperature": 0.3,
            "max_tokens": 32768,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        logger.info(
            "OpenRouter request: model=%s, prompt_len=%d, json_mode=%s",
            model, len(user_message), json_mode,
        )

        async with httpx.AsyncClient(timeout=self.settings.request_timeout) as client:
            resp = await client.post(
                self.settings.openrouter_base_url,
                json=payload,
                headers=self._headers,
            )

            if resp.status_code != 200:
                logger.error("OpenRouter error %d: %s", resp.status_code, resp.text[:500])
                raise OpenRouterError(resp.status_code, f"OpenRouter API error: {resp.text[:300]}")

            data = resp.json()

            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError) as exc:
                raise OpenRouterError(500, f"Unexpected OpenRouter response structure: {exc}")

            logger.info("OpenRouter response: model=%s, response_len=%d", model, len(content))
            return content

    @staticmethod
    def parse_json(raw: str) -> dict:
        """Extract JSON from an LLM response, stripping markdown fences if present."""
        text = raw.strip()
        if text.startswith("```"):
            # Remove opening fence (```json or ```)
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            # Remove closing fence
            text = text.rsplit("```", 1)[0]
        return json.loads(text)
