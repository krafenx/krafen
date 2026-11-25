"""Чистые функции валидации текстовых полей и URL."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


def text(value: Any, max_len: int = 200) -> str:
    """Нормализует произвольное значение в обрезанную строку."""
    return str(value or "").strip()[:max_len]


def clean_url(value: Any, max_len: int = 600) -> str | None:
    """Проверяет, что ссылка использует https:// и не содержит управляющих символов."""
    url = text(value, max_len)
    if not url or not url.startswith("https://"):
        return None
    if any(ch in url for ch in ("\r", "\n", "\t", " ", "<", ">", '"', "'")):
        return None
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return url
