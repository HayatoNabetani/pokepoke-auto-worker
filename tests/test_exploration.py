import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from exploration import ExpansionCatalog
from worker import Worker
from iphone import WDAConnectionError

FIXTURES = Path(__file__).parent / 'fixtures'


def screen_with_logo(name, y=.60):
    screen = Image.new('RGB', (1206, 2622), 'white')
    with Image.open(FIXTURES / (name + '.png')) as logo:
        screen.paste(logo, (int(1206 * .14), int(2622 * (y - .115))))
    return screen


class ExplorationTests(unittest.TestCase):
    def test_same_expansion_survives_ocr_jitter_and_scroll(self):
        catalog = ExpansionCatalog()
        first = catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Aシリーズ', 30)
        for y, jitter in [(.60, .005), (.60, -.009), (.72, .012)]:
            identity = catalog.identify(screen_with_logo('expansion-ex', y),
                                        {'y': y + jitter}, 'Aシリーズ', 30)
            self.assertEqual(identity, first)

    def test_different_logos_with_same_total_have_different_ids(self):
        catalog = ExpansionCatalog()
        first = catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Aシリーズ', 30)
        second = catalog.identify(screen_with_logo('expansion-water'), {'y': .60}, 'Aシリーズ', 30)
        self.assertNotEqual(first, second)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.addCleanup(patch.stopall)
        patch('worker.ROOT', root).start()
        patch('worker.SESSION_FILE', Mock(read_text=Mock(return_value='test'))).start()
        patch('worker.request', return_value={'value': {'bundleId': 'jp.pokemon.pokemontcgp'}}).start()
        patch('worker.Device', return_value=Mock(unlock=Mock(return_value=False),
                                               wait_foreground=Mock(return_value=False))).start()
        self.worker = Worker(0, 900)
        self.worker.tap = Mock()
        self.worker.swipe = Mock()
        self.worker.log = Mock()
        self.worker.reward_color = Mock(return_value=0)
        self.rows = []

        def observe(path):
            Image.new('RGB', (1206, 2622), 'white').save(path)
            return self.rows

        patch('worker.observe', side_effect=observe).start()

    @staticmethod
    def row(text, x=.5, y=.6):
        return {'text': text, 'x': x, 'y': y, 'height': .02}

    def popup(self):
        return [self.row('エキスパンション選択', y=.15),
                self.row('Aシリーズ', x=.58, y=.84),
                self.row('Bシリーズ', x=.22, y=.84),
                self.row('3/30', y=.60)]

    def test_exhausted_expansion_is_not_reselected_on_return(self):
        w = self.worker
        w.series_initialized = True
        w.expansion_catalog.identify = Mock(return_value=7)
        w.expansion = ('初級', 'Aシリーズ', 7)
        w.list_stalls = 2
        w.list_fingerprint = ('テストデッキ',)
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション', x=.83, y=.33),
                     self.row('テストデッキ', x=.66)]
        w.step()
        self.assertIn(w.expansion, w.exhausted_expansions)
        self.assertTrue(w.series_initialized)
        w.tap.reset_mock()
        self.rows = self.popup()
        w.step()
        w.tap.assert_called_with(.58, .84, 'Aシリーズの探索を再開')
        w.tap.reset_mock()
        w.step()
        w.tap.assert_not_called()
        w.swipe.assert_called()

    def test_a_exhausted_switches_to_b_and_stays_b_after_return(self):
        w = self.worker
        w.series_initialized = True
        w.expansion_catalog.identify = Mock(return_value=7)
        w.exhausted_expansions.add(('初級', 'Aシリーズ', 7))
        self.rows = self.popup()
        for _ in range(3):
            w.step()
        self.assertEqual(w.expansion_series, 'Bシリーズ')
        self.assertIn('Aシリーズ', w.exhausted_series)
        w.tap.assert_called_with(.22, .84, '別シリーズを探す')
        w.tap.reset_mock()
        w.expansion = ('初級', 'Bシリーズ', 7)
        w.list_fingerprint = ('テストデッキ',)
        w.list_stalls = 2
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション', x=.83, y=.33),
                     self.row('テストデッキ', x=.66)]
        w.step()
        w.tap.reset_mock()
        self.rows = self.popup()
        w.step()
        w.tap.assert_called_with(.22, .84, 'Bシリーズの探索を再開')
        w.tap.reset_mock()
        w.step()
        self.assertEqual(w.expansion_series, 'Bシリーズ')
        self.assertIn('Aシリーズ', w.exhausted_series)
        w.tap.assert_not_called()

    def test_b_exhausted_moves_to_next_difficulty(self):
        w = self.worker
        w.series_initialized = True
        w.expansion_series = 'Bシリーズ'
        w.exhausted_series.add('Aシリーズ')
        w.expansion_catalog.identify = Mock(return_value=7)
        w.exhausted_expansions.add(('初級', 'Bシリーズ', 7))
        self.rows = self.popup()
        for _ in range(3):
            w.step()
        self.assertIn('初級', w.exhausted_difficulties)
        self.assertTrue(w.pending_dismiss)
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション')]
        w.step()
        w.tap.assert_called_with(.5, .855, '別の難易度へ戻る')
        self.rows = [self.row('ステップアップバトル'), self.row('初級', x=.71, y=.35),
                     self.row('中級', x=.71, y=.6)]
        w.step()
        self.assertEqual(w.difficulty, '中級')
        self.assertFalse(w.series_initialized)
        self.rows = self.popup()
        w.step()
        self.assertEqual(w.expansion_series, 'Aシリーズ')
        self.assertFalse(w.exhausted_series)

    def test_all_difficulties_exhausted_stops(self):
        w = self.worker
        w.exhausted_difficulties.update(('初級', '中級', '上級', 'エキスパート'))
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパート', x=.71)]
        for _ in range(3):
            w.step()
        self.assertFalse(w.running)

    def test_new_difficulty_is_discovered_even_after_four_existing_ones(self):
        w = self.worker
        w.exhausted_difficulties.update(('初級', '中級', '上級', 'エキスパート'))
        self.rows = [self.row('ステップアップバトル'),
                     self.row('エキスパート', x=.71, y=.3),
                     self.row('伝説級', x=.71, y=.6),
                     self.row('10/100', x=.8, y=.65)]
        w.step()
        self.assertTrue(w.running)
        self.assertEqual(w.difficulty, '伝説級')

    def test_real_centered_expert_card_is_selected_after_step_up_levels(self):
        self.rows = json.loads((FIXTURES / 'expert-difficulty-card.json').read_text())
        self.worker.exhausted_difficulties.update(('初級', '中級', '上級'))
        self.worker.step()
        self.assertEqual(self.worker.difficulty, 'エキスパートバトル')
        self.worker.tap.assert_called_once_with(.4984, .7231, '難易度を選択')
        self.assertTrue(self.worker.running)

    def test_new_centered_battle_type_works_without_step_up_heading(self):
        self.rows = [self.row('伝説バトル', y=.6), self.row('0/20', y=.65)]
        self.worker.step()
        self.assertEqual(self.worker.difficulty, '伝説バトル')
        self.worker.tap.assert_called_once()

    def test_expert_battle_list_uses_same_unclaimed_reward_selection(self):
        self.rows = [self.row('エキスパートバトル', y=.278),
                     self.row('エキスパンション', x=.83, y=.33),
                     self.row('テストデッキ', x=.66)]
        self.worker.reward_color.return_value = .1
        self.worker.step()
        self.assertIn('テストデッキ', self.worker.selected)
        self.worker.tap.assert_called_once()

    def test_unread_centered_card_prevents_false_completion(self):
        self.rows = [self.row('ステップアップバトル'), self.row('上級', x=.7, y=.4),
                     self.row('エキスパートバトル', y=.7)]
        self.worker.exhausted_difficulties.add('上級')
        self.worker.step()
        self.worker.step()
        with self.assertRaisesRegex(RuntimeError, '探索完了とは判定していません'):
            self.worker.step()
        self.assertTrue(self.worker.running)

    def test_moving_labels_are_not_treated_as_end_of_difficulty_list(self):
        self.worker.exhausted_difficulties.add('上級')
        for y in (.7, .6, .5):
            self.rows = [self.row('ステップアップバトル'), self.row('上級', x=.7, y=y)]
            self.worker.step()
        self.assertTrue(self.worker.running)
        self.assertEqual(self.worker.difficulty_stalls, 0)

    def test_new_series_is_visited_after_a_and_b(self):
        w = self.worker
        w.series_initialized = True
        w.expansion_series = 'Bシリーズ'
        w.exhausted_series.add('Aシリーズ')
        w.expansion_catalog.identify = Mock(return_value=7)
        w.exhausted_expansions.add(('初級', 'Bシリーズ', 7))
        self.rows = self.popup() + [self.row('Cシリーズ', x=.8, y=.84)]
        for _ in range(3):
            w.step()
        self.assertEqual(w.expansion_series, 'Cシリーズ')
        self.assertNotIn('初級', w.exhausted_difficulties)

    def test_ocr_failure_is_not_reported_as_completion(self):
        self.rows = [self.row('ステップアップバトル')]
        w = self.worker
        w.step()
        w.step()
        with self.assertRaisesRegex(RuntimeError, '探索完了とは判定していません'):
            w.step()
        self.assertTrue(w.running)

    def test_expansion_read_failure_does_not_switch_or_mark_exhausted(self):
        w = self.worker
        w.series_initialized = True
        self.rows = [r for r in self.popup() if '/' not in r['text']]
        w.step()
        w.step()
        with self.assertRaisesRegex(RuntimeError, '未受領なしとは判定していません'):
            w.step()
        self.assertFalse(w.exhausted_series)
        w.tap.assert_not_called()

    def test_unreadable_battle_list_is_not_marked_exhausted(self):
        w = self.worker
        w.expansion = ('初級', 'Aシリーズ', 7)
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション')]
        w.step()
        w.step()
        with self.assertRaisesRegex(RuntimeError, '未受領なしとは判定していません'):
            w.step()
        self.assertFalse(w.exhausted_expansions)

    def test_real_title_split_inside_deck_word_can_be_selected(self):
        self.rows = json.loads((FIXTURES / 'wrapped-battle-title.json').read_text())
        w = self.worker
        w.reward_color.return_value = .1
        w.step()
        titles = w.battle_rows()
        self.assertEqual(len(titles), 1)
        self.assertIn('exデッキ', titles[0]['text'])
        self.assertNotIn('0/4', titles[0]['text'])
        self.assertNotIn('F', titles[0]['text'])
        last_line = self.rows[4]
        self.assertAlmostEqual(titles[0]['y'] + titles[0]['height'] / 2,
                               last_line['y'] + last_line['height'] / 2)
        w.tap.assert_called_once()
        self.assertIn('デッキ', w.selected)
        self.assertEqual(w.deck_read_failures, 0)

    def test_wrapped_title_does_not_merge_with_next_battle(self):
        self.worker.rows = json.loads((FIXTURES / 'wrapped-battle-title.json').read_text())
        self.worker.rows.append(self.row('別のデッキ', x=.65, y=.74))
        titles = self.worker.battle_rows()
        self.assertEqual(len(titles), 2)
        self.assertNotIn('別の', titles[0]['text'])

    def test_two_line_title_and_single_line_title_have_same_identity_text(self):
        self.worker.rows = [self.row('ピカチュウデ', x=.65, y=.55),
                            self.row('ッキ（テスト）', x=.65, y=.575)]
        wrapped = self.worker.battle_rows()[0]['text']
        self.worker.rows = [self.row('ピカチュウデッキ（テスト）', x=.65, y=.56)]
        self.assertEqual(self.worker.battle_rows()[0]['text'], wrapped)

    def test_ranked_lobby_returns_home_instead_of_starting_online_battle(self):
        self.rows = [self.row('ランクマッチ', y=.12), self.row('シーズン戦績', y=.885),
                     self.row('バトル！', y=.78)]
        w = self.worker
        saved = ('上級', 'Aシリーズ', 0)
        w.exhausted_expansions.add(saved)
        w.step()
        w.tap.assert_called_once_with(.125, .932, 'ホーム画面へ戻ってひとりでバトルを再開')
        self.assertEqual(w.exhausted_expansions, {saved})
        self.assertTrue(w.resume_navigation_needed)
        self.assertEqual(w.battles, 0)

    def test_unknown_screen_with_home_icon_can_recover_after_timeout(self):
        self.worker.unknown_since = time.monotonic() - 61
        self.worker.home_navigation_visible = Mock(return_value=True)
        self.rows = [self.row('未対応のメニュー')]
        self.assertEqual(self.worker.step(), 3)
        self.worker.tap.assert_called_once()
        self.assertIsNone(self.worker.unknown_since)

    def test_home_recovery_is_bounded(self):
        self.rows = [self.row('ランクマッチ', y=.12), self.row('シーズン戦績', y=.885)]
        self.worker.step()
        self.worker.step()
        with self.assertRaisesRegex(RuntimeError, '復帰を2回'):
            self.worker.step()
        self.assertEqual(self.worker.tap.call_count, 2)

    def test_ranked_lobby_detection_does_not_interrupt_an_observed_battle(self):
        w = self.worker
        w.in_battle = True
        w.battle_since = time.monotonic()
        self.rows = [self.row('ランクマッチ', y=.12), self.row('シーズン戦績', y=.885)]
        w.step()
        w.tap.assert_not_called()

    def test_home_icon_detection_rejects_blank_frame(self):
        w = self.worker
        w.screen = Image.new('RGB', (1206, 2622), 'white')
        self.assertFalse(w.home_navigation_visible())
        with Image.open(Path(__file__).parents[1] / 'assets' / 'home-navigation.png') as icon:
            w.screen.paste(icon, (int(1206 * .08), int(2622 * .915)))
        self.assertTrue(w.home_navigation_visible())

    def test_loss_label_advances_and_records_defeat_once(self):
        w = self.worker
        w.in_battle = True
        w.battle_since = time.monotonic()
        w.selected = 'スイクンexデッキ'
        self.rows = [self.row('VS スイクンexデッキ（未知なる水域）', y=.22),
                     self.row('VS', y=.22),
                     self.row('負け…', y=.26), self.row('タップですすむ', y=.91)]
        w.step()
        self.assertFalse(w.in_battle)
        self.assertTrue(w.result_recorded)
        self.assertEqual(w.failed[w.selected], 1)
        self.assertEqual(w.wins, 0)
        w.step()
        self.assertEqual(w.failed[w.selected], 1)
        self.assertEqual(w.tap.call_count, 2)

    def test_win_label_advances_and_records_win_once(self):
        w = self.worker
        w.in_battle = True
        w.battle_since = time.monotonic()
        self.rows = [self.row('勝ち！', y=.26), self.row('タップですすむ', y=.91)]
        w.step()
        w.step()
        self.assertEqual(w.wins, 1)
        self.assertFalse(w.in_battle)

    def test_loss_result_restored_after_restart_advances_without_waiting_for_battle(self):
        self.worker.in_battle = True
        self.worker.selected = 'saved loss battle'
        self.worker.save_progress()
        w = self.restarted()
        self.rows = [self.row('負け…', y=.26), self.row('タップですすむ', y=.91)]
        w.step()
        w.tap.assert_called_once_with(.5, .91, '対戦結果の続きへ')
        self.assertEqual(w.failed['saved loss battle'], 1)
        self.assertFalse(w.resume_battle)

    def test_no_reward_loss_page_advances_without_double_counting_loss(self):
        w = self.worker
        w.result_recorded = True
        w.selected = 'saved loss battle'
        w.failed[w.selected] = 1
        w.list_stalls = 2
        self.rows = [self.row('負け', y=.26), self.row('獲得した報酬はありません'),
                     self.row('次へ', y=.915)]
        w.step()
        w.tap.assert_called_once_with(.5, .915, '報酬のない対戦結果から一覧へ')
        self.assertEqual(w.failed[w.selected], 1)
        self.assertEqual(w.list_stalls, 0)
        self.assertFalse(w.claimed_rewards)

    def test_restart_on_no_reward_page_records_missing_defeat_once(self):
        w = self.worker
        w.selected = 'saved loss battle'
        self.rows = [self.row('負け', y=.26), self.row('獲得した報酬はありません'),
                     self.row('次へ', y=.915)]
        w.step()
        w.step()
        self.assertEqual(w.failed[w.selected], 1)
        self.assertEqual(w.wins, 0)

    def test_loss_deck_recommendation_is_dismissed_without_changing_deck(self):
        self.rows = [self.row('デッキを見直して再挑戦してみましょう', y=.41),
                     self.row('「レンタルデッキ」で挑戦してみましょう', y=.46),
                     self.row('マイデッキへ', x=.28, y=.69),
                     self.row('レンタルデッキへ', x=.72, y=.69),
                     self.row('X', y=.765)]
        self.worker.step()
        self.worker.tap.assert_called_once_with(.5, .765, '敗戦後のおすすめデッキ通知を閉じる')

    def test_real_empty_battle_screen_is_saved_and_moves_to_next_expansion(self):
        w = self.worker
        identity = w.expansion_catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Aシリーズ', 30)
        key = ('初級', 'Aシリーズ', identity)
        w.expansion = key
        w.series_initialized = True
        w.observed_counts[identity] = 5
        self.rows = json.loads((FIXTURES / 'empty-battle-list.json').read_text())
        w.step()
        self.assertIn(key, w.exhausted_expansions)
        self.assertFalse(w.exhausted_difficulties)
        self.assertTrue(w.running)
        w.tap.assert_called_once_with(.8328075691640378, .3299318823476858,
                                      'この難易度のバトルがないため別エキスパンションを探す')
        self.assertFalse(w.deck_read_failures)
        restarted = self.restarted()
        self.assertIn(key, restarted.exhausted_expansions)
        self.assertEqual(restarted.exhausted_counts[key], 5)

    def test_unrelated_empty_message_is_not_taken_as_empty_battle_list(self):
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション'),
                     self.row('報酬はありません')]
        self.worker.step()
        self.assertFalse(self.worker.exhausted_expansions)
        self.worker.tap.assert_not_called()

    def test_interrupted_battle_can_resume_after_restart(self):
        self.rows = [self.row('中断されたバトルがあります', y=.4),
                     self.row('はい', x=.7, y=.6)]
        self.worker.step()
        self.worker.tap.assert_called_with(.7, .6, '中断された対戦を再開')

    def test_pack_details_can_reach_battle_menu(self):
        self.rows = [self.row('提供割合', y=.85), self.row('他の拡張パック', y=.85)]
        self.worker.step()
        self.worker.tap.assert_called_with(278 / 402, 814 / 874, 'パック詳細から下部のバトルメニューへ')

    def test_locked_device_is_prepared_before_screenshot(self):
        self.worker.device.unlock.return_value = True
        self.worker.step()
        self.worker.device.activate.assert_called_once()
        self.assertIsNone(self.worker.screen)

    def test_overlay_during_capture_discards_frame_without_tapping(self):
        self.rows = [self.row('でスタート', y=.84)]
        self.worker.device.wait_foreground.side_effect = [False, True]
        self.assertEqual(self.worker.step(), 2)
        self.worker.tap.assert_not_called()

    def test_other_app_stops_before_capture_and_tap(self):
        self.worker.device.wait_foreground.side_effect = RuntimeError('別アプリ')
        with self.assertRaisesRegex(RuntimeError, '別アプリ'):
            self.worker.step()
        self.assertIsNone(self.worker.screen)
        self.worker.tap.assert_not_called()

    def test_unwinnable_battle_prevents_successful_completion(self):
        w = self.worker
        w.unresolved_rewards.add('負けたデッキ')
        w.exhausted_difficulties.add('初級')
        self.rows = [self.row('ステップアップバトル'), self.row('初級', x=.71)]
        w.step()
        w.step()
        with self.assertRaisesRegex(RuntimeError, '全受領とは判定していません'):
            w.step()

    def restarted(self, reset=False):
        with patch.object(Worker, 'log'):
            restarted = Worker(0, 900, reset_progress=reset)
        restarted.tap = Mock()
        restarted.swipe = Mock()
        restarted.log = Mock()
        restarted.reward_color = Mock(return_value=0)
        return restarted

    def test_restart_preserves_expansion_identity_and_skips_completed_expansion(self):
        w = self.worker
        identity = w.expansion_catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Bシリーズ', 30)
        w.difficulty = '中級'
        w.expansion_series = 'Bシリーズ'
        w.exhausted_expansions.add(('中級', 'Bシリーズ', identity))
        w.failed['lost battle'] = 2
        w.unresolved_rewards.add('lost battle')
        w.claimed_rewards.add('claimed battle')
        w.save_progress()
        resumed = self.restarted()
        matched = resumed.expansion_catalog.identify(screen_with_logo('expansion-ex', .72), {'y': .727}, 'Bシリーズ', 30)
        self.assertEqual(matched, identity)
        self.assertIn(('中級', 'Bシリーズ', matched), resumed.exhausted_expansions)
        self.assertEqual(resumed.failed['lost battle'], 2)
        self.assertIn('claimed battle', resumed.claimed_rewards)
        self.assertIn('lost battle', resumed.unresolved_rewards)
        self.assertEqual(resumed.resume_difficulty, '中級')
        self.assertEqual(resumed.resume_series, 'Bシリーズ')

    def test_resume_seeks_saved_difficulty_then_series(self):
        w = self.worker
        w.difficulty = '上級'
        w.expansion_series = 'Bシリーズ'
        w.save_progress()
        w = self.restarted()
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション')]
        w.step()
        w.tap.assert_called_with(.5, .855, '保存した難易度から再開するため一覧へ戻る')
        self.rows = [self.row('ステップアップバトル'), self.row('初級', x=.7)]
        w.tap.reset_mock()
        w.step()
        w.tap.assert_not_called()
        w.swipe.assert_called()
        self.rows = [self.row('ステップアップバトル'), self.row('上級', x=.7)]
        w.step()
        self.assertEqual(w.difficulty, '上級')
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション')]
        w.step()
        self.assertFalse(w.needs_expansion_alignment)
        self.rows = self.popup()
        w.step()
        self.assertEqual(w.expansion_series, 'Bシリーズ')

    def test_step_checkpoints_selected_battle_without_waiting_for_shutdown(self):
        w = self.worker
        w.reward_color.return_value = .1
        self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション'),
                     self.row('テストデッキ', x=.66)]
        w.step()
        data = json.loads(w.progress.path.read_text())
        self.assertEqual(data['cursor']['battle'], w.selected)
        self.assertIn('テストデッキ', data['cursor']['battle'])

    def test_resumed_battle_does_not_double_count_total(self):
        w = self.worker
        w.battles = 1
        w.new_battles = 1
        w.in_battle = True
        w.selected = 'saved battle'
        w.save_progress()
        w = self.restarted()
        self.rows = [self.row('VS')]
        w.step()
        self.assertEqual(w.battles, 1)
        self.assertEqual(json.loads(w.progress.path.read_text())['total_battles'], 1)
        self.assertEqual(w.selected, 'saved battle')

    def test_new_content_remains_discoverable_after_completed_run(self):
        w = self.worker
        identity = w.expansion_catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Aシリーズ', 30)
        w.exhausted_expansions.add(('初級', 'Aシリーズ', identity))
        w.exhausted_difficulties.add('初級')
        w.status = 'complete'
        w.save_progress()
        w = self.restarted()
        self.assertFalse(w.exhausted_difficulties)
        updated = w.expansion_catalog.identify(screen_with_logo('expansion-ex'), {'y': .60}, 'Aシリーズ', 35)
        self.assertNotIn(('初級', 'Aシリーズ', updated), w.exhausted_expansions)

    def test_reset_progress_removes_cursor_and_keeps_backup(self):
        self.worker.difficulty = '上級'
        self.worker.save_progress()
        w = self.restarted(reset=True)
        self.assertIsNone(w.resume_difficulty)
        self.assertFalse(w.exhausted_expansions)
        self.assertTrue(w.progress.path.with_suffix('.json.bak').exists())

    def test_resume_rechecks_earlier_difficulties_after_saved_stage_finishes(self):
        self.worker.difficulty = '上級'
        self.worker.save_progress()
        w = self.restarted()
        self.rows = [self.row('ステップアップバトル'), self.row('上級', x=.7)]
        w.step()
        w.exhausted_difficulties.add('上級')
        w.tap.reset_mock()
        w.step()
        w.swipe.assert_called_with(reverse=True)
        self.rows = [self.row('ステップアップバトル'), self.row('初級', x=.7)]
        for _ in range(3):
            w.step()
        self.assertEqual(w.difficulty, '初級')

    def test_invalid_checkpoint_does_not_get_overwritten(self):
        self.worker.save_progress()
        data = json.loads(self.worker.progress.path.read_text())
        data['catalog'] = [{'series': 'Aシリーズ', 'total': 30, 'height': 3, 'pixels': 'bad'}]
        content = json.dumps(data)
        self.worker.progress.path.write_text(content)
        with self.assertRaisesRegex(RuntimeError, '元のファイルは保持'):
            self.restarted()
        self.assertEqual(self.worker.progress.path.read_text(), content)

    def test_changed_completion_count_reopens_previously_exhausted_expansion(self):
        w = self.worker
        w.series_initialized = True
        w.expansion_catalog.identify = Mock(return_value=0)
        key = ('初級', 'Aシリーズ', 0)
        w.exhausted_expansions.add(key)
        w.exhausted_counts[key] = 2
        self.rows = self.popup()  # Now displays 3/30.
        w.step()
        self.assertNotIn(key, w.exhausted_expansions)
        self.assertEqual(w.expansion, key)
        w.tap.assert_called_once()

    def test_connection_failure_keeps_progress_and_returns_nonzero(self):
        w = self.worker
        w.battles = w.new_battles = 15
        w.wins = 14
        w.selected = 'last battle'
        w.step = Mock(side_effect=WDAConnectionError('接続が切れました'))
        with patch('worker.signal.signal'), patch('worker.time.sleep'):
            self.assertEqual(w.run(), 75)
        data = json.loads(w.progress.path.read_text())
        self.assertEqual(data['status'], 'error')
        self.assertEqual(data['total_battles'], 15)
        self.assertEqual(data['total_wins'], 14)
        self.assertEqual(data['cursor']['battle'], 'last battle')
        restarted = self.restarted()
        self.assertEqual(restarted.previous_battles, 15)
        self.assertEqual(restarted.previous_wins, 14)

    def test_lost_reward_tap_response_reads_new_list_without_replaying_tap(self):
        w = self.worker
        w.selected = 'saved reward battle'
        w.result_recorded = True
        self.rows = [self.row('次へ', y=.915), self.row('プレイヤー経験値'),
                     self.row('初回報酬', y=.4)]

        def lost_response(*args):
            self.rows = [self.row('ステップアップバトル'), self.row('エキスパンション'),
                         self.row('クリア済みデッキ', x=.66)]
            raise WDAConnectionError('応答が途切れました')

        w.tap.side_effect = lost_response
        w.swipe.side_effect = lambda: setattr(w, 'running', False)
        with patch('worker.signal.signal'), patch('worker.time.sleep'):
            self.assertIsNone(w.run())
        w.tap.assert_called_once_with(.5, .915, '報酬を受け取って一覧へ')
        w.swipe.assert_called_once()
        self.assertIn('saved reward battle', w.claimed_rewards)
        self.assertTrue(any(call.args[0] == 'connection_recovered' for call in w.log.call_args_list))
        self.assertEqual(json.loads(w.progress.path.read_text())['status'], 'stopped')

    def test_start_tap_response_lost_still_counts_observed_battle_and_result(self):
        w = self.worker
        w.result_recorded = w.reward_recorded = True
        self.rows = [self.row('バトル！', y=.84), self.row('バトルルール'),
                     self.row('初回報酬', y=.4), self.row('ON', y=.92)]
        w.tap.side_effect = WDAConnectionError('応答が途切れました')
        with self.assertRaises(WDAConnectionError):
            w.step()
        self.assertFalse(w.result_recorded)
        self.assertFalse(w.reward_recorded)
        self.rows = [self.row('VS')]
        w.step()
        self.assertEqual(w.battles, 1)
        self.assertEqual(w.new_battles, 1)
        self.rows = [self.row('勝利', y=.2), self.row('タップですすむ', y=.91)]
        w.tap.side_effect = None
        w.step()
        self.assertEqual(w.wins, 1)

    def test_service_restart_preserves_total_battle_budget(self):
        w = self.worker
        w.previous_battles = 100
        w.new_battles = 2
        w.limit = 3
        w.run_baseline = 100
        w.save_progress()
        with patch.dict('os.environ', {'POKEPOKE_RUN_BASELINE': '100'}):
            resumed = self.restarted()
        resumed.limit = 3
        self.assertFalse(resumed.limit_reached())
        resumed.new_battles = 1
        self.assertTrue(resumed.limit_reached())


if __name__ == '__main__':
    unittest.main()
