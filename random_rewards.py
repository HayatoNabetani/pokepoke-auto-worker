"""Read the point-reward flags on the solo random battle list."""
from dataclasses import dataclass
import re

import numpy as np

from observe import normalized


RANDOM_DIFFICULTIES = ('初級', '中級', '上級', 'エキスパート')
_CARD_TITLES = {f'ランダムバトル({difficulty})': difficulty
                for difficulty in RANDOM_DIFFICULTIES}
_REWARD_COUNT = re.compile(r'[^0-9/]?([0-9Oo]+)/([0-9]+)')


@dataclass(frozen=True)
class RandomBattleCard:
    difficulty: str
    title: dict
    point_rewards: tuple[int, int] | None
    first_reward_received: bool | None

    @property
    def point_rewards_complete(self):
        if self.point_rewards is None:
            return None
        earned, total = self.point_rewards
        return earned == total

    @property
    def rewards_complete(self):
        if self.point_rewards_complete is False or self.first_reward_received is False:
            return False
        if self.point_rewards_complete is True and self.first_reward_received is True:
            return True
        return None


def _first_reward_received(screen, title):
    # The checkmark and hourglass occupy the same right-hand area. The game
    # scales their size with the card width, so offset from the title in width units.
    width, height = screen.size
    title_y = title['y'] * height
    bottom = round(title_y + .195 * width)
    if bottom >= .89 * height:
        return None

    icon = screen.crop((round(.84 * width), round(title_y + .095 * width),
                        round(.94 * width), bottom))
    red, green, blue = np.asarray(icon, dtype=np.int16).transpose(2, 0, 1)
    yellow = (red >= 160) & (green >= 145) & (green - blue >= 38) & (green - red <= 20)
    violet = (blue >= 160) & (blue - red >= 38) & (blue - green >= 45)
    if yellow.mean() >= .015 and violet.mean() >= .015:
        return False

    background = screen.getpixel((round(.73 * width), round(title_y + .155 * width)))
    checkmark = ((.812, .139), (.832, .159), (.850, .177),
                 (.870, .158), (.891, .138), (.909, .119))
    check_pixels = [screen.getpixel((round(x * width), round(title_y + y * width)))
                    for x, y in checkmark]
    if sum(background[0] - r >= 7 and background[1] - g >= 8 and b >= 236
           for r, g, b in check_pixels) >= 5:
        return True
    return None


def random_battle_cards(rows, screen=None):
    """Associate an OCR counter with the card directly above it.

    A counter can be missing when its card extends behind the navigation bar.
    The game tracks first-win rewards separately from these point rewards.
    """
    if screen is not None and screen.mode != 'RGB':
        screen = screen.convert('RGB')
    counts = []
    titles = []
    for row in rows:
        label = normalized(row['text'])
        if .16 < row['y'] < .89:
            difficulty = _CARD_TITLES.get(label)
            if (label.startswith('ランダムバトル(エキス')
                    and label.rstrip(')').endswith(('...', '・・・'))):
                difficulty = 'エキスパート'
            if difficulty is not None:
                titles.append((difficulty, row))
        if .38 < row['x'] < .69 and .16 < row['y'] < .89:
            # Vision sometimes reads the flag as P and zero as a letter o.
            match = _REWARD_COUNT.fullmatch(label)
            if match:
                earned = int(match[1].lower().replace('o', '0'))
                total = int(match[2])
                if 0 <= earned <= total and total > 0:
                    counts.append((row['y'], (earned, total)))

    cards = []
    for difficulty, title in sorted(titles, key=lambda item: item[1]['y']):
        matches = [count for y, count in counts if .035 < y - title['y'] < .095]
        count = matches[0] if len(matches) == 1 else None
        first_reward = _first_reward_received(screen, title) if screen is not None else None
        cards.append(RandomBattleCard(difficulty, title, count, first_reward))
    return cards
