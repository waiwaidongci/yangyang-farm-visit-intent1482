"""Paired A/B trials comparing two farm activities.

Two front desks run the same comparison. Every matched pair contains two
families that can both attend the same two sessions; one desk sees the
recommendations in ``forward`` order and the other in ``reverse`` order. A pair
only contributes a vote once *both* families have answered (bookmarked one
session or declined). Assignment and intake run inside the application write
transaction, so concurrent desks handing the same family out receive the same
sessions in the same order, and retried answers never count twice.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from .revisions import identifier, number


def _loads(raw):
    return json.loads(raw.decode("utf-8"))

ARMS = ("forward", "reverse")
ANSWERS = ("bookmark", "decline")
# A comparison always presents exactly two activities, one family per arm.
PAIR_SIZE = 2


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS ab_trial (
            trial TEXT PRIMARY KEY,
            quota INTEGER NOT NULL,
            sessions TEXT NOT NULL,
            created INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS ab_family (
            trial TEXT NOT NULL,
            family TEXT NOT NULL,
            eligible TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            PRIMARY KEY(trial, family),
            FOREIGN KEY(trial) REFERENCES ab_trial(trial)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS ab_assignment (
            trial TEXT NOT NULL,
            pair_no INTEGER NOT NULL,
            arm TEXT NOT NULL,
            family TEXT NOT NULL,
            sessions TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            PRIMARY KEY(trial, family),
            UNIQUE(trial, pair_no, arm),
            FOREIGN KEY(trial) REFERENCES ab_trial(trial)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS ab_response (
            trial TEXT NOT NULL,
            family TEXT NOT NULL,
            answer TEXT NOT NULL,
            choice TEXT,
            fingerprint TEXT NOT NULL,
            PRIMARY KEY(trial, family),
            FOREIGN KEY(trial, family) REFERENCES ab_assignment(trial, family)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS ab_assignment_scan
        ON ab_assignment(trial, pair_no, arm)
    """)


def _session_list(value):
    if not isinstance(value, list) or len(value) != PAIR_SIZE:
        raise ValueError("A comparison presents exactly two sessions")
    sessions = []
    for item in value:
        sessions.append(identifier(item))
    if len(set(sessions)) != PAIR_SIZE:
        raise ValueError("The two compared sessions must be distinct")
    return sessions


def _eligible(value, sessions):
    if not isinstance(value, list) or not value:
        raise ValueError("Provide the sessions this family can attend")
    eligible = []
    for item in value:
        name = identifier(item)
        if name not in sessions:
            raise ValueError(f"Session {name} is not part of this trial")
        if name not in eligible:
            eligible.append(name)
    return eligible


def create_trial(db, data):
    trial = identifier(data["trial"])
    quota = number(data["quota"], 1, 100000)
    sessions = _session_list(data["sessions"])
    if db.execute("SELECT 1 FROM ab_trial WHERE trial=?", (trial,)).fetchone():
        raise ServiceError(409, "trial_exists", "A trial with this identifier already exists")
    db.execute("INSERT INTO ab_trial VALUES (?,?,?,?)",
               (trial, quota, encode(sessions), number(data.get("time", 0))))
    return {"trial": trial, "quota": quota, "sessions": sessions, "created": True}


def _load_trial(db, trial):
    row = db.execute("SELECT * FROM ab_trial WHERE trial=?", (trial,)).fetchone()
    if row is None:
        raise ServiceError(404, "trial_missing", "No trial has this identifier")
    return {"trial": row["trial"], "quota": row["quota"],
            "sessions": _loads(row["sessions"].encode())}


def register_family(db, data):
    trial = identifier(data["trial"])
    family = identifier(data["family"])
    info = _load_trial(db, trial)
    eligible = _eligible(data["eligible"], info["sessions"])
    digest = payload_hash({"eligible": eligible})
    existing = db.execute(
        "SELECT fingerprint FROM ab_family WHERE trial=? AND family=?", (trial, family),
    ).fetchone()
    if existing:
        if existing["fingerprint"] != digest:
            raise ServiceError(409, "family_changed",
                               "Family is already registered with different eligibility")
        return {"trial": trial, "family": family, "eligible": eligible, "registered": False}
    db.execute("INSERT INTO ab_family VALUES (?,?,?,?)",
               (trial, family, encode(eligible), digest))
    return {"trial": trial, "family": family, "eligible": eligible, "registered": True}


