"""共有サンプル案件の作成。POST /api/sample-cases。

新しい操作ごとに1件、操作IDから承認済みの架空例と案件IDを決めて追加する。
案件IDは操作IDの先頭8桁（大文字）で決まる。同じ案件IDが既にあれば、再送として
何も書かずに既存のIDを返す。再送を見分ける専用テーブルは持たない。
割り切り: 別の操作や通常受付の案件とIDが重なると、再送として扱う。
A09にはモックと同じ規則の固定値（Yes／No）を使い、結果は登録しない。
新しく作る案件は、どの例でも画面の状態が未審査になる。
Bedrock・内部HTTPモックは呼ばず、AIの利用枠も消費しない。
"""

import re

from fastapi import APIRouter, HTTPException, Request, Response

from app.domain import StoreBusy

router = APIRouter(prefix="/api/sample-cases", tags=["sample-cases"])


def _template(summary: str, user_id: str, a09_answer: str) -> dict:
    """a09_answer は "yes" か "no"。結果は常に未登録（result_code は None）。"""
    return {
        "summary": summary,
        "user": {"user_id": user_id},
        "inquiry": {
            "subject": "Fictional inquiry",
            "body": f"{summary} (fictional inquiry)",
        },
        "a09_answer": a09_answer,
        "result_code": None,
    }


# user_id が偶数なら A09=Yes、奇数なら No（モックの規則と同じ）。
SAMPLE_TEMPLATES: tuple[dict, ...] = (
    _template("Unrecognized login notification", "456", "yes"),
    _template("Unrecognized email address change notification", "457", "no"),
    _template("Unrecognized API key issuance notification", "458", "yes"),
    _template("Many failed-login notifications overnight", "460", "yes"),
)

_OPERATION_KEY = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def sample_for_operation(operation_key: str) -> dict:
    """操作IDから架空例の型と案件IDを決める（同じ操作IDなら常に同じ結果）。"""
    digits = operation_key.replace("-", "")
    template = SAMPLE_TEMPLATES[int(digits, 16) % len(SAMPLE_TEMPLATES)]
    return {
        "case_id": "CASE-" + digits[:8].upper(),
        **template,
    }


def _operation_key(request: Request) -> str:
    keys = request.headers.getlist("Idempotency-Key")
    if len(keys) != 1 or not _OPERATION_KEY.fullmatch(keys[0]):
        raise HTTPException(
            status_code=422,
            detail=(
                "A valid request ID (Idempotency-Key) is required. No case was created"
            ),
        )
    return keys[0]


def _store(request: Request):  # noqa: ANN202
    store = request.app.state.case_store
    if not hasattr(store, "create_sample_case"):
        raise HTTPException(status_code=503, detail="The database is not configured")
    return store


@router.post("")
def create_sample_case(request: Request, response: Response) -> dict:
    """新規作成は201、同じ操作IDの再送は200で同じ案件IDを返す。

    不正な操作IDは422、DB未設定や保存時の混雑は503。
    保存に失敗した操作は同じIDで再試行できる。
    """
    sample = sample_for_operation(_operation_key(request))
    store = _store(request)
    try:
        created = store.create_sample_case(sample)
    except StoreBusy:
        raise HTTPException(
            status_code=503,
            detail="The database is busy. Please try again. "
            "This retries the same operation, so the case will not be duplicated",
            headers={"Retry-After": "1"},
        ) from None
    response.status_code = 201 if created else 200
    return {"case_id": sample["case_id"], "created": created}
