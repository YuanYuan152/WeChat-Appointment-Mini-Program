"""操作记录可见性：Admin 看全部；Assistant/Ops 仅看四类角色操作者。"""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi.encoders import jsonable_encoder
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import AppAccount, AppOperationLog, AppRoleBinding
from operation_log_service import (
    record_operation,
    resolve_operator_role_for_visibility,
    should_include_content_snapshots,
)
from web_admin import operation_records

BEIJING_DB = timedelta(hours=8)


class OperationRecordsVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.db = self.Session()
        self.admin = AppAccount(
            Id=100, Mobile="13800000100", RealName="管理员", ActiveRole="Admin", IsActive=True
        )
        self.assistant = AppAccount(
            Id=101, Mobile="13800000101", RealName="助理", ActiveRole="Assistant", IsActive=True
        )
        self.ops = AppAccount(
            Id=102, Mobile="13800000102", RealName="主任", ActiveRole="Ops", IsActive=True
        )
        self.researcher = AppAccount(
            Id=200, Mobile="13800000200", RealName="科研", ActiveRole="Research", IsActive=True
        )
        self.patient = AppAccount(
            Id=1, Mobile="13800000001", RealName="来访", ActiveRole="Patient", IsActive=True
        )
        self.counselor = AppAccount(
            Id=2, Mobile="13800000002", RealName="咨询师", ActiveRole="Counselor", IsActive=True
        )
        self.db.add_all(
            [
                self.admin,
                self.assistant,
                self.ops,
                self.researcher,
                self.patient,
                self.counselor,
                AppRoleBinding(AccountId=100, RoleType="Admin"),
                AppRoleBinding(AccountId=101, RoleType="Assistant"),
                AppRoleBinding(AccountId=102, RoleType="Ops"),
                AppRoleBinding(AccountId=200, RoleType="Research"),
                AppRoleBinding(AccountId=1, RoleType="Patient"),
                AppRoleBinding(AccountId=2, RoleType="Counselor"),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _items(self, viewer: AppAccount, **filters) -> list[dict]:
        params = {
            "role": None,
            "operator_id": None,
            "action_type": None,
            "keyword": None,
            "start_at": None,
            "end_at": None,
            "page": 1,
            "page_size": 100,
        }
        params.update(filters)
        with patch("web_admin.db_clock_utc_offset", return_value=BEIJING_DB):
            result = operation_records(_admin=viewer, db=self.db, **params)
        return jsonable_encoder(result)["items"]

    def test_admin_sees_research_and_patient_logs(self):
        record_operation(
            self.db,
            action_type="ENTERPRISE_SAVE",
            action_label="编辑企业定制链接",
            summary="科研企业",
            actor=self.researcher,
            actor_role="Research",
            target_type="Enterprise",
            target_id="ent-1",
        )
        record_operation(
            self.db,
            action_type="PATIENT_CANCEL_ORDER",
            action_label="来访取消订单",
            summary="取消",
            actor=self.patient,
            actor_role="Patient",
            target_type="Order",
            target_id=9,
        )
        self.db.commit()

        items = self._items(self.admin)
        types = {item["actionType"] for item in items}
        self.assertIn("ENTERPRISE_SAVE", types)
        self.assertIn("PATIENT_CANCEL_ORDER", types)

    def test_assistant_hides_research_but_sees_patient(self):
        record_operation(
            self.db,
            action_type="ENTERPRISE_SAVE",
            action_label="编辑企业定制链接",
            summary="科研企业",
            actor=self.researcher,
            actor_role="Research",
            target_type="Enterprise",
            target_id="ent-1",
        )
        record_operation(
            self.db,
            action_type="PATIENT_CANCEL_ORDER",
            action_label="来访取消订单",
            summary="取消",
            actor=self.patient,
            actor_role="Patient",
            target_type="Order",
            target_id=9,
        )
        record_operation(
            self.db,
            action_type="ASSISTANT_CHANGE_ROOM",
            action_label="助理更换咨询室",
            summary="换室",
            actor=self.assistant,
            actor_role="Assistant",
            target_type="Schedule",
            target_id=3,
        )
        self.db.commit()

        items = self._items(self.assistant)
        types = {item["actionType"] for item in items}
        self.assertNotIn("ENTERPRISE_SAVE", types)
        self.assertIn("PATIENT_CANCEL_ORDER", types)
        self.assertIn("ASSISTANT_CHANGE_ROOM", types)

    def test_ops_same_visibility_as_assistant(self):
        record_operation(
            self.db,
            action_type="DEFINITION_PUBLISH",
            action_label="发布量表",
            summary="scale-a",
            actor=self.researcher,
            actor_role="Research",
        )
        record_operation(
            self.db,
            action_type="COUNSELOR_LEAVE",
            action_label="咨询师请假",
            summary="请假",
            actor=self.counselor,
            actor_role="Counselor",
        )
        self.db.commit()

        items = self._items(self.ops)
        types = {item["actionType"] for item in items}
        self.assertNotIn("DEFINITION_PUBLISH", types)
        self.assertIn("COUNSELOR_LEAVE", types)

    def test_assistant_cannot_filter_by_research_role(self):
        record_operation(
            self.db,
            action_type="ENTERPRISE_SAVE",
            action_label="编辑企业定制链接",
            summary="科研企业",
            actor=self.researcher,
            actor_role="Research",
        )
        self.db.commit()
        items = self._items(self.assistant, role="Research")
        self.assertEqual(items, [])

    def test_admin_ops_composite_hidden_from_assistant(self):
        """历史快照合成角色 Admin/Ops：无法归入四类，对助理隐藏。"""
        self.db.add(
            AppOperationLog(
                OccurredAt=datetime.utcnow(),
                ActorAccountId=100,
                ActorRole="Admin/Ops",
                ActionType="LEGACY_REVIEW",
                ActionLabel="历史审核",
                Summary="合成角色",
            )
        )
        self.db.commit()
        assistant_types = {item["actionType"] for item in self._items(self.assistant)}
        admin_types = {item["actionType"] for item in self._items(self.admin)}
        self.assertNotIn("LEGACY_REVIEW", assistant_types)
        self.assertIn("LEGACY_REVIEW", admin_types)

    def test_resolve_operator_role_fallback_bindings(self):
        roles = {101: ["Assistant"]}
        self.assertEqual(
            resolve_operator_role_for_visibility(None, 101, roles),
            "Assistant",
        )
        self.assertIsNone(resolve_operator_role_for_visibility("Admin/Ops", 100, {100: ["Admin"]}))
        self.assertIsNone(
            resolve_operator_role_for_visibility(None, 100, {100: ["Admin", "Assistant"]})
        )

    def test_assistant_hides_admin_account_even_when_snapshot_says_patient(self):
        """订单/预约快照常把操作人写死为 Patient；账号实为 Admin 时仍应对助理隐藏。"""
        from models import AppConsultation

        self.db.add(
            AppConsultation(
                Id=9001,
                PatientId=self.admin.Id,
                CounselorId=self.counselor.Id,
                Status="CONFIRMED",
                StartTime=datetime(2026, 8, 20, 10, 0),
                EndTime=datetime(2026, 8, 20, 10, 50),
            )
        )
        self.db.commit()

        items = self._items(self.assistant)
        leak = [
            item
            for item in items
            if item.get("id") == "consultation-9001"
            or (
                item.get("operatorId") == self.admin.Id
                and item.get("operatorRole") == "Patient"
            )
        ]
        self.assertEqual(leak, [])
        # 管理员本人仍可见该快照
        admin_ids = {item.get("id") for item in self._items(self.admin)}
        self.assertIn("consultation-9001", admin_ids)

    def test_content_snapshots_skipped_when_true_logs_exist(self):
        self.assertTrue(should_include_content_snapshots(self.db))
        record_operation(
            self.db,
            action_type="CONTENT_BANNER_SAVE",
            action_label="新增 Banner",
            summary="首页",
            actor=self.ops,
            actor_role="Ops",
        )
        self.db.commit()
        self.assertFalse(should_include_content_snapshots(self.db))

    def test_record_operation_uses_account_role_binding(self):
        # ActiveRole 故意写错，绑定为 Research
        self.researcher.ActiveRole = "Patient"
        self.db.commit()
        record_operation(
            self.db,
            action_type="ENTERPRISE_DEFAULT_SAVE",
            action_label="保存企业站默认设置",
            summary="默认",
            actor=self.researcher,
        )
        self.db.commit()
        row = self.db.query(AppOperationLog).filter(
            AppOperationLog.ActionType == "ENTERPRISE_DEFAULT_SAVE"
        ).one()
        self.assertEqual(row.ActorRole, "Research")


if __name__ == "__main__":
    unittest.main()
