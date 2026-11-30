"""設問の変更案（update_question）のAPI契約の検証（モック・DBなし）。

見るのはHTTPの入力と出力と、拒否・承認前・Noで一覧・ルール・案件が変わらないこと。
フィクスチャは、廃止案のテスト（test_question_retirement）と共通。
  docker compose run --rm --no-deps --build backend \\
    python -m unittest discover -s tests -t .
架空の設問A13は、どの判定ルールも参照しない。A09は、架空のルールR01が参照する。値はすべて架空。
"""

import unittest

from app.domain import InvalidProposal
from app.question_proposer import MockQuestionProposer
from app.question_store import InMemoryQuestionStore, initial_questions
from app.question_validation import (
    MAX_TEXT_LENGTH,
    DemoQuestion,
    ValidatedUpdate,
    validate_model_output,
)
from app.template_memory import InMemoryProposalTemplates
from tests.test_intake import _Server, send
from tests.test_question_retirement import (
    A13_TEXT,
    RetirementStore,
    RetirementTestCase,
    make_app,
)

CHANGE_A13 = "Change question A13 to English"
CHANGE_A09 = "A09を英語の設問に変更して"
A13_ENGLISH = "Was an API key revoked during the target period?"
A09_ENGLISH = "Was an API key newly issued during the target period?"


class TestUpdateProposal(RetirementTestCase):
    def test_unreferenced_question_gives_text_diff_and_changes_nothing(self) -> None:
        before = self.snapshot()
        status, body = self.propose(CHANGE_A13)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["kind"], "update")
        self.assertEqual(
            body["updated"],
            {"id": "A13", "before_text": A13_TEXT, "after_text": A13_ENGLISH},
        )
        self.assertEqual(body["references"], [])
        self.assertEqual(body["cascade"], [])
        # Before／Afterは、設問文だけが違い、IDと件数は同じ。
        self.assertEqual(len(body["before"]), len(body["after"]))
        changed = [
            (b["id"], a["id"])
            for b, a in zip(body["before"], body["after"], strict=True)
            if b != a
        ]
        self.assertEqual(changed, [("A13", "A13")])
        self.assertEqual(self.snapshot(), before)  # 承認前は何も変わらない

    def test_referenced_question_lists_rules_and_cases_but_is_not_blocked(
        self,
    ) -> None:
        self.cases.cases[self.unjudged]["answers"]["A09"] = "yes"
        self.cases.cases[self.judged]["answers"]["A09"] = "no"
        status, body = self.propose(CHANGE_A09)
        self.assertEqual(status, 201, body)
        self.assertEqual(
            body["references"],
            [{"rule_id": "R01", "revision": 1, "result_code": "caution"}],
        )
        self.assertNotIn("can_retire", body)
        # A09は、受付時のコピーで全案件が持つ（A13を持たない案件も含む）。
        self.assertEqual(
            {c["case_id"] for c in body["impact"]["unjudged"]},
            {self.unjudged, self.no_a13},
        )
        judged = body["impact"]["judged"]
        self.assertEqual([c["case_id"] for c in judged], [self.judged])
        self.assertEqual(judged[0]["result_code"], "no_issue")

    def test_unreferenced_question_still_lists_cases_that_hold_it(self) -> None:
        _, body = self.propose(CHANGE_A13)
        self.assertEqual(
            [c["case_id"] for c in body["impact"]["unjudged"]], [self.unjudged]
        )
        self.assertEqual(
            [c["case_id"] for c in body["impact"]["judged"]], [self.judged]
        )

    def test_unknown_or_deactivated_or_missing_target_is_rejected_422(
        self,
    ) -> None:
        # A13を廃止してから、変更を依頼する。
        _, retire = self.propose("Deactivate question A13")
        self.decide(retire["proposal_id"], "yes")
        before = self.snapshot()
        for prompt in (
            CHANGE_A13,  # 廃止済み
            "Change question A99 to English",  # 存在しない
            "Change the questions",  # 対象なし
        ):
            status, _ = self.propose(prompt)
            self.assertEqual(status, 422, prompt)
        self.assertEqual(self.snapshot(), before)


class _Scripted:
    """決めた生の出力を返す、AIの代わり（モックでは作れない不正な出力の確認用）。"""

    def __init__(self, raw: object) -> None:
        self.raw = raw

    def generate(self, prompt: str, current: object) -> object:
        return self.raw


