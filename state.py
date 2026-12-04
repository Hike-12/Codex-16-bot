"""JSON-backed settings and cooldowns for one running bot process."""

import json
import math
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True)
class Intro:
    filename: str
    enabled: bool = True
    last_played_at: str | None = None

    def remaining_seconds(self, days: int, now: datetime) -> float:
        if self.last_played_at is None:
            return 0
        elapsed = now - datetime.fromisoformat(self.last_played_at)
        return max(0, days * 86_400 - elapsed.total_seconds())


@dataclass(frozen=True)
class Settings:
    autoplay: bool = True
    cooldown_days: int = 7
    volume: float = 0.5
    users: dict[str, Intro] = field(default_factory=dict)


class State:
    def __init__(self, path: Path):
        self.path = path
        self.settings = Settings()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return

        users = {user_id: Intro(**intro) for user_id, intro in raw.pop("users", {}).items()}
        self.settings = Settings(users=users, **raw)
        if (
            type(self.settings.autoplay) is not bool
            or type(self.settings.cooldown_days) is not int
            or self.settings.cooldown_days < 0
            or type(self.settings.volume) not in (int, float)
            or not 0.1 <= self.settings.volume <= 1.0
        ):
            raise ValueError("Invalid global settings")
        for user_id, intro in users.items():
            if not user_id.isascii() or not user_id.isdecimal():
                raise ValueError("Invalid Discord user ID")
            if not isinstance(intro.filename, str) or type(intro.enabled) is not bool:
                raise ValueError(f"Invalid sound mapping for user {user_id}")
            if intro.last_played_at is not None:
                timestamp = datetime.fromisoformat(intro.last_played_at)
                if timestamp.utcoffset() is None:
                    raise ValueError(f"Missing timezone for user {user_id}")

    def update(self, **changes):
        settings = replace(self.settings, **changes)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            try:
                json.dump(asdict(settings), file, indent=2)
                file.write("\n")
                file.close()
                temporary.replace(self.path)
            finally:
                file.close()
                temporary.unlink(missing_ok=True)
        self.settings = settings

    def set_intro(self, user_id: int, intro: Intro):
        self.update(users={**self.settings.users, str(user_id): intro})


def format_countdown(seconds: float) -> str:
    if seconds <= 0:
        return "Ready now"
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h {minutes}m"
