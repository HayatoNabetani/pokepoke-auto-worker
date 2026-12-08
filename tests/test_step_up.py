import unittest
from unittest.mock import Mock, patch

from step_up import StepUp
from worker import Worker


class StepUpTests(unittest.TestCase):
    def setUp(self):
        self.step_up = StepUp()
        self.worker = Worker.__new__(Worker)
        self.worker.rows = [
            {'text': 'ステップアップバトル', 'x': .5, 'y': .118},
            {'text': '2026/12/16 09:59', 'x': .5, 'y': .355},
            {'text': '←', 'x': .5, 'y': .857},
        ]
        self.worker.battle_rows = lambda **_: [{'text': 'メガバンギラスexデッキ', 'x': .6, 'y': .517}]
        self.worker.screen = None
        self.worker.limit_reached = lambda: False
        self.worker.tap_text = Mock()
        self.worker.swipe = Mock()
        self.worker.log = Mock()

    def handle_bottom(self, last_status, positions=(.53, .70)):
        with patch('step_up.stage_title_positions', return_value=list(positions)), patch(
            'step_up.stage_status', side_effect=lambda _, row: last_status if row['y'] > .6 else 'cleared'
        ):
            for _ in range(3):
                self.step_up.handle(self.worker)

    def test_unread_final_title_does_not_hide_locked_stage(self):
        self.handle_bottom('locked')
        self.assertFalse(self.step_up.complete)
        self.worker.tap_text.assert_not_called()
        self.worker.swipe.assert_called_with(reverse=True, top=470, bottom=650)

    def test_check_above_final_card_position_does_not_complete(self):
        self.handle_bottom('cleared', positions=(.53,))
        self.assertFalse(self.step_up.complete)
        self.worker.tap_text.assert_not_called()

    def test_unread_final_title_can_complete_with_visible_check_mark(self):
        self.handle_bottom('cleared')
        self.assertTrue(self.step_up.complete)
        self.worker.tap_text.assert_called_once_with(
            self.worker.rows[-1], 'ステップアップバトル一覧からひとりでへ戻る'
        )
