"""共有サンプル作成のHTTP契約をDBなしで検証する。案件・値はすべて架空。

新しい操作で1件ずつ作ることと、同じ操作の再送で増えないことだけを確認する。
保存先はメモリ上のテスト用実装。SQL・制約は tests/test_db_store.py で確認する。
"""

import os
import unittest
import urllib.error
import urllib.request
import uuid
from unittest import mock

from fastapi import FastAPI

from app import sample_cases
from app.domain import OPERATOR_ID, StoreBusy
from tests.test_api_contract import ContractStore
from tests.test_intake import _Server, make_app, send


def case_id_of(key: str) -> str:
    """操作IDの先頭8桁から決まる案件ID（承認した方式A）。"""
    return "CASE-" + key[:8].upper()


def op_key(number: int) -> str:
    """number から決まる、小文字のUUID（決まった入力）。"""
    return str(uuid.UUID(int=(number << 96) | number))


class SampleStore(ContractStore):
    """案件IDの重複を主キーの重複として扱う、HTTP契約用のメモリ保存先。

    操作IDの対応表は持たない。同じ案件IDが既にあれば作らない。
    """

    def __init__(self) -> None:
        super().__init__()
        self.failures: list[Exception] = []  # 呼ばれた順に投げる例外（検証用）

    def create_sample_case(self, sample: dict) -> bool:
        if self.failures:
            raise self.failures.pop(0)  # 保存に失敗した操作は、何も残さない
        case_id = sample["case_id"]
        if case_id in self.cases:
            return False
        answer = sample["a09_answer"]
        result = None
        if sample["result_code"] is not None:
            result = {
                "result_code": sample["result_code"],
                "adopted_rule": None,
                "recorded_by": OPERATOR_ID,
            }
        self.cases[case_id] = {
            "summary": sample["summary"],
            "user": sample["user"],
            "inquiry": sample["inquiry"],
            "answers": {"A09": answer or "pending"},
            "automated_answers": {} if answer is None else {"A09": answer},
            "result": result,
        }
        return True


def make_sample_app(store, mock_calls: list[str]) -> FastAPI:
    application = make_app(store, mock_calls)
    application.include_router(sample_cases.router)
    return application


class SampleCasesContract(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_calls: list[str] = []
        self.store = SampleStore()
        self.server = _Server(make_sample_app(self.store, self.mock_calls)).__enter__()
        self.addCleanup(self.server.__exit__)
        env = mock.patch.dict(os.environ, {"MOCK_BASE_URL": self.server.base_url})
        env.start()
        self.addCleanup(env.stop)

    def create(self, key: str):
        return send(
            "POST",
            f"{self.server.base_url}/api/sample-cases",
            None,
            {"Idempotency-Key": key},
        )

    def listing(self) -> list[dict]:
        status, rows = send("GET", f"{self.server.base_url}/api/cases")
        self.assertEqual(status, 200)
        return rows

    def test_each_new_operation_creates_one_more_case(self):
        ids = []
        # op_key(n) は n を型の数（4）で割った余りの型になる。4つの型を1回ずつ通す。
        for number in range(len(sample_cases.SAMPLE_TEMPLATES)):
            key = op_key(number)
            status, body = self.create(key)
            self.assertEqual(status, 201, body)
            self.assertEqual(
                body,
                {"case_id": case_id_of(key), "created": True},
            )
            self.assertRegex(body["case_id"], r"^CASE-[0-9A-F]{8}$")
            ids.append(body["case_id"])
            self.assertEqual(len(self.listing()), len(ids))  # 1操作で1件ずつ増える
            _, view = send("GET", f"{self.server.base_url}/api/cases/{body['case_id']}")
            # どの型でも未審査: 結果は未登録、A09は確認待ちではなくYes／No
            self.assertIsNone(view["result"])
            a09 = next(q for q in view["questions"] if q["question_code"] == "A09")
            self.assertIn(a09["answer"], ("yes", "no"))
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(self.mock_calls, [])  # HTTPモックは呼ばない

    def test_resending_the_same_operation_does_not_add_or_change_a_case(self):
        key = op_key(7)
        _, first = self.create(key)
        url = f"{self.server.base_url}/api/cases/{first['case_id']}"
        before = send("GET", url)[1]
        self.assertIsNone(before["result"])  # 未審査のまま。登録済みの型は作らない
        status, body = self.create(key)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"case_id": first["case_id"], "created": False})
        self.assertEqual(len(self.listing()), 1)
        self.assertEqual(send("GET", url)[1], before)  # 保存済みの内容も変わらない

    def test_a_case_id_collision_is_treated_as_a_resend_and_overwrites_nothing(self):
        # 割り切り: 操作IDの先頭8桁が既存案件のIDと一致すると、再送として扱う。
        # 既存の案件は書き換えず、新しい案件も作らない。
        key = op_key(5)
        self.store.create_sample_case(
            {
                **sample_cases.sample_for_operation(op_key(6)),
                "case_id": case_id_of(key),
            }
        )
        before = send("GET", f"{self.server.base_url}/api/cases/{case_id_of(key)}")[1]
        status, body = self.create(key)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"case_id": case_id_of(key), "created": False})
        self.assertEqual(len(self.listing()), 1)
        after = send("GET", f"{self.server.base_url}/api/cases/{case_id_of(key)}")[1]
        self.assertEqual(after, before)

    def test_the_same_key_always_gives_the_same_case_id_and_template(self):
        key = op_key(9)
        first = sample_cases.sample_for_operation(key)
        self.assertEqual(first, sample_cases.sample_for_operation(key))
        self.assertEqual(first["case_id"], case_id_of(key))

    def test_a_busy_store_returns_503_with_retry_after_and_the_retry_creates_one_case(self):
        key = op_key(4)
        self.store.failures.append(StoreBusy("検証用"))
        request = urllib.request.Request(
            f"{self.server.base_url}/api/sample-cases",
            headers={"Idempotency-Key": key},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=15)
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(caught.exception.headers["Retry-After"], "1")
        caught.exception.close()
        self.assertEqual(self.listing(), [])  # 失敗した操作は何も残さない
        status, body = self.create(key)  # 同じ操作IDで再試行できる
        self.assertEqual((status, body["created"]), (201, True))
        self.assertEqual(len(self.listing()), 1)

    def test_after_an_unexpected_save_failure_the_same_operation_can_be_retried(self):
        key = op_key(8)
        self.store.failures.append(RuntimeError("検証用"))
        status, _ = self.create(key)
        self.assertEqual(status, 500)
        self.assertEqual(self.listing(), [])
        status, body = self.create(key)
        self.assertEqual(
            (status, body), (201, {"case_id": case_id_of(key), "created": True})
        )
        self.assertEqual(len(self.listing()), 1)
