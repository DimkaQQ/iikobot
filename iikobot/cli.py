"""Консольный режим для проверки: python -m iikobot.cli"""
from __future__ import annotations

import asyncio
import logging
import sys

from .assistant import Assistant, Conversation
from .config import Settings
from .iiko_client import IikoClient


async def main() -> None:
    logging.basicConfig(level=logging.INFO if "-v" in sys.argv else logging.WARNING)
    s = Settings.from_env()
    iiko = IikoClient(s.iiko_url, s.iiko_login, s.iiko_password, s.iiko_verify_ssl)
    assistant = Assistant(iiko, s.org, model=s.claude_model)
    conv = Conversation()
    print("Вопрос по данным iiko (пустая строка — выход, /new — новый разговор)")
    try:
        while True:
            q = await asyncio.to_thread(input, "> ")
            if not q.strip():
                break
            if q.strip() == "/new":
                conv.reset()
                continue
            try:
                a = await assistant.ask(conv, q)
                print(a.text)
                if a.sources_footer():
                    print("\n" + a.sources_footer())
            except Exception as e:
                conv.reset()
                print(f"Ошибка: {type(e).__name__}: {e}")
            print()
    finally:
        await iiko.close()


if __name__ == "__main__":
    asyncio.run(main())
