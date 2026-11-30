"""The pick model's own mistakes on a long list, caught before they reach a reply. Each raw answer below is one the live
model really gave on a 203-item prospectus list (scripts/pick_raw_test.py)."""

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import knowledge_pick as kp  # noqa: E402

NAMES = ["Arts (B.A.)", "Commerce (B.Com.)", "Science (B.Sc.)", "Bachelor of Computer Application (BCA)",
         "Business Administration (BBA)", "Library and Information Science (BLIS)"]
NAMES += [f"Course {n}" for n in range(7, 34)]
NAMES += ["Business Administration (MBA)", "B.Ed. (Special Education) (ODL)", "Hindi (M.A.)"]
BANK = [{"question": "What is the eligibility for MBA?", "answer": "Graduation"},
        {"question": "Is Aadhaar mandatory for admission?", "answer": "Yes"}]
MENU = kp._menu([{"name": n, "price": "1000/-"} for n in NAMES], BANK, [])


def _names(found):
    return [r["name"] for r in found["rows"]] + [a["question"] for a in found["answers"]]


def test_the_written_name_wins_over_a_wrong_number():
    found = kp._read("LANGUAGE: Hindi\n\n1: Bachelor of Computer Application (BCA)", MENU, "BCA ki fees kitni hai?")
    assert _names(found) == ["Bachelor of Computer Application (BCA)"]
    found = kp._read("LANGUAGE: Hindi\n4: Bachelor of Computer Application (BCA) / 6: Li", MENU, "")
    assert _names(found) == ["Bachelor of Computer Application (BCA)", "Library and Information Science (BLIS)"]


def test_a_name_that_matches_nothing_is_not_trusted():
    assert kp._read("LANGUAGE: English\n3: Gorakhpur study centre", MENU, "study centre kaha hai") is None


def test_counting_the_list_from_one_is_not_a_pick():
    raw = "LANGUAGE: Hindi\n\n1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15"
    assert kp._read(raw, MENU, "admission ki last date kya hai") is None
    assert kp._read("LANGUAGE: Hindi\n\n24, " + raw.split("\n\n")[1], MENU, "last date") is None
    # A real run elsewhere in the list (the diploma courses) still counts.
    assert len(_names(kp._read("LANGUAGE: Hindi\n\n7, 8, 9, 10, 11", MENU, "diploma courses kaun se hai"))) == 5


def test_a_short_name_they_typed_must_be_among_the_picks():
    assert kp._read("LANGUAGE: English\n\n1", MENU, "MBA admission fee?") is None  # B.A. for an MBA question
    assert kp._read("LANGUAGE: English\n\n4", MENU, "MBA admission fee?") is None  # BCA for it
    assert _names(kp._read("LANGUAGE: English\n\n34", MENU, "MBA admission fee?")) == ["Business Administration (MBA)"]
    assert _names(kp._read("LANGUAGE: English\n\n37", MENU, "eligibility for MBA")) == ["What is the eligibility for MBA?"]
    assert _names(kp._read("LANGUAGE: Hindi\n\n35", MENU, "B.Ed ki fees")) == ["B.Ed. (Special Education) (ODL)"]
    assert _names(kp._read("LANGUAGE: Hindi\n\n36", MENU, "M.A. Hindi kitne saal ka hai")) == ["Hindi (M.A.)"]


def test_words_that_are_not_short_names_do_not_block_a_pick():
    # "Special" and "Education" sit in brackets but are ordinary words, not a course's short name.
    assert _names(kp._read("LANGUAGE: English\n\n38", MENU, "special documents for admission?")) == [
        "Is Aadhaar mandatory for admission?"
    ]
    assert _names(kp._read("LANGUAGE: Hindi\n\n4", MENU, "iski fees kitni hai")) == [
        "Bachelor of Computer Application (BCA)"
    ]


def test_the_form_label_before_missing_is_read():
    found = kp._read("LANGUAGE: Hindi\nNumbers: MISSING: Gorakhpur study centre address", MENU, "")
    assert found["missing"] == "Gorakhpur study centre address"


def test_a_run_counted_from_anywhere_is_not_a_pick():
    assert kp._read("LANGUAGE: Hindi\n\n5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16", MENU, "documents?") is None
    assert kp._read("LANGUAGE: Hindi\n\n7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19,", MENU, "study centre") is None
    assert len(_names(kp._read("LANGUAGE: Hindi\n\n7, 8, 9, 10, 11, 12, 13, 20, 21", MENU, "diploma"))) == 5


def test_names_copied_with_the_list_line_or_cut_short_still_match():
    raw = "LANGUAGE: Hindi\n4: Bachelor of Computer Application (BCA) (price on file), 37: What is the eligibility fo"
    assert _names(kp._read(raw, MENU, "")) == ["Bachelor of Computer Application (BCA)", "What is the eligibility for MBA?"]


def test_the_answer_form_asks_for_names():
    assert "its number, a colon and its name" in kp.ASK


# ---- a named course keeps out its neighbours (scripts/pick_score.py found BBA picked with BCA) ----------------------

def _named_menu():
    rows = [
        {"name": "Bachelor of Computer Application (BCA)", "price": "Rs 1"},
        {"name": "Business Administration (BBA)", "price": "Rs 2"},
        {"name": "Science (B.Sc.)", "price": "Rs 3"},
        {"name": "B.Ed. (ODL)", "price": "Rs 4"},
        {"name": "Yoga [DYO]", "price": "Rs 5"},
    ]
    bank = [{"question": "What is the eligibility for B.Sc.?", "answer": "12th"},
            {"question": "How to pay fees?", "answer": "Online"}]
    return kp._menu(rows, bank, [])


def _names(found):
    return [kp._label((g, x)) for g in ("rows", "answers", "products") for x in found[g]]


def test_a_neighbouring_course_is_dropped():
    found = kp._read("1: Bachelor of Computer Application (BCA), 2: Business Administration (BBA)", _named_menu(),
                     "BBA kitne saal ka course hai")
    assert _names(found) == ["Business Administration (BBA)"]


def test_a_saved_answer_about_the_named_course_stays_and_another_course_goes():
    found = kp._read("4: B.Ed. (ODL), 6: What is the eligibility for B.Sc.?", _named_menu(), "bsc me admission ke liye kya chahiye")
    assert _names(found) == ["What is the eligibility for B.Sc.?"]


def test_picks_naming_no_course_stay():
    found = kp._read("2: Business Administration (BBA), 7: How to pay fees?", _named_menu(), "BBA ki fees kaise bhare")
    assert _names(found) == ["Business Administration (BBA)", "How to pay fees?"]


def test_two_named_courses_are_both_kept():
    found = kp._read("1: Bachelor of Computer Application (BCA), 2: Business Administration (BBA)", _named_menu(),
                     "BCA aur BBA me kya fark hai")
    assert len(_names(found)) == 2


def test_nothing_named_drops_nothing():
    found = kp._read("1: Bachelor of Computer Application (BCA), 2: Business Administration (BBA)", _named_menu(),
                     "computer wala course aur management wala")
    assert len(_names(found)) == 2


def test_the_prompt_keeps_all_and_none_for_what_they_mean():
    assert "Never for a rule, a way of paying, or anything about their own admission, fee or result." in kp.ASK
    assert '"did my fee go through" is not asking what the fee is' in kp.ASK
