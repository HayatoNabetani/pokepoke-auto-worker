#!/usr/bin/env python3
"""Run solo battles using screenshot OCR and the game's reward display."""
import argparse
import json
import os
import re
import signal
import time
from pathlib import Path

import numpy as np
from PIL import Image

from iphone import request, SESSION_FILE, WDAConnectionError
from observe import normalized, observe, ROOT
from exploration import ExpansionCatalog
from device import Device
from progress import ProgressFile
from random_battle import RandomBattle
from step_up import StepUp


def reward_color_fraction(image):
    rgb = np.asarray(image.convert('RGB'), dtype=float)
    high, low = rgb.max(axis=2), rgb.min(axis=2)
    saturation = (high - low) / np.maximum(high, 1)
    return float(np.mean((saturation > .3) & (high > 100)))


class Worker:
    def __init__(self, limit, timeout, reset_progress=False):
        self.limit = limit
        self.timeout = timeout
        self.session = SESSION_FILE.read_text().strip()
        self.prefix = '/session/' + self.session
        self.device = Device(self.session)
        self.random_battle = RandomBattle()
        self.step_up = StepUp()
        self.running = True
        self.battles = 0
        self.wins = 0
        self.rows = []
        self.screen = None
        self.in_battle = False
        self.battle_since = None
        self.unknown_since = None
        self.home_recoveries = 0
        self.selected = None
        self.failed = {}
        self.list_fingerprint = None
        self.list_stalls = 0
        self.expansion = None
        self.exhausted_expansions = set()
        self.exhausted_counts = {}
        self.observed_counts = {}
        self.difficulty = '初級'
        self.exhausted_difficulties = set()
        self.pending_dismiss = False
        self.expansion_series = 'Aシリーズ'
        self.expansion_fingerprint = None
        self.expansion_stalls = 0
        self.exhausted_series = set()
        self.result_recorded = False
        self.reward_recorded = False
        self.series_initialized = False
        self.series_needs_selection = False
        self.expansion_catalog = ExpansionCatalog()
        self.exploration_actions = 0
        self.difficulty_fingerprint = None
        self.difficulty_stalls = 0
        self.expansion_read_failures = 0
        self.difficulty_read_failures = 0
        self.series_order = []
        self.deck_read_failures = 0
        self.unresolved_rewards = set()
        self.claimed_rewards = set()
        self.status = 'running'
        self.previous_battles = 0
        self.previous_wins = 0
        self.new_battles = 0
        self.resume_battle = False
        self.resume_difficulty = None
        self.resume_series = None
        self.resume_fingerprint = None
        self.resume_stalls = 0
        self.resume_navigation_needed = False
        self.needs_expansion_alignment = False
        self.restart_difficulty_scan = False
        self.top_fingerprint = None
        self.top_stalls = 0
        (ROOT / 'logs').mkdir(exist_ok=True)
        self.progress = ProgressFile(ROOT / '.runtime' / 'progress.json')
        if reset_progress:
            self.progress.reset()
        self.restore_progress()
        self.run_baseline = int(os.getenv('POKEPOKE_RUN_BASELINE', str(self.previous_battles)))

    def limit_reached(self):
        return bool(self.limit and self.previous_battles + self.new_battles - self.run_baseline >= self.limit)

    def restore_progress(self):
        data = self.progress.load()
        if data is None:
            return
        try:
            self.expansion_catalog.restore(data['catalog'])
            keys = data['exhausted_expansions']
            for key in keys:
                if (len(key) != 3 or not all(isinstance(v, str) for v in key[:2])
                        or not isinstance(key[2], int) or not 0 <= key[2] < len(self.expansion_catalog.entries)):
                    raise ValueError('Invalid expansion key')
            self.exhausted_expansions = {tuple(key) for key in keys}
            for record in data.get('exhausted_counts', []):
                key = tuple(record['key'])
                if key not in self.exhausted_expansions or not isinstance(record['done'], int) or record['done'] < 0:
                    raise ValueError('Invalid expansion count')
                self.exhausted_counts[key] = record['done']
            for name in ('failed', 'claimed_rewards', 'unresolved_rewards'):
                value = data[name]
                if name == 'failed':
                    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, int) or v < 0 for k, v in value.items()):
                        raise ValueError('Invalid failures')
                    self.failed = value
                else:
                    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
                        raise ValueError('Invalid rewards')
                    setattr(self, name, set(value))
            cursor = data['cursor']
            self.resume_difficulty = cursor['difficulty']
            self.resume_series = cursor['series']
            if not isinstance(self.resume_difficulty, str) or not isinstance(self.resume_series, str):
                raise ValueError('Invalid cursor')
            self.difficulty = self.resume_difficulty
            self.expansion_series = self.resume_series
            self.selected = cursor.get('battle')
            if self.selected is not None and not isinstance(self.selected, str):
                raise ValueError('Invalid battle')
            self.result_recorded = bool(data.get('result_recorded'))
            self.reward_recorded = bool(data.get('reward_recorded'))
            self.resume_battle = bool(data.get('in_battle')) and not self.result_recorded
            self.previous_battles = data['total_battles']
            self.previous_wins = data['total_wins']
            if any(not isinstance(v, int) or v < 0 for v in (self.previous_battles, self.previous_wins)):
                raise ValueError('Invalid totals')
            # Revisit difficulty/series lists to discover additions. Only stable
            # expansion identities are skipped across runs.
            self.resume_navigation_needed = True
            self.log('progress_loaded', difficulty=self.resume_difficulty,
                     series=self.resume_series, expansions=len(self.exhausted_expansions))
        except (KeyError, ValueError, TypeError, IndexError):
            raise RuntimeError('進捗ファイルの内容が不正です。元のファイルは保持しています。--reset-progress で再探索できます。') from None

    def save_progress(self):
        self.progress.save({
            'status': self.status,
            'cursor': {'difficulty': self.difficulty, 'series': self.expansion_series,
                       'expansion': self.expansion, 'battle': self.selected},
            'exhausted_expansions': sorted(self.exhausted_expansions),
            'exhausted_counts': [{'key': key, 'done': done}
                                 for key, done in sorted(self.exhausted_counts.items())
                                 if key in self.exhausted_expansions],
            'exhausted_difficulties': sorted(self.exhausted_difficulties),
            'exhausted_series': sorted(self.exhausted_series),
            'failed': self.failed, 'claimed_rewards': sorted(self.claimed_rewards),
            'unresolved_rewards': sorted(self.unresolved_rewards),
            'total_battles': self.previous_battles + self.new_battles,
            'total_wins': self.previous_wins + self.wins,
            'in_battle': self.in_battle or self.resume_battle,
            'result_recorded': self.result_recorded, 'reward_recorded': self.reward_recorded,
            'catalog': self.expansion_catalog.export(),
        })

    def log(self, event, **values):
        entry = {'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'event': event, **values}
        print(json.dumps(entry, ensure_ascii=False), flush=True)
        with (ROOT / 'logs' / 'events.jsonl').open('a') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')

    def find(self, text, ymin=0, ymax=1, exact=False):
        needle = normalized(text)
        return next((r for r in self.rows if ymin <= r['y'] <= ymax and
                     (normalized(r['text']) == needle if exact else
                      needle in normalized(r['text']))), None)

    def tap(self, x, y, reason):
        self.unknown_since = None
        self.log('tap', x=round(x, 4), y=round(y, 4), reason=reason)
        # WDA uses logical points, while the screenshot is rendered at 3x on this iPhone.
        request('POST', self.prefix + '/wda/tap', {'x': x * 402, 'y': y * 874})
        time.sleep(2)

    def tap_text(self, row, reason):
        self.tap(row['x'], row['y'], reason)

    def swipe(self, reverse=False, *, top=360, bottom=680):
        request('POST', self.prefix + '/actions', {'actions': [{
            'type': 'pointer', 'id': 'finger', 'parameters': {'pointerType': 'touch'},
            'actions': [
                {'type': 'pointerMove', 'duration': 0, 'x': 280, 'y': top if reverse else bottom},
                {'type': 'pointerDown', 'button': 0},
                {'type': 'pause', 'duration': 100},
                {'type': 'pointerMove', 'duration': 650, 'x': 280, 'y': bottom if reverse else top},
                {'type': 'pointerUp', 'button': 0}]}]})
        time.sleep(2)

    def reward_color(self, row):
        # The right side of an uncleared battle contains colored reward icons.
        # Cleared battles display a pale check mark in the same area.
        width, height = self.screen.size
        top = row['y'] + row['height'] / 2 + 0.015
        bottom = min(top + 0.095, 0.805)
        if bottom <= top:
            return 0
        crop = self.screen.crop((int(width * .65), int(height * top),
                                 int(width * .95), int(height * bottom)))
        return reward_color_fraction(crop)

    def series_tabs(self):
        return sorted({normalized(r['text']) for r in self.rows
                       if r['y'] > .8 and normalized(r['text']).endswith('シリーズ')})

    def home_navigation_visible(self):
        width, height = self.screen.size
        icon = self.screen.crop((int(width * .08), int(height * .915),
                                 int(width * .17), int(height * .95)))
        with Image.open(Path(__file__).parent / 'assets' / 'home-navigation.png') as template:
            expected = np.asarray(template.convert('L').resize((32, 32)), dtype=float)
        actual = np.asarray(icon.convert('L').resize((32, 32)), dtype=float)
        expected -= expected.mean()
        actual -= actual.mean()
        denominator = np.linalg.norm(expected) * np.linalg.norm(actual)
        return bool(actual.std() > 10 and denominator > 0
                    and np.sum(actual * expected) / denominator > .85)

    def return_home(self, reason):
        if self.home_recoveries >= 2:
            raise RuntimeError('ホームからの復帰を2回試みても探索を続けられませんでした。screen.pngを確認してください。')
        self.home_recoveries += 1
        self.unknown_since = None
        self.resume_difficulty = self.difficulty
        self.resume_series = self.expansion_series
        self.resume_navigation_needed = True
        self.series_initialized = False
        self.series_needs_selection = False
        self.needs_expansion_alignment = False
        self.pending_dismiss = False
        self.resume_fingerprint = self.list_fingerprint = self.expansion_fingerprint = None
        self.resume_stalls = self.list_stalls = self.expansion_stalls = 0
        self.log('returning_to_home', reason=reason, attempt=self.home_recoveries)
        self.tap(.125, .932, 'ホーム画面へ戻ってひとりでバトルを再開')

    def battle_rows(self, *, ymin=.36, ymax=.78):
        """Join adjacent title lines before searching for the word デッキ."""
        candidates = []
        for row in self.rows:
            text = normalized(row['text'])
            if not (.35 < row['x'] < .95 and ymin < row['y'] < ymax):
                continue
            # Exclude challenge counts and small icon annotations such as F/EXP.
            japanese = re.search(r'[\u3040-\u30ff\u3400-\u9fff]', text)
            if japanese or (len(text) >= 3 and row.get('width', 0) > .1
                            and any(c.isalpha() for c in text)):
                candidates.append(row)
        groups = []
        for row in sorted(candidates, key=lambda r: (r['y'], r['x'])):
            left = row['x'] - row.get('width', 0) / 2
            if groups:
                previous = groups[-1][-1]
                previous_left = previous['x'] - previous.get('width', 0) / 2
                if 0 < row['y'] - previous['y'] < .04 and abs(left - previous_left) < .06:
                    groups[-1].append(row)
                    continue
            groups.append([row])
        titles = []
        for group in groups:
            text = ''.join(row['text'] for row in group)
            if 'デッキ' not in normalized(text):
                continue
            left = min(row['x'] - row.get('width', 0) / 2 for row in group)
            right = max(row['x'] + row.get('width', 0) / 2 for row in group)
            top = min(row['y'] - row['height'] / 2 for row in group)
            bottom = max(row['y'] + row['height'] / 2 for row in group)
            titles.append({'text': text, 'x': (left + right) / 2, 'y': (top + bottom) / 2,
                           'width': right - left, 'height': bottom - top})
        return titles

    def finish_expansion(self, reason='別エキスパンションを探す'):
        if self.expansion:
            self.exhausted_expansions.add(self.expansion)
            identity = self.expansion[2]
            if identity in self.observed_counts:
                self.exhausted_counts[self.expansion] = self.observed_counts[identity]
            self.log('expansion_exhausted', expansion=self.expansion, reason=reason)
        self.series_needs_selection = self.series_initialized
        self.tap_text(self.find('エキスパンション'), reason)
        self.list_stalls = 0
        self.deck_read_failures = 0

    def difficulty_rows(self):
        # Ordinary levels have right-hand badges; additional battle types can
        # instead have a centered card title, followed by completion counts.
        badges = [r for r in self.rows if .62 < r['x'] < .9 and .2 < r['y'] < .85
                  and '/' not in normalized(r['text'])
                  and not normalized(r['text']).endswith('バトル')
                  and any(c.isalpha() for c in normalized(r['text']))]
        return sorted(badges + self.difficulty_card_titles(), key=lambda r: r['y'])

    def difficulty_card_titles(self, confirm_counts=True):
        titles = [r for r in self.rows if .3 < r['x'] < .85 and .2 < r['y'] < .85
                  and normalized(r['text']).endswith('バトル')
                  and 'ステップアップ' not in normalized(r['text'])]
        if not confirm_counts:
            return titles
        counts = [r for r in self.rows if .38 < r['x'] < .9 and r['y'] < .83
                  and re.search(r'\d+/\d+', normalized(r['text']))]
        return [title for title in titles if any(0 < count['y'] - title['y'] < .09 for count in counts)]

    @staticmethod
    def difficulty_view(rows):
        # The same labels can remain visible while their cards are scrolling.
        return tuple((normalized(r['text']), round(r['y'], 2)) for r in rows)

    def battle_list_visible(self):
        return bool(self.find('エキスパンション') and (
            self.find('ステップアップ') or any(
                normalized(r['text']).endswith('バトル') and r['y'] < .32 for r in self.rows)))

    def step(self):
        try:
            return self.step_screen()
        finally:
            self.save_progress()

    def start_auto_battle(self, battle, mode=None, selected=None):
        off = self.find('OFF', ymin=.85, exact=True)
        on = self.find('ON', ymin=.85, exact=True)
        if off:
            self.tap_text(off, 'オートONへ切り替え')
            return 1
        if not on:
            raise RuntimeError('オートONを確認できないため、対戦を開始しませんでした。')
        if self.limit_reached():
            self.log('battle_limit_reached')
            self.running = False
            return 0
        if selected is not None:
            self.selected = selected
        # The tap may reach the phone even if its reply is lost. Account for
        # the result when a fresh screen confirms that a battle started.
        self.result_recorded = False
        self.reward_recorded = False
        self.tap_text(battle, 'オート対戦開始')
        self.battles += 1
        self.new_battles += 1
        self.resume_battle = False
        self.in_battle = True
        self.battle_since = time.monotonic()
        self.log('battle_started', count=self.battles, selected=self.selected, mode=mode)
        self.exploration_actions = 0
        return 8

    def step_screen(self):
        if self.device.unlock():
            self.device.activate()
            self.log('device_unlocked')
            return 3
        self.device.wait_foreground()
        live_path = ROOT / 'logs' / 'current.png'
        self.rows = observe(live_path)
        self.screen = Image.open(live_path).copy()
        self.screen.save(ROOT / 'screen.png')
        if self.screen.size != (1206, 2622):
            raise RuntimeError('この実機で確認した画面サイズと異なるため停止しました。')
        # Do not send inputs outside the target app.
        if self.device.wait_foreground():
            # An overlay appeared during capture. Read a fresh frame next time.
            return 2

        # Results can still contain a VS heading. Handle them before deciding
        # that the battle is in progress or checking its time limit.
        finish = self.handle_result()
        if finish is not None:
            return finish

        if self.find('対戦相手', ymax=.2) or self.find('VS', exact=True):
            if not self.in_battle:
                self.in_battle = True
                self.battles += 1
                if not self.resume_battle:
                    self.new_battles += 1
                self.resume_battle = False
                self.battle_since = time.monotonic()
                self.log('battle_observed', selected=self.selected)
            if time.monotonic() - self.battle_since > self.timeout:
                raise RuntimeError('対戦が制限時間を超えました。画面を確認してください。')
            self.unknown_since = None
            return 8

        start = self.find('でスタート', ymin=.7)
        if start:
            self.tap_text(start, 'スタート')
            return 3

        if self.find('中断されたバトル'):
            resume = self.find('はい', exact=True)
            if resume:
                self.tap_text(resume, '中断された対戦を再開')
                return 3

        if self.in_battle:
            if time.monotonic() - self.battle_since > self.timeout:
                raise RuntimeError('対戦が制限時間を超えました。画面を確認してください。')
            self.unknown_since = None
            return 8

        if self.find('ランクマッチ', ymax=.3) and self.find('シーズン戦績', ymin=.8):
            self.return_home('ランクマッチの待機画面から探索へ戻る')
            return 3

        solo = self.find('ひとりで', ymin=.5, ymax=.72)
        random = self.find('ランダムバトル', ymin=.7, ymax=.84, exact=True)
        stepup = self.find('ステップアップバトル', ymin=.7, ymax=.84, exact=True)
        if solo and random and stepup:
            if self.limit_reached():
                self.log('battle_limit_reached')
                self.running = False
                return 0
            if self.step_up.complete or self.random_battle.season:
                self.tap_text(random, 'ランダムバトルの報酬一覧へ')
            else:
                self.tap_text(stepup, 'ステップアップバトルの一覧へ')
            return 2

        for mode in (self.random_battle, self.step_up):
            delay = mode.handle(self)
            if delay is not None:
                return delay

        if not self.in_battle and self.limit_reached():
            if self.battle_list_visible():
                self.log('battle_limit_reached')
                self.running = False
                return 0

        battle = self.find('バトル!', ymin=.65)
        if battle and self.find('バトルルール'):
            if not self.find('初回報酬', ymax=.45):
                self.log('skip_claimed_reward', selected=self.selected)
                if self.selected:
                    self.failed[self.selected] = 2
                self.tap(.5, .915, '初回報酬が表示されないため一覧へ戻る')
                return 2
            return self.start_auto_battle(battle)

        if self.find('エキスパンション選択'):
            if self.resume_navigation_needed:
                self.tap(.5, .915, '保存した難易度へ戻るため選択を閉じる')
                return 2
            tabs = self.series_tabs()
            if not tabs:
                return 3
            self.series_order = sorted(set(self.series_order) | set(tabs))
            if not self.series_initialized:
                self.series_initialized = True
                self.expansion_series = self.resume_series if self.resume_series in tabs else self.series_order[0]
                self.resume_series = None
                self.exhausted_series.clear()
                self.expansion_fingerprint = None
                self.expansion_stalls = 0
                if self.find(self.expansion_series):
                    self.tap_text(self.find(self.expansion_series), self.expansion_series + 'から未クリアを探す')
                    return 2
            if self.series_needs_selection:
                tab = self.find(self.expansion_series)
                if not tab:
                    raise RuntimeError('探索中のシリーズのタブを読めないため停止しました。')
                self.series_needs_selection = False
                self.tap_text(tab, self.expansion_series + 'の探索を再開')
                return 2
            header = self.find('エキスパンション選択')
            min_count_y = header['y'] + header.get('height', .03) / 2 + .13
            counts = [r for r in self.rows if re.fullmatch(r'\d+/\d+', normalized(r['text']))
                      and .38 < r['x'] < .6 and min_count_y < r['y'] < .81]
            if not counts and not self.find('ありません', ymin=.2, ymax=.8):
                self.expansion_read_failures += 1
                if self.expansion_read_failures >= 3:
                    raise RuntimeError('エキスパンション一覧の件数を読めないため停止しました。未受領なしとは判定していません。')
                return 3
            self.expansion_read_failures = 0
            visible_keys = []
            for row in sorted(counts, key=lambda r: r['y']):
                done, total = map(int, normalized(row['text']).split('/'))
                identity = self.expansion_catalog.identify(self.screen, row, self.expansion_series, total)
                key = (self.difficulty, self.expansion_series, identity)
                self.observed_counts[identity] = done
                if key in self.exhausted_counts and self.exhausted_counts[key] != done:
                    self.exhausted_expansions.discard(key)
                    del self.exhausted_counts[key]
                    self.log('expansion_progress_changed', expansion=key, done=done)
                visible_keys.append(key)
                if done < total and key not in self.exhausted_expansions:
                    self.expansion = key
                    self.tap(.5, row['y'] - .07, '未クリアを含むエキスパンション')
                    self.list_fingerprint = None
                    self.list_stalls = 0
                    self.expansion_stalls = 0
                    self.log('expansion_selected', difficulty=self.difficulty,
                             series=self.expansion_series, identity=identity)
                    return 2
            fingerprint = tuple(visible_keys)
            self.expansion_stalls = self.expansion_stalls + 1 if fingerprint == self.expansion_fingerprint else 0
            self.expansion_fingerprint = fingerprint
            if self.expansion_stalls >= 2:
                self.exhausted_series.add(self.expansion_series)
                other = next((name for name in self.series_order if name not in self.exhausted_series), None)
                if other and self.find(other):
                    self.tap_text(self.find(other), '別シリーズを探す')
                    self.expansion_series = other
                    self.expansion_stalls = 0
                    self.expansion_fingerprint = None
                    self.log('series_changed', difficulty=self.difficulty, series=other)
                elif other:
                    raise RuntimeError('未探索シリーズのタブを読めないため停止しました。')
                else:
                    self.exhausted_difficulties.add(self.difficulty)
                    self.pending_dismiss = True
                    self.series_initialized = False
                    self.log('difficulty_exhausted', difficulty=self.difficulty)
                    self.tap(.5, .915, 'エキスパンション選択を閉じる')
            else:
                self.swipe()
            return 2

        if self.battle_list_visible():
            if self.resume_navigation_needed:
                self.resume_navigation_needed = False
                self.tap(.5, .855, '保存した難易度から再開するため一覧へ戻る')
                return 2
            if self.needs_expansion_alignment:
                self.needs_expansion_alignment = False
                self.tap_text(self.find('エキスパンション'), '探索するエキスパンションを確認')
                return 2
            if self.pending_dismiss:
                self.pending_dismiss = False
                self.exhausted_series.clear()
                self.tap(.5, .855, '別の難易度へ戻る')
                return 2
            if self.find('この難易度のバトルはありません', ymin=.36, ymax=.8):
                self.finish_expansion('この難易度のバトルがないため別エキスパンションを探す')
                return 2
            decks = self.battle_rows()
            if not decks:
                self.deck_read_failures += 1
                if self.deck_read_failures >= 3:
                    raise RuntimeError('バトル一覧を読めないため停止しました。未受領なしとは判定していません。')
                return 3
            self.deck_read_failures = 0
            for row in sorted(decks, key=lambda r: r['y']):
                score = self.reward_color(row)
                key = str((self.difficulty, self.expansion, normalized(row['text'])))
                if score > .035 and key not in self.claimed_rewards and self.failed.get(key, 0) < 2:
                    self.selected = key
                    self.log('unclaimed_reward_candidate', deck=row['text'], color_score=score)
                    self.tap_text(row, '初回報酬アイコンが残るバトル')
                    return 2
            fingerprint = tuple(normalized(r['text']) for r in decks)
            self.list_stalls = self.list_stalls + 1 if fingerprint == self.list_fingerprint else 0
            self.list_fingerprint = fingerprint
            if self.list_stalls >= 2:
                self.finish_expansion()
            else:
                self.swipe()
            return 2

        if self.find('ひとりで') and self.find('ステップアップ', ymin=.55):
            self.tap_text(self.find('ステップアップ', ymin=.55), 'ステップアップバトルへ')
            return 2

        if self.find('ステップアップ') or self.difficulty_card_titles(confirm_counts=False):
            visible = []
            rows = self.difficulty_rows()
            raw_cards = self.difficulty_card_titles(confirm_counts=False)
            confirmed = {normalized(r['text']) for r in self.difficulty_card_titles()}
            unread_cards = any(normalized(r['text']) not in confirmed for r in raw_cards)
            if not rows or unread_cards:
                self.difficulty_read_failures += 1
                if self.difficulty_read_failures >= 3:
                    raise RuntimeError('難易度一覧を読めないため停止しました。探索完了とは判定していません。')
                if unread_cards:
                    self.swipe()
                return 3
            self.difficulty_read_failures = 0
            if self.restart_difficulty_scan and not self.resume_difficulty:
                fingerprint = self.difficulty_view(rows)
                self.top_stalls = self.top_stalls + 1 if fingerprint == self.top_fingerprint else 0
                self.top_fingerprint = fingerprint
                if self.top_stalls < 2:
                    self.swipe(reverse=True)
                    return 2
                self.restart_difficulty_scan = False
            if self.resume_difficulty:
                target = next((r for r in rows if normalized(r['text']) == self.resume_difficulty), None)
                if target:
                    rows = [target]
                    self.resume_difficulty = None
                    self.resume_navigation_needed = False
                    self.restart_difficulty_scan = True
                else:
                    fingerprint = self.difficulty_view(rows)
                    self.resume_stalls = self.resume_stalls + 1 if fingerprint == self.resume_fingerprint else 0
                    self.resume_fingerprint = fingerprint
                    if self.resume_stalls < 2:
                        self.swipe()
                        return 2
                    self.log('resume_difficulty_unavailable', difficulty=self.resume_difficulty)
                    self.resume_difficulty = None
                    self.resume_series = None
                    self.restart_difficulty_scan = True
                    return 2
            for row in rows:
                difficulty = normalized(row['text'])
                visible.append(difficulty)
                if difficulty not in self.exhausted_difficulties:
                    self.difficulty = difficulty
                    self.series_initialized = False
                    self.series_needs_selection = False
                    self.expansion = None
                    self.exploration_actions = 0
                    self.difficulty_stalls = 0
                    self.difficulty_fingerprint = None
                    self.series_order = []
                    self.needs_expansion_alignment = True
                    self.log('difficulty_selected', difficulty=difficulty)
                    self.tap_text(row, '難易度を選択')
                    return 2
            fingerprint = self.difficulty_view(rows)
            self.difficulty_stalls = self.difficulty_stalls + 1 if fingerprint == self.difficulty_fingerprint else 0
            self.difficulty_fingerprint = fingerprint
            if visible and self.difficulty_stalls >= 2:
                if self.unresolved_rewards:
                    raise RuntimeError('再挑戦しても勝てないバトルが残っています。報酬の全受領とは判定していません。')
                self.log('no_unclaimed_battles_found')
                self.status = 'complete'
                self.running = False
                return 0
            self.swipe()
            return 2

        solo = self.find('ひとりで', ymin=.55)
        stepup = self.find('ステップアップ', ymin=.55)
        if stepup:
            self.tap_text(stepup, 'ステップアップバトルへ')
            return 2
        if solo:
            self.tap_text(solo, 'ひとりでバトルへ')
            return 2
        if self.find('ゲットチャレンジ') and self.find('ショップ'):
            self.tap(278 / 402, 814 / 874, '下部のバトルメニュー')
            return 2
        if self.find('提供割合', ymin=.8) and self.find('他の拡張パック', ymin=.8):
            self.tap(278 / 402, 814 / 874, 'パック詳細から下部のバトルメニューへ')
            return 2

        if self.unknown_since is None:
            self.unknown_since = time.monotonic()
            self.log('waiting_for_known_screen', text=[r['text'] for r in self.rows])
        elif time.monotonic() - self.unknown_since > 60:
            if self.home_navigation_visible():
                self.return_home('未対応画面が続いたためホームから復帰')
                return 3
            raise RuntimeError('未対応の画面が60秒続いたため停止しました。screen.pngを確認してください。')
        return 5

    def handle_result(self):
        if self.find('デッキを見直して再挑戦') and self.find('レンタルデッキ'):
            close = (self.find('X', ymin=.65, ymax=.85, exact=True)
                     or self.find('×', ymin=.65, ymax=.85, exact=True)
                     or self.find('✕', ymin=.65, ymax=.85, exact=True))
            if close:
                self.tap_text(close, '敗戦後のおすすめデッキ通知を閉じる')
                return 2
        advance = self.find('タップですすむ', ymin=.85)
        victory = self.find('勝利', ymax=.35) or self.find('勝ち', ymax=.35)
        defeat = self.find('敗北', ymax=.35) or self.find('負け', ymax=.35)
        next_button = self.find('次へ', ymin=.8, exact=True)
        no_rewards = self.find('獲得した報酬はありません')
        continue_button = advance or (next_button if no_rewards else None)
        if continue_button and (victory or defeat or self.result_recorded):
            if not self.result_recorded:
                self.result_recorded = True
                self.in_battle = False
                self.resume_battle = False
                if victory:
                    self.wins += 1
                elif self.selected and not self.selected.startswith(('random:', 'step_up:')):
                    self.failed[self.selected] = self.failed.get(self.selected, 0) + 1
                    if self.failed[self.selected] >= 2:
                        self.unresolved_rewards.add(self.selected)
                self.log('battle_result', outcome='win' if victory else 'loss', selected=self.selected)
            self.tap_text(continue_button, '報酬のない対戦結果から一覧へ' if no_rewards and not advance else '対戦結果の続きへ')
            if no_rewards and not advance:
                self.list_fingerprint = None
                self.list_stalls = 0
            return 2
        if next_button and self.find('プレイヤー経験値'):
            self.in_battle = False
            if self.find('初回報酬') and not self.reward_recorded:
                self.reward_recorded = True
                self.unresolved_rewards.discard(self.selected)
                if self.selected:
                    self.claimed_rewards.add(self.selected)
                self.log('first_reward_received', selected=self.selected)
                self.screen.save(ROOT / 'logs' / f'reward-{self.battles}.png')
            self.tap_text(next_button, '報酬を受け取って一覧へ')
            self.list_fingerprint = None
            self.list_stalls = 0
            return 3
        if (self.find('新たなバトルがオープン')
                or self.find('新しいバトルがオープンしました')):
            ok = self.find('OK', ymin=.5, exact=True)
            if ok:
                self.tap_text(ok, '新しいバトル解放のお知らせを閉じる')
            return 2
        return None

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, 'running', False))
        self.log('worker_started', limit=self.limit)
        connection_failures = 0
        try:
            while self.running:
                if not self.in_battle and self.exploration_actions >= 200:
                    raise RuntimeError('探索が進まないため停止しました。ログとscreen.pngを確認してください。')
                if not self.in_battle:
                    self.exploration_actions += 1
                try:
                    delay = self.step()
                except WDAConnectionError as error:
                    if not self.running:
                        break
                    connection_failures += 1
                    if connection_failures >= 3:
                        raise
                    self.log('connection_recovery_wait', attempt=connection_failures,
                             error=str(error))
                    # Discard the captured screen and never replay the failed
                    # request. step() verifies the app and reads a fresh frame.
                    self.rows = []
                    self.screen = None
                    self.unknown_since = None
                    time.sleep(2)
                    continue
                if connection_failures:
                    self.log('connection_recovered', action='画面を再確認して続行')
                    connection_failures = 0
                time.sleep(delay)
        except KeyboardInterrupt:
            self.log('stopped_by_user')
        except WDAConnectionError as error:
            self.status = 'error'
            self.log('stopped_on_connection_error', error=str(error))
            return 75  # start.sh can restart WDA and resume the checkpoint.
        except Exception as error:
            self.status = 'error'
            self.log('stopped_on_error', error=str(error))
            raise
        finally:
            if self.status == 'running':
                self.status = 'stopped'
            self.save_progress()
            self.log('worker_finished', battles=self.battles, wins=self.wins)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-battles', type=int, default=0,
                        help='0: 回数制限なし。ゲーム画面で報酬の獲得状況を確認して終了')
    parser.add_argument('--battle-timeout', type=int, default=900)
    parser.add_argument('--reset-progress', action='store_true',
                        help='保存した探索記録を退避し、最初から探索する')
    args = parser.parse_args()
    if args.max_battles < 0 or args.battle_timeout < 1:
        parser.error('max-battles must be nonnegative; battle-timeout must be positive')
    raise SystemExit(Worker(args.max_battles, args.battle_timeout, args.reset_progress).run() or 0)