class TestUpdateRejectionOverHttp(RetirementTestCase):
    def test_every_invalid_output_is_422_with_a_reason_and_changes_nothing(
        self,
    ) -> None:
        a04 = next(q for q in initial_questions() if q.id == "A04")
        cases = [
            ("empty", {"question_id": "A13", "text": "  "}, "empty"),
            (
                "too long",
                {"question_id": "A13", "text": "a" * (MAX_TEXT_LENGTH + 1)},
                "too long",
            ),
            ("control", {"question_id": "A13", "text": "a\nb"}, "control characters"),
            ("duplicate", {"question_id": "A13", "text": a04.text}, "duplicate"),
            ("same", {"question_id": "A13", "text": A13_TEXT}, "same as"),
            ("unknown", {"question_id": "A99", "text": "New?"}, "does not exist"),
        ]
        for name, fields, reason in cases:
            self.app.state.question_proposer = _Scripted(
                {"operation": "update_question", **fields}
            )
            before = self.snapshot()
            status, body = self.propose("Change question A13")
            self.assertEqual(status, 422, name)
            self.assertIn(reason, body["detail"], name)
            self.assertEqual(self.snapshot(), before, name)


class TestUpdateDecision(RetirementTestCase):
    def test_yes_changes_only_the_text_and_keeps_id_order_and_retired_flags(
        self,
    ) -> None:
        # 廃止済みのA12があっても、そのまま残る。
        _, retire = self.propose("Deactivate question A12")
        self.decide(retire["proposal_id"], "yes")
        before = self.get_list()
        _, proposal = self.propose(CHANGE_A13)
        status, result = self.decide(proposal["proposal_id"], "yes")
        self.assertEqual(status, 200, result)
        self.assertTrue(result["applied"])
        self.assertEqual(result["revision"], before["revision"] + 1)
        expected = [
            {**q, "text": A13_ENGLISH} if q["id"] == "A13" else q
            for q in before["questions"]
        ]
        self.assertEqual(result["questions"], expected)
        self.assertEqual(self.get_list()["questions"], expected)

    def test_yes_on_a_referenced_question_is_applied_and_rules_stay_unchanged(
        self,
    ) -> None:
        rules_before = [dict(r) for r in self.cases.rule_rows]
        _, proposal = self.propose(CHANGE_A09)
        status, result = self.decide(proposal["proposal_id"], "yes")
        self.assertEqual(status, 200, result)
        self.assertTrue(result["applied"])
        a09 = next(q for q in result["questions"] if q["id"] == "A09")
        self.assertEqual(a09["text"], A09_ENGLISH)
        self.assertEqual([dict(r) for r in self.cases.rule_rows], rules_before)

    def test_yes_keeps_the_saved_case_text_and_answers_and_results(self) -> None:
        cases_before = {
            case_id: self.get_case(case_id)
            for case_id in (self.unjudged, self.judged)
        }
        _, proposal = self.propose(CHANGE_A13)
        self.decide(proposal["proposal_id"], "yes")
        for case_id, saved in cases_before.items():
            self.assertEqual(self.get_case(case_id), saved)
        # 案件に保存済みの設問文は、変更前のまま。
        self.assertEqual(
            self.q(self.get_case(self.unjudged), "A13")["prompt"], A13_TEXT
        )

    def test_no_keeps_everything_and_the_proposal_cannot_be_reused(self) -> None:
        before = self.snapshot()
        _, proposal = self.propose(CHANGE_A13)
        status, result = self.decide(proposal["proposal_id"], "no")
        self.assertEqual(status, 200, result)
        self.assertFalse(result["applied"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.decide(proposal["proposal_id"], "yes")[0], 404)

    def test_proposal_is_single_use_after_yes(self) -> None:
        _, proposal = self.propose(CHANGE_A13)
        self.assertEqual(self.decide(proposal["proposal_id"], "yes")[0], 200)
        self.assertEqual(self.decide(proposal["proposal_id"], "yes")[0], 404)

    def test_stale_base_revision_is_refused_409_and_nothing_changes(self) -> None:
        _, proposal = self.propose(CHANGE_A13)
        # 別の提案が先に反映され、基準の版が変わる。
        _, other = self.propose("Change question A09 to English")
        self.assertEqual(self.decide(other["proposal_id"], "yes")[0], 200)
        before = self.snapshot()
        status, _ = self.decide(proposal["proposal_id"], "yes")
        self.assertEqual(status, 409)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.decide(proposal["proposal_id"], "yes")[0], 404)


