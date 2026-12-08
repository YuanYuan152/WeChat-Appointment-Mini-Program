from __future__ import annotations

import json
import unittest
import uuid
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

from fastapi import HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api_response import ApiResponseEnvelopeMiddleware, error_payload, success_payload
import assessment_enterprise_routes as routes
import enterprise_data_service as data_service
from database import Base
from enterprise_site_personnel_service import generate_personnel, login_personnel
from models import (
    AppAccount,
    AppAssessmentReport,
    EnterpriseLearningEvent,
    EnterpriseRespondentAnnotation,
    EnterpriseRiskFollowUp,
    EnterpriseSitePersonnel,
)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class EnterpriseSiteAdminReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.db = self.Session()

        self.enterprise = {
            "id": "ent-admin-test-1",
            "slug": "corp-alpha-12345678",
            "companyName": "华东建设有限公司",
            "siteName": "广厦心安",
            "logoUrl": "/static/logo.png",
            "slogan": "用心守护每一位建设者",
            "url": "https://corp.example.com/corp-alpha-12345678",
            "assessmentIds": ["bsi-18"],
            "assessmentTitles": {},
            "employeeInfoFields": ["empNo", "name", "dept", "post", "category"],
            "customEmployeeInfoFields": [],
        }
        self.other_enterprise = {
            **self.enterprise,
            "id": "ent-admin-test-2",
            "slug": "corp-beta-87654321",
            "companyName": "华北建设有限公司",
        }

        generate_personnel(
            self.db,
            enterprise_id=self.enterprise["id"],
            enterprise_slug=self.enterprise["slug"],
            employee_count=2,
            admin_count=1,
            account_mode="custom",
            account_prefix="alpha",
            password_mode="unified",
            unified_password="Passw0rd",
        )
        generate_personnel(
            self.db,
            enterprise_id=self.other_enterprise["id"],
            enterprise_slug=self.other_enterprise["slug"],
            employee_count=1,
            admin_count=1,
            account_mode="custom",
            account_prefix="beta",
            password_mode="unified",
            unified_password="Passw0rd",
        )

        self.emp = (
            self.db.query(EnterpriseSitePersonnel)
            .filter(
                EnterpriseSitePersonnel.EnterpriseId == self.enterprise["id"],
                EnterpriseSitePersonnel.Username == "alpha00001",
            )
            .first()
        )
        self.emp.RealName = "李明哲"
        self.db.commit()

        emp_login = login_personnel(
            self.db,
            slug=self.enterprise["slug"],
            username="alpha00001",
            password="Passw0rd",
        )
        admin_login = login_personnel(
            self.db,
            slug=self.enterprise["slug"],
            username="alpha00003",
            password="Passw0rd",
        )
        other_admin_login = login_personnel(
            self.db,
            slug=self.other_enterprise["slug"],
            username="beta00002",
            password="Passw0rd",
        )
        self.emp_auth = f"Bearer {emp_login['token']}"
        self.admin_auth = f"Bearer {admin_login['token']}"
        self.other_admin_auth = f"Bearer {other_admin_login['token']}"

        openid = data_service.enterprise_visitor_openid(self.enterprise["slug"], "visitor-key-0001")
        account = AppAccount(
            OpenId=openid,
            ActiveRole="Patient",
            RealName="企业EAP访客",
            Nickname="企业EAP访客",
            PatientSource="ENTERPRISE_EAP",
            PatientSourceDetail=self.enterprise["slug"],
        )
        self.db.add(account)
        self.db.commit()
        self.db.refresh(account)

        self.report_public_id = f"rep-{uuid.uuid4().hex[:12]}"
        completed = datetime(2026, 10, 15, 10, 0, 0)
        report = AppAssessmentReport(
            PublicId=self.report_public_id,
            ClientSubmissionId=str(uuid.uuid4()),
            AccountId=account.Id,
            AssessmentId="bsi-18",
            AssessmentVersion=1,
            Category="professional",
            AssessmentTitle="简明症状量表",
            ScoringType="dimension",
            EntrySource="web",
            ConsentVersion="v1",
            ConsentAcceptedAt=completed,
            DemographicAnswers=_canonical(
                {
                    "_enterpriseId": self.enterprise["id"],
                    "_enterpriseSlug": self.enterprise["slug"],
                    "_employeeInfo": {
                        "name": "李明哲",
                        "empNo": "00001",
                        "dept": "第一工程部",
                        "post": "施工员",
                        "category": "一线业务",
                    },
                    "_personnel": {
                        "id": self.emp.Id,
                        "username": self.emp.Username,
                        "empNo": self.emp.EmpNo,
                        "realName": "李明哲",
                    },
                }
            ),
            Answers=_canonical({"q1": "opt_high"}),
            ResultJson=_canonical(
                {
                    "type": "dimension",
                    "dimensions": [
                        {"id": "dep", "title": "抑郁", "score": 16, "level": "重度抑郁"},
                        {"id": "anx", "title": "焦虑", "score": 5, "level": "正常"},
                    ],
                }
            ),
            ResultSummary="抑郁 重度抑郁",
            ReportSnapshot="{}",
            SnapshotSha256="0" * 64,
            CompletedAt=completed,
            CreatedAt=completed,
        )
        self.db.add(report)
        self.db.add(
            EnterpriseRiskFollowUp(
                EnterpriseId=self.enterprise["id"],
                ReportPublicId=self.report_public_id,
                Status="engaged",
                Owner="周航咨询师",
                Note="内部跟进隐私备注：绝不可暴露给企业端",
                UpdatedByAccountId=999,
                UpdatedByName="王运营",
            )
        )
        self.db.add(
            EnterpriseRespondentAnnotation(
                EnterpriseId=self.enterprise["id"],
                RespondentKey=f"p{self.emp.Id}",
                RespondentName="李明哲",
                Tags=_canonical(["需要持续关注"]),
                Note="测评后状态稳定",
                Source="连心心理运营",
                OperatorAccountId=999,
                OperatorName="王运营",
            )
        )
        self.db.add(
            EnterpriseLearningEvent(
                EnterpriseId=self.enterprise["id"],
                EnterpriseSlug=self.enterprise["slug"],
                VisitorOpenId=openid,
                PersonnelId=self.emp.Id,
                ContentType="audio",
                ContentId="audio-sleep-1",
                ContentTitle="睡前冥想练习",
                Action="complete",
                DurationSec=600,
            )
        )
        self.db.commit()

        self.def_patch = patch.object(data_service, "_definition", return_value=None)
        self.ent_patch = patch.object(
            routes,
            "get_enterprise_by_slug",
            side_effect=lambda s: self.enterprise if s == self.enterprise["slug"] else self.other_enterprise,
        )
        self.def_patch.start()
        self.ent_patch.start()

    def tearDown(self):
        self.def_patch.stop()
        self.ent_patch.stop()
        self.db.close()
        self.engine.dispose()

    def test_requires_same_enterprise_admin_role(self):
        with self.assertRaises(HTTPException) as ctx:
            routes.get_enterprise_site_admin_dataset(
                self.enterprise["slug"], Response(), authorization=None, db=self.db
            )
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx:
            routes.get_enterprise_site_admin_dataset(
                self.enterprise["slug"], Response(), authorization=self.emp_auth, db=self.db
            )
        self.assertEqual(ctx.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx:
            routes.get_enterprise_site_admin_dataset(
                self.enterprise["slug"], Response(), authorization=self.other_admin_auth, db=self.db
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_admin_dataset_real_name_archive_and_sanitized_follow_up(self):
        resp = Response()
        payload = routes.get_enterprise_site_admin_dataset(
            self.enterprise["slug"],
            resp,
            authorization=self.admin_auth,
            db=self.db,
        )
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertEqual(len(payload["respondents"]), 1)
        respondent = payload["respondents"][0]
        self.assertEqual(respondent["displayName"], "李明哲")
        self.assertEqual(respondent["name"], "李明哲")
        self.assertNotIn("accountIds", respondent)

        self.assertEqual(len(payload["reports"]), 1)
        report = payload["reports"][0]
        self.assertTrue(report["alertCode"].startswith("EAP-R-"))
        self.assertNotIn("publicId", report)
        self.assertNotIn("accountId", report)
        self.assertEqual(report["followUp"]["status"], "engaged")
        self.assertNotIn("owner", report["followUp"])
        self.assertNotIn("note", report["followUp"])
        self.assertNotIn("history", report["followUp"])

        self.assertEqual(len(payload["recentAnnotations"]), 1)
        self.assertNotIn("operatorAccountId", payload["recentAnnotations"][0])

    def test_admin_respondent_detail_and_export(self):
        detail = routes.get_enterprise_site_admin_respondent(
            self.enterprise["slug"],
            f"p{self.emp.Id}",
            Response(),
            authorization=self.admin_auth,
            db=self.db,
        )
        self.assertEqual(detail["key"], f"p{self.emp.Id}")
        self.assertEqual(len(detail["annotations"]), 1)
        self.assertNotIn("operatorAccountId", detail["annotations"][0])
        self.assertEqual(len(detail["learningEvents"]), 1)
        self.assertEqual(detail["learningEvents"][0]["title"], "睡前冥想练习")

        # 跨企业或不存在的填写者应返回 404
        with self.assertRaises(HTTPException) as ctx:
            routes.get_enterprise_site_admin_respondent(
                self.enterprise["slug"],
                "p99999",
                Response(),
                authorization=self.admin_auth,
                db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 404)

        exported = routes.export_enterprise_site_admin_data(
            self.enterprise["slug"],
            authorization=self.admin_auth,
            db=self.db,
        )
        wb = load_workbook(BytesIO(exported.body))
        self.assertEqual(wb.sheetnames, ["员工心理档案汇总", "人员表完成情况"])
        rows = list(wb["员工心理档案汇总"].iter_rows(values_only=True))
        self.assertEqual(rows[1][0], "李明哲")
        # 确认不含内部跟进备注
        flat_text = " ".join(str(cell) for row in rows for cell in row if cell is not None)
        self.assertNotIn("内部跟进隐私备注", flat_text)

    def test_http_envelope_and_cors_contract(self):
        import main as app_main

        # 确认三条企业站管理员路由路径与方法完整注册
        route_paths = {
            (route.path, tuple(sorted(route.methods or ())))
            for route in routes.public_router.routes
        }
        self.assertIn(
            ("/api/web/assessment-enterprises/{slug}/admin/dataset", ("GET",)),
            route_paths,
        )
        self.assertIn(
            (
                "/api/web/assessment-enterprises/{slug}/admin/respondents/{respondent_key}",
                ("GET",),
            ),
            route_paths,
        )
        self.assertIn(
            ("/api/web/assessment-enterprises/{slug}/admin/export", ("GET",)),
            route_paths,
        )

        # 确认主应用已挂载响应封装中间件，且 CORS 暴露 Content-Disposition 给跨域导出使用
        cors_mw = next(
            (mw for mw in app_main.app.user_middleware if mw.cls is CORSMiddleware),
            None,
        )
        self.assertIsNotNone(cors_mw)
        self.assertIn("Content-Disposition", cors_mw.kwargs.get("expose_headers") or [])
        self.assertTrue(
            any(
                mw.cls is ApiResponseEnvelopeMiddleware
                for mw in app_main.app.user_middleware
            )
        )

        # 验证 dataset / respondent / 401 经过标准响应封装后的结构与前端 corp-admin-api.ts 对齐
        slug = self.enterprise["slug"]
        with self.assertRaises(HTTPException) as ctx:
            routes.get_enterprise_site_admin_dataset(
                slug, Response(), authorization=None, db=self.db
            )
        err = error_payload(ctx.exception.status_code, ctx.exception.detail)
        self.assertEqual(err["code"], 401)
        self.assertTrue(err["msg"])

        dataset = routes.get_enterprise_site_admin_dataset(
            slug, Response(), authorization=self.admin_auth, db=self.db
        )
        wrapped_dataset = success_payload(dataset)
        self.assertEqual(wrapped_dataset["code"], 0)
        expected_top_keys = {
            "enterprise",
            "generatedAt",
            "fields",
            "assessments",
            "respondents",
            "reports",
            "roster",
            "learning",
            "tagLibrary",
            "recentAnnotations",
            "followUpStatuses",
        }
        self.assertEqual(set(wrapped_dataset["data"].keys()), expected_top_keys)

        detail = routes.get_enterprise_site_admin_respondent(
            slug, f"p{self.emp.Id}", Response(), authorization=self.admin_auth, db=self.db
        )
        wrapped_detail = success_payload(detail)
        self.assertEqual(
            set(wrapped_detail["data"].keys()),
            {"key", "annotations", "learningEvents"},
        )

        exported = routes.export_enterprise_site_admin_data(
            slug, authorization=self.admin_auth, db=self.db
        )
        self.assertIn("spreadsheetml.sheet", exported.media_type or "")
        self.assertIn("filename*=UTF-8''", exported.headers.get("Content-Disposition", ""))


if __name__ == "__main__":
    unittest.main()
