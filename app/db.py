"""Conexão simples com o PostgreSQL (com novas tentativas na subida)."""

import time

import psycopg2


class Database:
    def __init__(self, database_url: str, retry_attempts: int = 5):
        self.database_url = database_url
        self.retry_attempts = retry_attempts
        self.conn = None

    def connect(self) -> None:
        """Abre a conexão. O DATABASE_URL vai direto para o libpq (aceita sslmode, options etc.)."""
        if self.conn is not None:
            return
        for attempt in range(self.retry_attempts):
            try:
                self.conn = psycopg2.connect(self.database_url)
                return
            except psycopg2.OperationalError:
                if attempt == self.retry_attempts - 1:
                    raise
                time.sleep(2**attempt)

    def disconnect(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
