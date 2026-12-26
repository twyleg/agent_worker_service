"""Redact credentials from errors, public data and captured output."""
import re
from typing import Any

TOKEN_PATTERN = re.compile(r"(?<![A-Za-z0-9_])(?:github_pat_|gh[pousr]_|sk-)[A-Za-z0-9_-]+")
URL_CREDENTIALS = re.compile(r"(https?://)[^\s/@]+@")
AUTHORIZATION = re.compile(r"(?i)(authorization[\s\"':=]+(?:bearer|basic|token)\s+)[^\s\"',;]+")
PASSWORD = re.compile(r"(?im)(^\s*(?:password|token)\s*=\s*)[^\r\n]+")


class Redactor:
    def __init__(self, *secrets: str):
        self.secrets = sorted({secret for secret in secrets if secret}, key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self.secrets:
            value = value.replace(secret, "[redacted]")
        value = TOKEN_PATTERN.sub("[redacted]", value)
        value = URL_CREDENTIALS.sub(r"\1[redacted]@", value)
        value = AUTHORIZATION.sub(r"\1[redacted]", value)
        return PASSWORD.sub(r"\1[redacted]", value)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(key) if isinstance(key, str) else key: self.value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        return value

    def tail(self, path, limit: int = 65536) -> str:
        if not path.is_file():
            return ""
        # Drop a partial leading line so an incomplete token cannot escape.
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - limit - 8192))
            if stream.tell():
                stream.readline()
            data = stream.read(limit + 8192)
        return self.text(data.decode("utf-8", errors="replace"))[-limit:]
