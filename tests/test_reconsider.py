"""人工纠错与淘汰可见性。

两条产品约束，两条用例守住：

1. 被淘汰的人不能「凭空消失」——群消息要报人数，压缩包的筛选说明里要有名单；
2. 判错了要有入口捞回来，且捞回来之后下一轮真的会出现在主管的简历包里
   （原来派发按 ``cycle_id`` 取人，捞回的人也进不了任何一轮的包，等于没捞）。
"""

from __future__ import annotations

import pytest

from tests.conftest import drop_resume_email, resume_text


def _drop_three(settings) -> None:
    """两份能过、一份学历不够被淘汰。"""
    drop_resume_email(
        settings,
        resume=resume_text(),
        sender="zhangming@example.com",
        subject="应聘高级后端工程师-张明",
        filename="张明-高级后端工程师.txt",
    )
    drop_resume_email(
        settings,
        resume=resume_text(
            name="李四",
            email="lisi@example.com",
            phone="13800002222",
            school="北京邮电大学",
            years=5,
            skills="Python、Java、MySQL、Redis、微服务",
            projects=("负责订单系统性能优化，接口耗时下降 60%", "主导微服务拆分与灰度发布"),
        ),
        sender="lisi@example.com",
        subject="应聘高级后端工程师-李四",
        filename="李四-高级后端工程师.txt",
    )
    drop_resume_email(
        settings,
        resume=resume_text(
            name="王芳",
            email="wangfang@example.com",
            phone="13800003333",
            education="大专",
            school="某职业技术学院",
            years=2,
            skills="PS、Excel",
            projects=("负责门店日常运营数据整理",),
        ),
        sender="wangfang@example.com",
        subject="应聘高级后端工程师-王芳",
        filename="王芳-高级后端工程师.txt",
    )


@pytest.fixture
async def cycle(client, settings) -> dict:
    _drop_three(settings)
    response = await client.post("/api/v1/recruitment/run")
    assert response.status_code == 200, response.text
    return response.json()


async def _rejected_id(client) -> int:
    rows = (
        await client.get(
            "/api/v1/recruitment/candidates", params={"status": "screened_rejected"}
        )
    ).json()["items"]
    assert len(rows) == 1, rows
    return rows[0]["id"]


async def test_rejected_candidate_is_visible_to_supervisor(client, cycle) -> None:
    """淘汰者不再静默：群消息报人数，压缩包里的筛选说明列出名单。"""
    messages = (
        await client.get(
            "/api/v1/recruitment/messages",
            params={"channel": "feishu", "direction": "outbound"},
        )
    ).json()
    dispatch_text = next(m["body"] for m in messages if "收到 3 份" in m["body"])
    assert "1 人未通过筛选" in dispatch_text

    package = cycle["packages"][0]
    assert package["passed_count"] == 2


async def test_reconsider_puts_candidate_back_and_dispatches(client, cycle) -> None:
    candidate_id = await _rejected_id(client)

    response = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/reconsider",
        json={"reason": "大专但项目经验对口，HR 人工确认"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "screened_passed"

    # 改判要留痕，否则事后没人知道是谁把谁捞回来的
    events = (await client.get(f"/api/v1/recruitment/candidates/{candidate_id}/events")).json()
    assert any(e["action"] == "candidate.reconsidered" for e in events), events

    # 下一轮即使没有新简历，捞回的人也必须进包——这是「按状态派发」而不是
    # 「按轮次派发」的意义：原来 cycle_id 一变，这个人就永远进不了任何一轮的包。
    # （mock 收件箱每轮都会重扫目录，ingested 不为 0，所以这里只断言包里的名单。）
    second = (await client.post("/api/v1/recruitment/run")).json()
    assert len(second["packages"]) == 1
    assert second["packages"][0]["candidate_names"] == ["王芳"]


async def test_reconsider_twice_is_rejected(client, cycle) -> None:
    """已经在通过名单里的人再捞一次，应当明确拒绝，而不是静默当成成功。"""
    candidate_id = await _rejected_id(client)
    first = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/reconsider", json={}
    )
    assert first.status_code == 200, first.text

    second = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/reconsider", json={}
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"]
