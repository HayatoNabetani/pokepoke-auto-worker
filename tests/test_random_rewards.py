import unittest

from PIL import Image, ImageDraw

from random_rewards import random_battle_cards


def row(text, x, y):
    return {'text': text, 'x': x, 'y': y}


def beginner_rows(counter):
    return [row('ランダムバトル（C1）', .5, .116),
            row('ランダムバトル（初級）', .582, .450),
            row(counter, .530, .520)]


class RandomRewardRecognitionTests(unittest.TestCase):
    def test_reads_each_counter_and_keeps_clipped_card_unknown(self):
        rows = beginner_rows('P o/1') + [
            row('ランダムバトル（中級）', .582, .621),
            row('１ / ２', .536, .690),
            row('ランダムバトル（上級）', .582, .791),
            row('4/4', .536, .91),
        ]
        self.assertEqual([(card.difficulty, card.point_rewards) for card in random_battle_cards(rows)],
                         [('初級', (0, 1)), ('中級', (1, 2)), ('上級', None)])

    def test_truncated_expert_title(self):
        rows = [row('ランダムバトル（エキス・・・', .649, .701),
                row('P 1/5', .502, .770)]
        card, = random_battle_cards(rows)
        self.assertEqual(card.difficulty, 'エキスパート')
        self.assertEqual(card.point_rewards, (1, 5))

    def test_completed_points_still_require_the_first_win_reward(self):
        screen = Image.new('RGB', (402, 874), (238, 246, 249))
        card, = random_battle_cards(beginner_rows('1/1'), screen)
        self.assertIsNone(card.rewards_complete)

        draw = ImageDraw.Draw(screen)
        draw.ellipse((347, 441, 369, 454), fill=(255, 213, 69))
        draw.ellipse((347, 455, 369, 468), fill=(160, 90, 245))
        card, = random_battle_cards(beginner_rows('1/1'), screen)
        self.assertIs(card.first_reward_received, False)
        self.assertIs(card.rewards_complete, False)

    def test_received_first_reward_does_not_complete_pending_points(self):
        screen = Image.new('RGB', (402, 874), (238, 246, 249))
        draw = ImageDraw.Draw(screen)
        draw.line([(322, 447), (342, 465), (372, 436)], width=9, fill=(226, 233, 244))
        pending, = random_battle_cards(beginner_rows('0/1'), screen)
        complete, = random_battle_cards(beginner_rows('1/1'), screen)
        self.assertIs(pending.first_reward_received, True)
        self.assertIs(pending.rewards_complete, False)
        self.assertIs(complete.rewards_complete, True)