class TestUpdateReuse(unittest.TestCase):
    def test_applied_update_is_registered_as_a_template_and_reproposed_without_ai(
        self,
    ) -> None:
        templates = InMemoryProposalTemplates(initial=False)
        store = InMemoryQuestionStore(templates)
        application = make_app(RetirementStore(), store)
        application.state.proposal_reuse = templates
        path = "/api/admin/question-proposals"
        with _Server(application) as server:
            status, first = send("POST", server.base_url + path, {"prompt": CHANGE_A09})
            self.assertEqual(status, 201, first)
            self.assertEqual(first["source"]["kind"], "mock")
            decided = send(
                "POST",
                f"{server.base_url}{path}/{first['proposal_id']}/decision",
                {"decision": "yes"},
            )
            self.assertEqual(decided[0], 200, decided)
        self.assertEqual(
            templates.lookup("question", CHANGE_A09),
            {
                "operation": "update_question",
                "question_id": "A09",
                "text": A09_ENGLISH,
            },
        )

        # 定型文は、AIを呼ばずに提案になる。反映済みのA09の定型文は、現在と同じ
        # 文言として拒否される。別の設問への定型文は、そのまま変更案になる。
        templates.save(
            "question",
            "A03 English",
            {
                "operation": "update_question",
                "question_id": "A03",
                "text": "Was the registered email address changed?",
            },
        )

        class NoCall:
            def generate(self, prompt, current):
                raise AssertionError("定型文のときは、AIを呼ばない")

        application.state.question_proposer = NoCall()
        with _Server(application) as server:
            status, body = send(
                "POST", server.base_url + path, {"prompt": "A03 English"}
            )
            self.assertEqual(status, 201, body)
            self.assertEqual(body["source"], {"kind": "template"})
            self.assertEqual(body["kind"], "update")
            status, body = send("POST", server.base_url + path, {"prompt": CHANGE_A09})
            self.assertEqual(status, 422)
            self.assertIn("same as question A09", body["detail"])


class TestUpdateValidation(unittest.TestCase):
    CURRENT = initial_questions()

    def update(self, **overrides: object) -> dict:
        raw = {"operation": "update_question", "question_id": "A03", "text": "New?"}
        return {**raw, **overrides}

    def validate(self, raw: object, current=CURRENT):
        return validate_model_output(raw, current, 7)

    def test_valid_update_replaces_only_the_text_of_the_target(self) -> None:
        proposal = self.validate(self.update(text="  New question?  "))
        self.assertIsInstance(proposal, ValidatedUpdate)
        self.assertEqual(proposal.new_text, "New question?")  # 前後の空白は除く
        self.assertEqual(proposal.base_revision, 7)
        after = proposal.after
        self.assertEqual(len(after), len(self.CURRENT))
        for old, new in zip(self.CURRENT, after, strict=True):
            if old.id == "A03":
                self.assertEqual(new, DemoQuestion("A03", "New question?"))
            else:
                self.assertEqual(new, old)

    def test_invalid_updates_are_rejected_with_a_reason(self) -> None:
        a03 = next(q for q in self.CURRENT if q.id == "A03")
        a04 = next(q for q in self.CURRENT if q.id == "A04")
        retired = tuple(
            DemoQuestion(q.id, q.text, True) if q.id == "A03" else q
            for q in self.CURRENT
        )
        cases = [
            ("missing text", {"operation": "update_question", "question_id": "A03"}),
            ("extra field", self.update(id="A03")),
            ("bad id format", self.update(question_id="a03")),
            ("id not a string", self.update(question_id=3)),
            ("unknown id", self.update(question_id="A99")),
            ("empty text", self.update(text="   ")),
            ("text not a string", self.update(text=None)),
            ("too long", self.update(text="a" * (MAX_TEXT_LENGTH + 1))),
            ("control character", self.update(text="a\nb")),
            ("same as the current text", self.update(text=a03.text)),
            ("same as the current text, padded", self.update(text=f" {a03.text} ")),
            ("duplicate of another question", self.update(text=a04.text)),
        ]
        for name, raw in cases:
            with self.assertRaises(InvalidProposal, msg=name):
                self.validate(raw)
        with self.assertRaises(InvalidProposal):
            self.validate(self.update(), retired)  # 廃止済み

    def test_text_at_the_length_limit_is_accepted(self) -> None:
        proposal = self.validate(self.update(text="a" * MAX_TEXT_LENGTH))
        self.assertEqual(len(proposal.new_text), MAX_TEXT_LENGTH)


class TestMockUpdate(unittest.TestCase):
    def test_mock_returns_the_english_half_of_a_bilingual_question(self) -> None:
        current = initial_questions()
        mock = MockQuestionProposer()
        a03 = next(q for q in current if q.id == "A03")
        a09 = next(q for q in current if q.id == "A09")
        for prompt, target in (
            (CHANGE_A09, a09),
            ("update A03", a03),
            ("A03を変更して", a03),
        ):
            out = mock.generate(prompt, current)
            self.assertEqual(out["operation"], "update_question", prompt)
            self.assertEqual(out["question_id"], target.id, prompt)
            self.assertEqual(out["text"], target.text.split(" / ")[0], prompt)

    def test_mock_returns_no_operation_without_a_changeable_target(self) -> None:
        mock = MockQuestionProposer()
        english_only = (DemoQuestion("A01", "Only English?"),)
        for prompt, current in (
            ("Change the questions", initial_questions()),  # IDなし
            ("Change question A99", initial_questions()),  # 存在しない
            ("Change question A01", english_only),  # 併記でない
        ):
            self.assertEqual(mock.generate(prompt, current)["operation"], "none")


if __name__ == "__main__":
    unittest.main()
