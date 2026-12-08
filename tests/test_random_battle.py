import unittest
from unittest.mock import Mock, patch

from random_battle import RandomBattle
from random_rewards import RandomBattleCard
from worker import Worker


def row(text, y):
    return {'text': text, 'x': .5, 'y': y}


def card(difficulty, count, total, y, first_reward=True):
    return RandomBattleCard(difficulty, row(f'ランダムバトル({difficulty})', y),
                            (count, total), first_reward)


class RandomBattleTests(unittest.TestCase):
    def setUp(self):
        self.mode = RandomBattle()
        self.worker = Worker.__new__(Worker)
        self.worker.rows = [row('ランダムバトル（C1）', .116)]
        self.worker.screen = None
        self.worker.running = True
        self.worker.status = 'running'
        self.worker.limit_reached = Mock(return_value=False)
        self.worker.tap = Mock()
        self.worker.tap_text = Mock()
        self.worker.start_auto_battle = Mock(return_value=8)
        self.worker.log = Mock()
        self.worker.swipe = Mock()

    def handle(self, cards):
        with patch('random_battle.random_battle_cards', return_value=cards):
            return self.mode.handle(self.worker)

    def test_repeats_the_same_difficulty_until_rewards_change(self):
        pending = card('中級', 1, 2, .62)
        self.handle([card('初級', 1, 1, .45), pending])
        self.assertEqual(self.worker.tap_text.call_args.args[0], pending.title)
        battle = row('バトル！', .842)
        self.worker.rows = [row('バトルルール', .119), row('ランダムバトル（中級）', .277),
                            battle, row('ON', .92)]
        self.assertEqual(self.handle([]), 8)
        self.worker.start_auto_battle.assert_called_once_with(battle, 'random', 'random:ランダムバトル(C1) 中級')
        self.worker.rows = [row('ランダムバトル（C1）', .116)]
        self.handle([pending])
        self.assertEqual(self.worker.tap_text.call_args.args[0], pending.title)
        self.assertTrue(self.worker.running)

    def test_checks_rewards_again_when_result_returns_to_the_same_detail(self):
        self.handle([card('中級', 1, 2, .62)])
        battle = row('バトル！', .842)
        close = row('X', .916)
        detail = [row('バトルルール', .119), row('ランダムバトル（中級）', .277), battle, close]
        self.worker.rows = [*detail, row('OFF', .92)]
        self.handle([])  # Auto toggle preserves the selection.
        self.worker.rows = [*detail, row('ON', .92)]
        self.handle([])

        self.worker.rows = [*detail, row('OFF', .92)]
        self.handle([])
        self.assertEqual(self.worker.start_auto_battle.call_count, 2)
        self.assertEqual(self.worker.tap_text.call_args.args[0], close)

    def test_returns_to_rewards_when_close_icon_has_no_ocr_text(self):
        self.worker.rows = [row('バトルルール', .119), row('ランダムバトル（上級）', .277),
                            row('バトル！', .842), row('OFF', .92)]
        self.handle([])
        self.worker.tap.assert_called_once_with(.5, .916, 'ランダムバトルの報酬一覧へ戻る')
        self.worker.start_auto_battle.assert_not_called()

    def test_finishes_only_after_checking_all_four_difficulties(self):
        self.handle([card('初級', 1, 1, .45), card('中級', 2, 2, .62)])
        self.assertTrue(self.worker.running)
        self.worker.swipe.assert_called_once_with(reverse=False)
        self.assertEqual(self.handle([card('上級', 4, 4, .53), card('エキスパート', 5, 5, .70)]), 0)
        self.assertEqual(self.worker.status, 'complete')
        self.assertFalse(self.worker.running)
        self.worker.tap_text.assert_not_called()

    def test_collects_first_win_reward_even_if_points_are_complete(self):
        pending = card('初級', 1, 1, .45, first_reward=False)
        self.handle([pending])
        self.assertTrue(self.worker.running)
        self.assertEqual(self.worker.tap_text.call_args.args[0], pending.title)

    def test_unreadable_reward_does_not_count_and_always_stops_scanning(self):
        completed = [card('初級', 1, 1, .45), card('中級', 2, 2, .62), card('上級', 4, 4, .77)]
        unreadable = card('エキスパート', 5, 5, .70, first_reward=None)
        with self.assertRaisesRegex(RuntimeError, 'すべて確認できません'):
            for _ in range(7):
                self.handle([*completed[:2], unreadable])
                self.handle([*completed[2:], unreadable])
        self.assertEqual(self.worker.status, 'running')
        self.worker.tap_text.assert_not_called()

    def test_new_season_reads_rewards_again(self):
        self.handle([card('初級', 1, 1, .45), card('中級', 2, 2, .62)])
        self.worker.rows = [row('ランダムバトル（C2）', .116)]
        self.handle([card('上級', 4, 4, .53), card('エキスパート', 5, 5, .70)])
        self.assertTrue(self.worker.running)
        self.worker.swipe.assert_called_with(reverse=True)
