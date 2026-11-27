"""Configuração lida de variáveis de ambiente (e do arquivo .env, se existir)."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    api_auth_enabled: bool = True
    api_token: str = ""
    database_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            api_auth_enabled=os.getenv("API_AUTH_ENABLED", "true").strip().lower() == "true",
            api_token=os.getenv("API_TOKEN", ""),
            database_url=os.getenv("DATABASE_URL", ""),
        )


config = Config.from_env()
