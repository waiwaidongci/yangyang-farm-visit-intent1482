from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError

SHEEP = "sheep-feeding"
CANOPY = "canopy-tour"
SESSIONS = [SHEEP, CANOPY]


class ComparisonTrial(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "trials.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def create(self, trial="weekend", quota=2):
        return self.app.dispatch(
            "create-comparison-trial",
            {"trial": trial, "quota": quota, "sessions": SESSIONS},
        )[0]

    def register(self, family, eligible=None, trial="weekend"):
        return self.app.dispatch(
            "register-trial-family",
            {"trial": trial, "family": family, "eligible": SESSIONS if eligible is None else eligible},
        )[0]

    def card(self, family, trial="weekend"):
        return self.app.dispatch(
            "hand-recommendation-card", {"trial": trial, "family": family},
        )[0]

    def answer(self, family, answer, choice=None, trial="weekend"):
        payload = {"trial": trial, "family": family, "answer": answer}
        if choice is not None:
            payload["choice"] = choice
        return self.app.dispatch("record-trial-response", payload)[0]

    def test_creates_trial_with_two_distinct_sessions(self):
        result = self.create()
        self.assertEqual(result["sessions"], SESSIONS)
        self.assertTrue(result["created"])
        with self.assertRaises(ServiceError) as error:
            self.create()
        self.assertEqual(error.exception.code, "trial_exists")
        for bad in ([SHEEP], [SHEEP, SHEEP], "nope"):
            with self.assertRaises((ServiceError, ValueError)):
                self.app.dispatch("create-comparison-trial",
                                  {"trial": "other", "quota": 1, "sessions": bad})

    def test_pair_shows_opposite_orders_and_balances_arms(self):
        self.create(quota=2)
        for family in ("a", "b", "c", "d"):
            self.register(family)
        cards = [self.card(family) for family in ("a", "b", "c", "d")]
        first, second, third, fourth = cards
        self.assertEqual((first["pair"], first["arm"], first["sessions"]),
                         (1, "forward", SESSIONS))
        self.assertEqual((second["pair"], second["arm"], second["sessions"]),
                         (1, "reverse", list(reversed(SESSIONS))))
        self.assertEqual((third["pair"], third["arm"]), (2, "forward"))
        self.assertEqual((fourth["pair"], fourth["arm"]), (2, "reverse"))
        self.assertTrue(all(card["inserted"] for card in cards))

    def test_family_eligible_for_one_session_cannot_enter_pair(self):
        self.create(quota=1)
        self.register("solo", eligible=[SHEEP])
        with self.assertRaises(ServiceError) as error:
            self.card("solo")
        self.assertEqual(error.exception.status, 422)
        self.assertEqual(error.exception.code, "not_pair_eligible")

    def test_handing_out_card_requires_registration(self):
        self.create(quota=1)
        with self.assertRaises(ServiceError) as error:
            self.card("unknown")
        self.assertEqual(error.exception.code, "family_missing")

    def test_registration_and_card_are_idempotent_natural_keys(self):
        self.create(quota=1)
        first = self.register("a")
        again = self.register("a")
        self.assertTrue(first["registered"])
        self.assertFalse(again["registered"])
        card = self.card("a")
        same_card = self.card("a")
        self.assertTrue(card["inserted"])
        self.assertFalse(same_card["inserted"])
        self.assertEqual({k: v for k, v in same_card.items() if k != "inserted"},
                         {k: v for k, v in card.items() if k != "inserted"})
        with self.assertRaises(ServiceError) as error:
            self.register("a", eligible=[SHEEP])
        self.assertEqual(error.exception.code, "family_changed")

    def test_pair_only_counts_once_both_families_answer(self):
        self.create(quota=1)
        self.register("a")
        self.register("b")
        card_a = self.card("a")
        card_b = self.card("b")
        first = self.answer("a", "bookmark", card_a["sessions"][0])
        self.assertFalse(first["pair_counted"])
        self.assertEqual(first["pair_arms"], ["forward", "reverse"])
        second = self.answer("b", "decline")
        self.assertTrue(second["pair_counted"])
        status = self.app.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(status["pairs_counted"], 1)
        self.assertEqual(status["pairs_waiting"], [])
        self.assertEqual(status["tally"], {SHEEP: 1, CANOPY: 0, "declined": 1})

    def test_retry_does_not_double_count_and_conflicting_answer_fails(self):
        self.create(quota=1)
        self.register("a")
        self.register("b")
        card_a = self.card("a")
        self.card("b")
        self.answer("a", "bookmark", card_a["sessions"][0])
        self.answer("b", "decline")
        retry = self.answer("a", "bookmark", card_a["sessions"][0])
        self.assertFalse(retry["inserted"])
        self.assertTrue(retry["pair_counted"])
        status = self.app.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(status["tally"], {SHEEP: 1, CANOPY: 0, "declined": 1})
        with self.assertRaises(ServiceError) as error:
            self.answer("a", "decline")
        self.assertEqual(error.exception.code, "response_changed")

    def test_late_bookmark_is_checked_against_the_card_originally_shown(self):
        self.create(quota=1)
        self.register("a")
        self.register("b")
        card_a = self.card("a")
        card_b = self.card("b")
        # Reverse family sees canopy first and bookmarks it before the other answers.
        self.answer("b", "bookmark", card_b["sessions"][0])
        # The forward family answers late, bookmarking its second shown session.
        late = self.answer("a", "bookmark", card_a["sessions"][1])
        self.assertTrue(late["pair_counted"])
        status = self.app.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(status["tally"], {SHEEP: 0, CANOPY: 2, "declined": 0})
        with self.assertRaises(ServiceError) as error:
            self.answer("a", "bookmark", "bee-view")
        self.assertEqual(error.exception.code, "choice_not_offered")

    def test_bookmark_requires_a_choice_and_response_requires_card(self):
        self.create(quota=1)
        self.register("a")
        self.card("a")
        with self.assertRaises(ServiceError):
            self.answer("a", "bookmark")
        with self.assertRaises(ServiceError):
            self.answer("a", "maybe")
        with self.assertRaises(ServiceError):
            self.answer("a", "decline", choice=SHEEP)
        with self.assertRaises(ServiceError) as error:
            self.answer("ghost", "decline")
        self.assertEqual(error.exception.code, "assignment_missing")

    def test_readback_shows_which_arm_still_needs_a_family(self):
        self.create(quota=2)
        for family in ("a", "b", "c"):
            self.register(family)
        for family in ("a", "b", "c"):
            self.card(family)
        status = self.app.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(status["arms_needing_family"], ["reverse"])
        by_arm = {arm["arm"]: arm for arm in status["arms"]}
        self.assertEqual(by_arm["forward"]["needed"], 0)
        self.assertEqual(by_arm["reverse"]["needed"], 1)
        # Pair 1 is waiting for answers, pair 2 still lacks its reverse family.
        self.assertEqual(status["pairs_waiting"], [1, 2])
        self.assertEqual(status["pairs_counted"], 0)

    def test_quota_refuses_cards_once_each_arm_is_full(self):
        self.create(quota=1)
        self.register("a")
        self.register("b")
        self.register("c")
        self.card("a")
        self.card("b")
        with self.assertRaises(ServiceError) as error:
            self.card("c")
        self.assertEqual(error.exception.code, "trial_full")

    def test_concurrent_cards_for_same_family_are_identical_and_insert_once(self):
        self.create(quota=4)
        self.register("shared")
        other = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

        def hand(app):
            return app.dispatch("hand-recommendation-card",
                                {"trial": "weekend", "family": "shared"})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            cards = list(pool.map(hand, [self.app, other] * 6))
        core = [{k: c[k] for k in ("pair", "arm", "order", "sessions")} for c in cards]
        self.assertEqual({str(item) for item in core}, {str(core[0])})
        self.assertEqual(sum(c["inserted"] for c in cards), 1)

    def test_concurrent_distinct_families_never_share_a_slot(self):
        self.create(quota=5)
        families = [f"fam{i}" for i in range(8)]
        for family in families:
            self.register(family)
        other = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

        def hand(index_family):
            index, family = index_family
            app = self.app if index % 2 else other
            return app.dispatch("hand-recommendation-card",
                                {"trial": "weekend", "family": family})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            cards = list(pool.map(hand, enumerate(families)))
        slots = [(card["pair"], card["arm"]) for card in cards]
        self.assertEqual(len(slots), len(set(slots)))
        status = self.app.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(sum(arm["assigned"] for arm in status["arms"]), 8)

    def test_state_survives_application_restart(self):
        self.create(quota=1)
        self.register("a")
        card = self.card("a")
        reopened = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        again = reopened.dispatch(
            "hand-recommendation-card", {"trial": "weekend", "family": "a"},
        )[0]
        self.assertFalse(again["inserted"])
        self.assertEqual(again["pair"], card["pair"])
        status = reopened.dispatch("read-trial-status", {"trial": "weekend"})[0]
        self.assertEqual(status["sessions"], SESSIONS)


if __name__ == "__main__":
    unittest.main()
