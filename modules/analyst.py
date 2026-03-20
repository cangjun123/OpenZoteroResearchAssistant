from __future__ import annotations

import logging

import httpx
from openai import OpenAI


class PaperAnalyst:
    """LLM-powered paper analysis without chunking."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model_name: str,
        research_profile: str,
        system_prompt_template: str,
        user_prompt_template: str,
        input_char_limit: int = 0,
        temperature: float = 0.2,
        request_timeout_seconds: int = 900,
        connect_timeout_seconds: int = 10,
        max_retries: int = 2,
        stream: bool = True,
        trust_env_proxy: bool = False,
    ) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.http_client = httpx.Client(
            timeout=httpx.Timeout(
                timeout=float(request_timeout_seconds),
                connect=float(connect_timeout_seconds),
            ),
            trust_env=bool(trust_env_proxy),
        )
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=int(max_retries),
            http_client=self.http_client,
        )
        self.model_name = model_name
        self.research_profile = (research_profile or "").strip()
        self.system_prompt_template = system_prompt_template
        self.user_prompt_template = user_prompt_template
        self.input_char_limit = max(0, int(input_char_limit))
        self.temperature = float(temperature)
        self.stream = bool(stream)

    def analyze(self, markdown: str, paper_title: str = "") -> str:
        paper_markdown = (markdown or "").strip()
        if not paper_markdown:
            raise ValueError("Empty paper markdown")

        if self.input_char_limit > 0 and len(paper_markdown) > self.input_char_limit:
            self.logger.warning(
                "Paper markdown exceeds limit (%s > %s). Truncating.",
                len(paper_markdown),
                self.input_char_limit,
            )
            paper_markdown = paper_markdown[: self.input_char_limit]

        payload = {
            "research_profile": self.research_profile,
            "paper_title": paper_title or "Unknown",
            "paper_markdown": paper_markdown,
        }
        system_prompt = self.system_prompt_template.format(**payload)
        user_prompt = self.user_prompt_template.format(**payload)
        return self._chat(system_prompt, user_prompt)

    def _chat(self, system_prompt: str, user_prompt: str) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        if self.stream:
            content_parts: list[str] = []
            try:
                stream_resp = self.client.chat.completions.create(
                    model=self.model_name,
                    messages=messages,
                    temperature=self.temperature,
                    stream=True,
                )
                for chunk in stream_resp:
                    if not getattr(chunk, "choices", None):
                        continue
                    delta = chunk.choices[0].delta
                    if delta is None:
                        continue
                    piece = getattr(delta, "content", None)
                    if isinstance(piece, str) and piece:
                        content_parts.append(piece)

                merged = "".join(content_parts).strip()
                if merged:
                    return merged
                self.logger.warning("LLM stream returned empty content. Fallback to non-stream.")
            except Exception as exc:
                partial = "".join(content_parts).strip()
                if partial:
                    self.logger.error(
                        "LLM stream interrupted but partial output exists: %s. Returning partial result.",
                        exc,
                    )
                    return partial
                self.logger.warning("LLM stream failed: %s. Fallback to non-stream.", exc)

        completion = self.client.chat.completions.create(
            model=self.model_name,
            messages=messages,
            temperature=self.temperature,
        )
        content = completion.choices[0].message.content
        return (content or "").strip()