def _arm_order(sessions, arm):
    return list(sessions if arm == "forward" else reversed(sessions))


def assign_family(db, data):
    """Hand a family its recommendation card, opening or filling a pair.

    Deterministic under concurrency: the caller already holds the write
    transaction, so a family always receives the same pair, arm and ordering.
    The two arms of one pair show opposite orders of the same two sessions.
    """
    trial = identifier(data["trial"])
    family = identifier(data["family"])
    info = _load_trial(db, trial)
    sessions = info["sessions"]

    already = db.execute(
        "SELECT pair_no,arm,sessions FROM ab_assignment WHERE trial=? AND family=?",
        (trial, family),
    ).fetchone()
    if already:
        shown = _loads(already["sessions"].encode())
        return _assignment_result(trial, family, already["pair_no"], already["arm"], shown, False)

    family_row = db.execute(
        "SELECT eligible FROM ab_family WHERE trial=? AND family=?", (trial, family),
    ).fetchone()
    if family_row is None:
        raise ServiceError(404, "family_missing", "Register the family before handing out a card")
    eligible = _loads(family_row["eligible"].encode())
    # Only families able to attend *both* sessions enter the paired comparison.
    if set(eligible) != set(sessions):
        raise ServiceError(422, "not_pair_eligible",
                           "Paired comparison needs families eligible for both sessions")

    pair_no, arm = _next_slot(db, trial, info["quota"])
    shown = _arm_order(sessions, arm)
    digest = payload_hash({"pair": pair_no, "arm": arm, "sessions": shown})
    db.execute(
        "INSERT INTO ab_assignment VALUES (?,?,?,?,?,?)",
        (trial, pair_no, arm, family, encode(shown), digest),
    )
    return _assignment_result(trial, family, pair_no, arm, shown, True)


def _next_slot(db, trial, quota):
    """Find the open (pair, arm) slot, or open the next pair.

    Pairs fill in order; each pair holds one forward and one reverse card. The
    trial holds ``quota`` pairs, i.e. ``quota`` cards per arm.
    """
    row = db.execute(
        "SELECT pair_no, arm FROM ab_assignment WHERE trial=? ORDER BY pair_no, arm",
        (trial,),
    ).fetchall()
    occupied = {(item["pair_no"], item["arm"]) for item in row}
    for pair_no in range(1, quota + 1):
        for arm in ARMS:
            if (pair_no, arm) not in occupied:
                return pair_no, arm
    raise ServiceError(409, "trial_full", "Every arm has handed out its quota of cards")


def _assignment_result(trial, family, pair_no, arm, shown, inserted):
    return {"trial": trial, "family": family, "pair": pair_no, "arm": arm,
            "order": arm, "sessions": shown, "inserted": inserted}


def record_response(db, data):
    trial = identifier(data["trial"])
    family = identifier(data["family"])
    answer = data["answer"]
    if answer not in ANSWERS:
        raise ValueError("answer must be bookmark or decline")
    card = db.execute(
        "SELECT pair_no,arm,sessions FROM ab_assignment WHERE trial=? AND family=?",
        (trial, family),
    ).fetchone()
    if card is None:
        raise ServiceError(404, "assignment_missing",
                           "Family has no recommendation card for this trial")
    shown = _loads(card["sessions"].encode())
    choice = None
    if answer == "bookmark":
        if "choice" not in data:
            raise ValueError("A bookmark answer must name the chosen session")
        choice = identifier(data["choice"])
        if choice not in shown:
            raise ServiceError(422, "choice_not_offered",
                               "Bookmark must name one of the sessions this family was shown")
    elif "choice" in data and data["choice"] is not None:
        raise ValueError("A decline answer must not name a chosen session")
    digest = payload_hash({"answer": answer, "choice": choice})
    existing = db.execute(
        "SELECT answer,choice,fingerprint FROM ab_response WHERE trial=? AND family=?",
        (trial, family),
    ).fetchone()
    if existing:
        if existing["fingerprint"] != digest:
            raise ServiceError(409, "response_changed",
                               "Family already answered differently for this trial")
        return _response_result(db, trial, family, card["pair_no"], card["arm"],
                                existing["answer"], existing["choice"], False)
    db.execute("INSERT INTO ab_response VALUES (?,?,?,?,?)",
               (trial, family, answer, choice, digest))
    return _response_result(db, trial, family, card["pair_no"], card["arm"],
                            answer, choice, True)


