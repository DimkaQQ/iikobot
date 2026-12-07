"""Распознавание голосовых сообщений.

STT_BACKEND=local   — faster-whisper на вашем сервере (по умолчанию; ключей не нужно, аудио никуда не уходит)
STT_BACKEND=openai  — любой OpenAI-совместимый сервис транскрибации (/v1/audio/transcriptions):
                      задайте STT_API_URL, STT_API_KEY, STT_API_MODEL.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os

import httpx

log = logging.getLogger(__name__)


class SpeechError(RuntimeError):
    pass


class Transcriber:
    def __init__(self) -> None:
        self.backend = os.getenv("STT_BACKEND", "local").lower()
        self.language = os.getenv("STT_LANGUAGE", "ru")
        self._model = None
        self._lock = asyncio.Lock()
        # Подсказка распознавателю: ресторанные слова и названия из iiko узнаются лучше.
        self.prompt = os.getenv("STT_PROMPT", "Выручка, средний чек, официант, допродажи, iiko, фудкост, списания.")
        self.base_prompt = self.prompt

    def set_vocabulary(self, names: dict[str, list[str]]) -> None:
        """Добавить к подсказке распознавателя самые частые блюда, группы и имена из iiko.
        Whisper читает только начало подсказки (~224 токена), поэтому — самые продаваемые и коротко."""
        words: list[str] = []
        for key, n in (("блюда", 25), ("сотрудники", 15), ("группы", 10)):
            words += (names.get(key) or [])[:n]
        extra = ", ".join(dict.fromkeys(w for w in words if w))
        self.prompt = (self.base_prompt + " " + extra)[:700].rsplit(",", 1)[0] if extra else self.base_prompt

    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if not audio:
            raise SpeechError("Пустой аудиофайл")
        if self.backend == "openai":
            text = await self._remote(audio, filename)
        else:
            text = await self._local(audio)
        text = text.strip()
        if not text:
            raise SpeechError("Не удалось разобрать речь")
        return text

    async def _local(self, audio: bytes) -> str:
        async with self._lock:  # одна модель, распознаём по очереди
            if self._model is None:
                from faster_whisper import WhisperModel  # тяжёлый импорт — только при первом голосовом
                size = os.getenv("STT_MODEL", "small")
                log.info("Загружаю модель распознавания речи %s…", size)
                self._model = await asyncio.to_thread(
                    WhisperModel, size, device=os.getenv("STT_DEVICE", "cpu"),
                    compute_type=os.getenv("STT_COMPUTE_TYPE", "int8"))

            def run() -> str:
                segments, _ = self._model.transcribe(
                    io.BytesIO(audio), language=self.language, initial_prompt=self.prompt,
                    vad_filter=True, beam_size=5)
                return " ".join(s.text.strip() for s in segments)

            return await asyncio.to_thread(run)

    async def _remote(self, audio: bytes, filename: str) -> str:
        url = os.getenv("STT_API_URL", "").rstrip("/")
        if not url:
            raise SpeechError("Не задан STT_API_URL")
        async with httpx.AsyncClient(timeout=120) as http:
            r = await http.post(
                f"{url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {os.getenv('STT_API_KEY', '')}"},
                data={"model": os.getenv("STT_API_MODEL", "whisper-1"), "language": self.language,
                      "prompt": self.prompt},
                files={"file": (filename, audio)},
            )
        if r.status_code >= 400:
            raise SpeechError(f"Сервис распознавания вернул {r.status_code}: {r.text[:200]}")
        return r.json().get("text", "")
