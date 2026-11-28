import os
from dataclasses import dataclass, field

from maintenance.config import ROOT


@dataclass(frozen=True)
class Provider:
    name: str
    endpoint: str
    model: str
    key: str = field(repr=False)


PROVIDERS = {
    "openai": ("https://api.openai.com/v1/responses", "gpt-5.4-nano", "OPENAI API key.txt"),
    "deepseek": ("https://api.deepseek.com/chat/completions", "deepseek-flash", "deepseek API key.txt"),
}

DEFAULT_TEXT_PROVIDER = "deepseek"


def load_api_key(name: str, *, required: bool = True) -> str | None:
    _, _, filename = PROVIDERS[name]
    prefix = name.upper()
    key = os.getenv(f"{prefix}_API_KEY", "").strip()
    if not key:
        try:
            key = (ROOT / "APIs" / filename).read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            if not required:
                return None
            raise ValueError(f"请设置 {prefix}_API_KEY 或检查 APIs/{filename}") from None
        except (OSError, UnicodeError):
            raise ValueError(f"请设置 {prefix}_API_KEY 或检查 APIs/{filename}") from None
    if not key or any(char.isspace() for char in key):
        raise ValueError(f"{prefix} API 密钥格式无效")
    return key


def load_provider(name: str) -> Provider:
    endpoint, model, _ = PROVIDERS[name]
    return Provider(name, endpoint, os.getenv(f"{name.upper()}_MODEL", "").strip() or model, load_api_key(name))