def _pair_state(db, trial, pair_no):
    rows = db.execute(
        """SELECT a.arm,a.family,r.answer,r.choice FROM ab_assignment a
           LEFT JOIN ab_response r
             ON r.trial=a.trial AND r.family=a.family
           WHERE a.trial=? AND a.pair_no=? ORDER BY a.arm""",
        (trial, pair_no),
    ).fetchall()
    arms = {row["arm"] for row in rows}
    complete = len(rows) == PAIR_SIZE and all(row["answer"] is not None for row in rows)
    return rows, complete, arms


def _response_result(db, trial, family, pair_no, arm, answer, choice, inserted):
    rows, counted, arms = _pair_state(db, trial, pair_no)
    return {"trial": trial, "family": family, "pair": pair_no, "arm": arm,
            "answer": answer, "choice": choice, "inserted": inserted,
            "pair_arms": sorted(arms), "pair_counted": counted}


def trial_status(db, data):
    trial = identifier(data["trial"])
    info = _load_trial(db, trial)
    quota = info["quota"]
    arms = []
    for arm in ARMS:
        assigned = db.execute(
            "SELECT count(*) FROM ab_assignment WHERE trial=? AND arm=?", (trial, arm),
        ).fetchone()[0]
        answered = db.execute(
            """SELECT count(*) FROM ab_assignment a JOIN ab_response r
                 ON r.trial=a.trial AND r.family=a.family
                 WHERE a.trial=? AND a.arm=?""", (trial, arm),
        ).fetchone()[0]
        arms.append({"arm": arm, "quota": quota, "assigned": assigned, "answered": answered,
                     "needed": max(0, quota - assigned)})
    pair_numbers = [row["pair_no"] for row in db.execute(
        "SELECT DISTINCT pair_no FROM ab_assignment WHERE trial=? ORDER BY pair_no", (trial,),
    ).fetchall()]
    waiting_pairs = []
    counted_pairs = 0
    for pair_no in pair_numbers:
        _, complete, _ = _pair_state(db, trial, pair_no)
        if complete:
            counted_pairs += 1
        else:
            waiting_pairs.append(pair_no)
    return {"trial": trial, "sessions": info["sessions"], "quota_per_arm": quota,
            "arms": arms, "pairs_total": len(pair_numbers), "pairs_counted": counted_pairs,
            "pairs_waiting": waiting_pairs, "tally": _tally(db, trial, info),
            "arms_needing_family": [a["arm"] for a in arms if a["needed"] > 0]}


def _tally(db, trial, info):
    """Count only fully answered pairs; bookmarks cast a session vote,
    declines contribute a decline count but no session vote."""
    pair_numbers = [row["pair_no"] for row in db.execute(
        "SELECT DISTINCT pair_no FROM ab_assignment WHERE trial=? ORDER BY pair_no", (trial,),
    ).fetchall()]
    votes = {}
    declined = 0
    for pair_no in pair_numbers:
        members, complete, _ = _pair_state(db, trial, pair_no)
        if not complete:
            continue
        for member in members:
            if member["answer"] == "bookmark":
                votes[member["choice"]] = votes.get(member["choice"], 0) + 1
            else:
                declined += 1
    return {session: votes.get(session, 0) for session in info["sessions"]} | {
        "declined": declined}
