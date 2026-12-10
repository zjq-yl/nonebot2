"""Keep Xiaoli's persona independent of chat messages and administrator commands."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Personality:
    def hints(self) -> tuple[str, ...]:
        return ()


async def load_personality(_self_id: int) -> Personality:
    return Personality()
