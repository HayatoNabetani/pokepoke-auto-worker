"""Clear the current season's solo step-up battles in the game's order."""
import re

import numpy as np

from observe import normalized


def stage_title_positions(screen):
    """Locate fully visible cards, even when OCR misses their title."""
    width, height = screen.size
    strip = np.asarray(screen.getchannel('R'), dtype=np.float32)
    gap, window = max(1, round(width * .004)), max(2, round(width * .007))
    centers = np.arange(round(height * .385), round(height * .895))

    def contrast(left, right):
        column = strip[:, round(width * left):round(width * right)].mean(axis=1)
        sums = np.r_[0, column].cumsum()
        above = sums[centers - gap] - sums[centers - gap - window]
        below = sums[centers + gap + window] - sums[centers + gap]
        return (above - below) / window

    # The bottom shadow spans both strips. Text and icons farther up the
    # card only cross one of them. The title sits above the edge by .212W.
    shadow = np.minimum(contrast(.655, .725), contrast(.855, .905))
    edges = []
    for y, strength in zip(centers[shadow > 32], shadow[shadow > 32]):
        if not edges or y - edges[-1][0] > width * .023:
            edges.append((y, strength))
        elif strength > edges[-1][1]:
            edges[-1] = (y, strength)
    return [float((y - width * .212) / height) for y, _ in edges
            if .395 < (y - width * .212) / height < .815]


def stage_status(screen, row):
    """Read the lock, reward icons or check mark on a visible stage card."""
    width, height = screen.size
    title_y = row['y'] * height

    def pixels(left, top, right, bottom):
        return np.asarray(screen.crop((round(left * width), round(title_y + top * width),
                                       round(right * width), round(title_y + bottom * width))),
                          dtype=np.int16)[..., :3]

    # Width-relative offsets follow the card layout as the list scrolls.
    lock = pixels(.46, .015, .55, .095)
    if np.mean(lock.max(axis=2) < 130) > .07:
        return 'locked'

    rewards = pixels(.72, .105, .94, .205)
    high, low = rewards.max(axis=2), rewards.min(axis=2)
    if np.mean((high - low > .3 * high) & (high > 100)) > .095:
        return 'available'

    # The completed card has a pale check. Compare both arms and the bend
    # with nearby blank areas so the footer's blue gradient cannot count.
    def red_at(x, y):
        return pixels(x - .007, y - .007, x + .007, y + .007)[..., 0].mean()

    samples = [((.801, .135), (.828, .110)), ((.85, .177), (.866, .112)),
               ((.90, .124), (.866, .112))]
    if all(5 < red_at(*background) - red_at(*check) < 34 for check, background in samples):
        return 'cleared'
    return 'unknown'


class StepUp:
    def __init__(self):
        self.complete = False
        self.list_seen = False
        self.selected = None
        self.unread_frames = 0
        self.fingerprint = None
        self.stalls = 0
        self.rescanning = False
        self.rescanned = False

    def handle(self, worker):
        battle = worker.find('バトル!', ymin=.75, exact=True)
        opponent = worker.find('デッキ', ymin=.22, ymax=.32)
        if (self.list_seen and battle and (opponent or self.selected)
                and worker.find('バトルルール', ymax=.2)):
            if worker.find('初回報酬', ymin=.29, ymax=.44):
                self.unread_frames = 0
                key = 'step_up:' + normalized(opponent['text'] if opponent else self.selected)
                return worker.start_auto_battle(battle, mode='step_up', selected=key)
            if self.selected:
                return self.wait_for_frame('ステップアップバトルの初回報酬を読み取れませんでした。')
            worker.tap(.5, .915, 'クリア済みのステップアップバトルから一覧に戻る')
            return 2

        header = worker.find('ステップアップバトル', ymax=.18, exact=True)
        expiration = any(row['y'] < .4 and re.search(r'\d{4}/\d{1,2}/\d{1,2}', normalized(row['text']))
                         for row in worker.rows)
        footer = worker.find('デッキ', ymin=.83, ymax=.91, exact=True)
        # The fixed banner distinguishes this list from the older flow. The
        # deck shortcut helps recognize later frames when OCR misses the banner.
        if not (header and (expiration or footer)) and not (
            self.list_seen and expiration and footer and not worker.find('ランダムバトル')
        ):
            return None

        self.list_seen = True
        self.selected = None
        if worker.limit_reached():
            worker.log('battle_limit_reached')
            worker.running = False
            return 0
        if self.complete:
            return self.back_to_solo(worker)

        # Keep titles whose reward strip is on screen, including the lowest
        # fully shown card behind the list's translucent footer.
        rows = worker.battle_rows(ymin=.395, ymax=.815)
        physical_rows = stage_title_positions(worker.screen)
        for y in physical_rows:
            closest = min(rows, key=lambda row: abs(row['y'] - y), default=None)
            if closest is not None and abs(closest['y'] - y) < .019:
                # OCR can join a difficulty badge with the title, shifting its
                # center. Use card geometry to keep the icon crops aligned.
                closest['y'] = y
            else:
                rows.append({'text': 'タイトルが読み取れないステージ', 'x': .58, 'y': y})
        cards = [(row, stage_status(worker.screen, row)) for row in sorted(rows, key=lambda row: row['y'])]
        if not cards:
            return self.wait_for_frame('ステップアップバトルの一覧を読み取れませんでした。')
        self.unread_frames = 0

        for row, status in cards:
            if status == 'locked':
                break
            if status == 'available':
                self.fingerprint = None
                self.stalls = 0
                self.rescanning = False
                self.rescanned = False
                self.selected = row['text']
                worker.log('step_up_stage_selected', deck=self.selected)
                worker.tap_text(row, '次のステップアップバトルを選択')
                return 2

        fingerprint = tuple((row['text'], round(row['y'], 2), status) for row, status in cards)
        self.stalls = self.stalls + 1 if fingerprint == self.fingerprint else 0
        self.fingerprint = fingerprint
        if self.stalls >= 2:
            # At the bottom there is a gap between the final card and the
            # navigation controls. A full viewport can still hide more cards.
            final_card_visible = physical_rows and .67 <= physical_rows[-1] <= .74
            if self.rescanning:
                self.rescanning = False
            elif final_card_visible and all(status == 'cleared' for _, status in cards):
                self.complete = True
                worker.log('step_up_complete')
                return self.back_to_solo(worker)
            elif self.rescanned:
                raise RuntimeError('ステップアップバトルに解放状態やクリア状態を確認できないステージがあります。')
            else:
                self.rescanned = self.rescanning = True
            self.fingerprint = None
            self.stalls = 0

        worker.swipe(reverse=self.rescanning, top=470, bottom=650)
        return 2

    def wait_for_frame(self, error):
        self.unread_frames += 1
        if self.unread_frames >= 4:
            raise RuntimeError(error)
        return 2

    def back_to_solo(self, worker):
        arrow = worker.find('←', ymin=.83, ymax=.89, exact=True)
        if arrow:
            worker.tap_text(arrow, 'ステップアップバトル一覧からひとりでへ戻る')
        else:
            worker.tap(.5, .857, 'ステップアップバトル一覧からひとりでへ戻る')
        return 2
