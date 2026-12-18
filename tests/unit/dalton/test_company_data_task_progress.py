"""Company-owned data-task deliveries can report progress; other company rows stay refused."""

import pytest
from fastapi import HTTPException

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database.channel_gateway import _reject_company_progress_unless_data_task


def test_company_data_task_delivery_progress_is_allowed():
    _reject_company_progress_unless_data_task(
        {"user_id": COMPANY_SYSTEM_USER_ID, "kind": "data_task"}
    )


@pytest.mark.parametrize("kind", ["agent_send", "automation_notify", None])
def test_company_non_data_task_delivery_progress_is_refused(kind):
    with pytest.raises(HTTPException) as exc:
        _reject_company_progress_unless_data_task(
            {"user_id": COMPANY_SYSTEM_USER_ID, "kind": kind}
        )
    assert exc.value.status_code == 401


def test_member_delivery_progress_is_allowed():
    _reject_company_progress_unless_data_task({"user_id": "user-1", "kind": "agent_send"})
