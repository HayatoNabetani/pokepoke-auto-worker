"""Select solo random battles from their in-game reward counters."""
import re

from observe import normalized
from random_rewards import RANDOM_DIFFICULTIES, random_battle_cards


class RandomBattle:
    def __init__(self):
        self.season = None
        self.completed = set()
        self.target = None
        self.last_view = None
        self.stalls = 0
        self.scroll_attempts = 0

    def handle(self, worker):
        battle = worker.find('バトル!', ymin=.65, exact=True)
        title = worker.find('ランダムバトル', ymin=.22, ymax=.32)
        if title and battle and worker.find('バトルルール', ymax=.22):
            name = normalized(title['text'])
            if self.target and name == f'ランダムバトル({self.target})':
                selected = f'random:{self.season} {self.target}'
                if not worker.find('OFF', ymin=.85, exact=True):
                    # Results can return here with Auto OFF. Consume the
                    # selection before the start tap so a new battle always
                    # requires a fresh read of the list, even if the reply is lost.
                    self.target = None
                return worker.start_auto_battle(battle, 'random', selected)
            close = (worker.find('X', ymin=.87, exact=True)
                     or worker.find('×', ymin=.87, exact=True))
            if close:
                worker.tap_text(close, 'ランダムバトルの報酬一覧へ戻る')
            else:
                worker.tap(.5, .916, 'ランダムバトルの報酬一覧へ戻る')
            return 2

        header = worker.find('ランダムバトル', ymax=.19)
        if not header:
            return None
        season = normalized(header['text'])
        if not re.fullmatch(r'ランダムバトル(?:\([A-Z]\d+[a-z]?\))?', season):
            return None
        if season != self.season:
            self.season = season
            self.completed.clear()
            self.last_view = None
            self.stalls = self.scroll_attempts = 0
        self.target = None
        cards = random_battle_cards(worker.rows, worker.screen)
        for card in cards:
            if card.rewards_complete is True:
                if card.difficulty not in self.completed:
                    worker.log('random_difficulty_complete', season=season, difficulty=card.difficulty,
                               rewards=card.point_rewards)
                self.completed.add(card.difficulty)
            elif card.rewards_complete is False:
                self.completed.discard(card.difficulty)

        if self.completed == set(RANDOM_DIFFICULTIES):
            worker.log('all_random_rewards_received', season=season)
            worker.status = 'complete'
            worker.running = False
            return 0
        if worker.limit_reached():
            worker.log('battle_limit_reached')
            worker.running = False
            return 0

        for card in cards:
            if card.rewards_complete is False:
                self.target = card.difficulty
                self.last_view = None
                self.stalls = 0
                self.scroll_attempts = 0
                worker.log('random_difficulty_selected', season=season, difficulty=card.difficulty,
                           rewards=card.point_rewards, first_reward_received=card.first_reward_received)
                worker.tap_text(card.title, '未獲得の報酬があるランダムバトルを選択')
                return 2

        view = tuple((card.difficulty, round(card.title['y'], 2), card.point_rewards,
                      card.first_reward_received) for card in cards)
        self.stalls = self.stalls + 1 if view == self.last_view else 0
        self.last_view = view
        self.scroll_attempts += 1
        if self.stalls >= 4 or self.scroll_attempts > 12:
            raise RuntimeError('ランダムバトルの報酬をすべて確認できません。screen.pngを確認してください。')
        missing = next(difficulty for difficulty in RANDOM_DIFFICULTIES if difficulty not in self.completed)
        indices = [RANDOM_DIFFICULTIES.index(card.difficulty) for card in cards]
        at_top = bool(indices and indices[0] == 0 and cards[0].title['y'] >= .43)
        reverse = not at_top and bool(indices and RANDOM_DIFFICULTIES.index(missing) <= indices[0])
        if self.stalls == 2:
            reverse = not reverse
        worker.swipe(reverse=reverse)
        return 2
