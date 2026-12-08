"""上线后的写操作留痕。调用方在同一事务里 commit，失败回滚时这条记录也不会留下。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy.orm import Session

from models import AppOperationLog

ASSESSMENT_ACTION_LABELS = {
    "DEFINITION_CREATE": "新建量表",
    "DEFINITION_UPDATE": "保存量表草稿",
    "DEFINITION_PUBLISH": "发布量表",
    "DEFINITION_ARCHIVE": "归档量表",
    "DEFINITION_DELETE": "删除量表",
    "DEFINITION_RESTORE": "恢复量表版本",
    "REPORT_VIEW": "查看量表结果",
    "REPORT_VIEW_RAW": "查看量表原始答卷",
    "REPORT_DELETE": "删除量表结果",
    "SHARE_STATS_VIEW": "查看量表分享统计",
}

# 系统账号角色（与 admin-web Role / role_active.VALID_ROLES 对齐）
ALL_SYSTEM_ROLES: frozenset[str] = frozenset(
    {
        "Patient",
        "Counselor",
        "Assistant",
        "Ops",
        "Admin",
        "Tester",
        "ContentOps",
        "Marketing",
        "Research",
    }
)

# 咨询助理 / 咨询主任在操作记录页可见的操作者角色
WORKBENCH_VISIBLE_OPERATOR_ROLES: frozenset[str] = frozenset(
    {"Patient", "Counselor", "Assistant", "Ops"}
)

# 会「塌成最新态」的业务快照；有对应真留痕后不再聚合进列表
_CONTENT_TRUE_LOG_TYPES: frozenset[str] = frozenset(
    {
        "CONTENT_BANNER_SAVE",
        "CONTENT_BANNER_DELETE",
        "CONTENT_SITE_PAGE_SAVE",
        "CONTENT_GUIDE_SAVE",
        "CONTENT_GUIDE_DELETE",
        "CONTENT_ACTIVITY_SAVE",
        "CONTENT_ACTIVITY_DELETE",
        "CONTENT_ARTICLE_SAVE",
        "CONTENT_ARTICLE_DELETE",
    }
)
_ROOM_TRUE_LOG_TYPES: frozenset[str] = frozenset(
    {
        "ROOM_SAVE",
        "ROOM_DELETE",
        "ROOM_SLOT_SAVE",
    }
)


def record_operation(
    db: Session,
    *,
    action_type: str,
    action_label: str,
    summary: str,
    actor: Any = None,
    actor_id: Optional[int] = None,
    actor_role: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[Any] = None,
    target_name: Optional[str] = None,
    status: Optional[str] = None,
    amount: Optional[int] = None,
    patient_id: Optional[int] = None,
    counselor_id: Optional[int] = None,
    order_id: Optional[int] = None,
    consultation_id: Optional[int] = None,
    schedule_id: Optional[int] = None,
    center_name: Optional[str] = None,
    room_name: Optional[str] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
) -> None:
    if actor is not None:
        actor_id = getattr(actor, "Id", actor_id)
        if not actor_role and actor_id is not None:
            try:
                from role_active import get_account_role

                actor_role = get_account_role(db, int(actor_id))
            except Exception:
                actor_role = getattr(actor, "ActiveRole", None)
        else:
            actor_role = actor_role or getattr(actor, "ActiveRole", None)
    text = (summary or "").strip()
    if len(text) > 1000:
        text = text[:1000]
    name = (target_name or "").strip() or None
    if name and len(name) > 200:
        name = name[:200]
    db.add(
        AppOperationLog(
            OccurredAt=datetime.utcnow(),
            ActorAccountId=int(actor_id) if actor_id else None,
            ActorRole=(actor_role or None),
            ActionType=action_type[:64],
            ActionLabel=action_label[:100],
            TargetType=(target_type or None),
            TargetId=None if target_id is None else str(target_id)[:80],
            TargetName=name,
            Summary=text or None,
            Status=(status or None),
            Amount=amount,
            PatientId=patient_id,
            CounselorId=counselor_id,
            OrderId=order_id,
            ConsultationId=consultation_id,
            ScheduleId=schedule_id,
            CenterName=(center_name or None),
            RoomName=(room_name or None),
            StartTime=start_time,
            EndTime=end_time,
        )
    )


def record_patient_settlement(db: Session, order: Any, schedule: Any = None) -> None:
    """来访确认免费/线下单，或支付成功使订单变为已支付。已支付的重复入账不会再次进入这里。"""
    offline = bool(getattr(order, "ProxyIsOfflinePayment", False))
    free = int(getattr(order, "TotalFee", 0) or 0) <= 0
    if offline or free:
        action_type = "PATIENT_CONFIRM_ORDER"
        action_label = "来访确认订单"
        kind = "线下支付单" if offline else "免费体验单"
    else:
        action_type = "PATIENT_PAY_ORDER"
        action_label = "来访预约支付"
        kind = "支付订单"
    record_operation(
        db,
        action_type=action_type,
        action_label=action_label,
        summary=f"{kind} {getattr(order, 'OutTradeNo', '') or ''}".strip(),
        actor_id=getattr(order, "AccountId", None),
        actor_role="Patient",
        target_type="Order",
        target_id=getattr(order, "Id", None),
        amount=getattr(order, "TotalFee", None),
        patient_id=getattr(order, "AccountId", None),
        counselor_id=getattr(schedule, "CounselorId", None) if schedule is not None else None,
        order_id=getattr(order, "Id", None),
        schedule_id=getattr(schedule, "Id", None) if schedule is not None else getattr(order, "SlotId", None),
        start_time=getattr(schedule, "StartTime", None) if schedule is not None else None,
        end_time=getattr(schedule, "EndTime", None) if schedule is not None else None,
        status="PAID",
    )


def _operator_bindings(
    operator_id: Optional[int],
    roles_by_account: dict[int, list[str]],
) -> list[str]:
    if not operator_id:
        return []
    return [role for role in roles_by_account.get(int(operator_id), []) if role]


def operator_has_privileged_binding(
    operator_id: Optional[int],
    roles_by_account: dict[int, list[str]],
) -> bool:
    """操作人当前绑定若含四类以外角色（Admin/Research 等），对助理/主任一律不可见。

    业务快照常把订单/预约操作人写死为 Patient/Counselor，但账号本身可能是管理员
    （如演示管理员的测试预约）。仅看 operatorRole 会被绕过。
    """
    bindings = _operator_bindings(operator_id, roles_by_account)
    return any(role not in WORKBENCH_VISIBLE_OPERATOR_ROLES for role in bindings)


def resolve_operator_role_for_visibility(
    operator_role: Optional[str],
    operator_id: Optional[int],
    roles_by_account: dict[int, list[str]],
) -> Optional[str]:
    """解析用于可见性裁剪的操作者角色。

    优先用落库时的 ActorRole / operatorRole。
    - 若操作人 RoleBinding 含特权角色：返回 None（对助理/主任隐藏）。
    - 标准九类角色：直接采用。
    - 合成值（如 Admin/Ops）或无法识别的字符串：视为不可判定，返回 None
      （助理/主任不可见，管理员仍可见全部）。
    - 角色为空时谨慎回退到操作人当前 RoleBinding：若绑定中含四类以外角色则仍不可判定；
      仅当绑定全部落在四类内时取其中一个。
    """
    if operator_has_privileged_binding(operator_id, roles_by_account):
        return None
    raw = (operator_role or "").strip()
    if raw in ALL_SYSTEM_ROLES:
        return raw
    if raw:
        # 含 "Admin/Ops" 等历史合成值：无法归入单一标准角色
        return None
    bindings = _operator_bindings(operator_id, roles_by_account)
    if not bindings:
        return None
    return bindings[0]


def operation_visible_to_viewer(
    *,
    viewer_role: str,
    operator_role: Optional[str],
    operator_id: Optional[int],
    roles_by_account: dict[int, list[str]],
) -> bool:
    """Admin 看全部；Assistant/Ops 仅看 Patient/Counselor/Assistant/Ops 操作者。"""
    if viewer_role == "Admin":
        return True
    if viewer_role not in ("Assistant", "Ops"):
        # 入口本不应放行；兜底隐藏
        return False
    if operator_has_privileged_binding(operator_id, roles_by_account):
        return False
    resolved = resolve_operator_role_for_visibility(
        operator_role, operator_id, roles_by_account
    )
    return resolved in WORKBENCH_VISIBLE_OPERATOR_ROLES


def has_true_logs_for_types(db: Session, action_types: frozenset[str]) -> bool:
    """表不存在或查询失败时返回 False，继续走历史快照。"""
    if not action_types:
        return False
    try:
        return (
            db.query(AppOperationLog.Id)
            .filter(AppOperationLog.ActionType.in_(tuple(action_types)))
            .first()
            is not None
        )
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


def should_include_content_snapshots(db: Session) -> bool:
    """尚无内容类真留痕时保留 Banner/活动/文章快照；有真留痕后不再聚合塌缩快照。"""
    return not has_true_logs_for_types(db, _CONTENT_TRUE_LOG_TYPES)


def should_include_room_snapshots(db: Session) -> bool:
    """尚无咨询室类真留痕时保留房间/时段快照；有真留痕后不再聚合塌缩快照。"""
    return not has_true_logs_for_types(db, _ROOM_TRUE_LOG_TYPES)
