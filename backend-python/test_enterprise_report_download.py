"""企业站报告下载票据：只能下载本人报告、短时有效、一次性、不泄露风险维度。"""
import hashlib
import json
import unittest
import uuid
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from enterprise_report_download_service import (
    MAX_TICKETS_PER_WINDOW,
    REPORT_DOWNLOAD_TICKET_TTL,
    ReportDownloadError,
    issue_report_download_ticket,
    redeem_report_download_ticket,
)
from models import (
    AppAccount,
    AppAssessmentReport,
    EnterpriseReportDownloadTicket,
    EnterpriseSitePersonnel,
)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class EnterpriseReportDownloadTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.db = self.Session()
        self.enterprise = {
            "id": "ent-dl-1",
            "slug": "dl-slug",
            "siteName": "测试站点",
            "companyName": "测试企业",
            "assessmentIds": ["scale-a"],
        }
        self.alice = self.add_person("alice")
        self.bob = self.add_person("bob")

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def add_person(self, username, enterprise=None):
        enterprise = enterprise or self.enterprise
        person = EnterpriseSitePersonnel(
            EnterpriseId=enterprise["id"],
            EnterpriseSlug=enterprise["slug"],
            Role="employee",
            Username=username,
            PasswordHash="x",
            PasswordExport="x",
        )
        self.db.add(person)
        self.db.commit()
        return person

    def add_report(self, person, *, enterprise=None, deleted=False):
        enterprise = enterprise or self.enterprise
        account = AppAccount(
            OpenId=f"visitor-{uuid.uuid4().hex[:12]}",
            ActiveRole="Patient",
            IsActive=True,
            CreatedAt=datetime.utcnow(),
        )
        self.db.add(account)
        self.db.flush()
        completed = datetime.utcnow()
        result = {"type": "sum", "totalScore": 12, "risk": {"severity": "high"}}
        snapshot = {
            "schemaVersion": 1,
            "assessment": {
                "id": "scale-a",
                "title": "量表A",
                "subtitle": "副标题",
                "scoringType": "sum",
                "questions": [{"id": "q1"}],
                "riskDimension": {"secret": True},
                "disclaimer": "快照免责声明",
            },
            "result": result,
            "reportContent": {"title": "量表A", "disclaimer": "快照免责声明"},
            "completedAt": completed.isoformat(),
        }
        raw_snapshot = _canonical(snapshot)
        row = AppAssessmentReport(
            PublicId=f"rpt_{uuid.uuid4().hex}",
            AccountId=account.Id,
            ClientSubmissionId=str(uuid.uuid4()),
            AssessmentId="scale-a",
            AssessmentVersion=1,
            Category="professional",
            AssessmentTitle="量表A",
            ScoringType="sum",
            EntrySource="web",
            ConsentVersion="v1",
            ConsentAcceptedAt=completed,
            DemographicAnswers=_canonical(
                {
                    "_enterpriseId": enterprise["id"],
                    "_enterpriseSlug": enterprise["slug"],
                    "_personnel": {"id": person.Id, "username": person.Username},
                }
            ),
            Answers=_canonical({"q1": "a"}),
            ResultJson=_canonical(result),
            ResultSummary="中度",
            ReportSnapshot=raw_snapshot,
            SnapshotSha256=hashlib.sha256(raw_snapshot.encode("utf-8")).hexdigest(),
            CompletedAt=completed,
            CreatedAt=completed,
            DeletedAt=completed if deleted else None,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def issue(self, person, public_ids, now=None):
        return issue_report_download_ticket(
            self.db,
            enterprise=self.enterprise,
            person=person,
            public_ids=public_ids,
            now=now,
        )

    def redeem(self, ticket, now=None, enterprise=None):
        return redeem_report_download_ticket(
            self.db,
            enterprise=enterprise or self.enterprise,
            ticket=ticket,
            now=now,
        )

    def test_issue_and_redeem_own_report_once(self):
        report = self.add_report(self.alice)
        issued = self.issue(self.alice, [report.PublicId])
        self.assertEqual(issued["expiresInSeconds"], int(REPORT_DOWNLOAD_TICKET_TTL.total_seconds()))

        stored = self.db.query(EnterpriseReportDownloadTicket).one()
        self.assertNotEqual(stored.TokenHash, issued["ticket"])
        self.assertEqual(stored.TokenHash, hashlib.sha256(issued["ticket"].encode()).hexdigest())

        payload = self.redeem(issued["ticket"])
        self.assertEqual(payload["siteName"], "测试站点")
        self.assertEqual(len(payload["reports"]), 1)
        item = payload["reports"][0]
        self.assertEqual(item["publicId"], report.PublicId)
        self.assertEqual(item["assessmentTitle"], "量表A")
        self.assertEqual(item["result"]["totalScore"], 12)
        self.assertNotIn("risk", item["result"])
        self.assertNotIn("answers", item)
        self.assertNotIn("riskDimension", json.dumps(item, ensure_ascii=False))
        self.assertEqual(item["disclaimer"], "快照免责声明")

        with self.assertRaises(ReportDownloadError) as ctx:
            self.redeem(issued["ticket"])
        self.assertEqual(ctx.exception.status_code, 410)

    def test_cannot_issue_for_other_persons_report(self):
        bob_report = self.add_report(self.bob)
        with self.assertRaises(ReportDownloadError) as ctx:
            self.issue(self.alice, [bob_report.PublicId])
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(self.db.query(EnterpriseReportDownloadTicket).count(), 0)

    def test_cannot_mix_own_and_other_reports(self):
        mine = self.add_report(self.alice)
        other = self.add_report(self.bob)
        with self.assertRaises(ReportDownloadError):
            self.issue(self.alice, [mine.PublicId, other.PublicId])

    def test_cannot_issue_for_other_enterprise_or_deleted_report(self):
        other_enterprise = {"id": "ent-dl-2", "slug": "other-slug"}
        other_person = self.add_person("carol", other_enterprise)
        foreign = self.add_report(other_person, enterprise=other_enterprise)
        deleted = self.add_report(self.alice, deleted=True)
        for public_id in (foreign.PublicId, deleted.PublicId, "rpt_missing"):
            with self.assertRaises(ReportDownloadError):
                self.issue(self.alice, [public_id])

    def test_ticket_expires(self):
        report = self.add_report(self.alice)
        now = datetime.utcnow()
        issued = self.issue(self.alice, [report.PublicId], now=now)
        with self.assertRaises(ReportDownloadError) as ctx:
            self.redeem(issued["ticket"], now=now + REPORT_DOWNLOAD_TICKET_TTL + timedelta(seconds=1))
        self.assertEqual(ctx.exception.status_code, 410)

    def test_ticket_bound_to_enterprise(self):
        report = self.add_report(self.alice)
        issued = self.issue(self.alice, [report.PublicId])
        with self.assertRaises(ReportDownloadError):
            self.redeem(issued["ticket"], enterprise={"id": "ent-dl-2", "slug": "other-slug"})

    def test_deleted_person_cannot_redeem(self):
        report = self.add_report(self.alice)
        issued = self.issue(self.alice, [report.PublicId])
        self.db.delete(self.alice)
        self.db.commit()
        with self.assertRaises(ReportDownloadError):
            self.redeem(issued["ticket"])

    def test_report_deleted_after_issue_cannot_be_downloaded(self):
        report = self.add_report(self.alice)
        issued = self.issue(self.alice, [report.PublicId])
        report.DeletedAt = datetime.utcnow()
        self.db.commit()
        with self.assertRaises(ReportDownloadError):
            self.redeem(issued["ticket"])

    def test_invalid_ticket_format_rejected(self):
        for ticket in ("", "short", "a" * 200, "含中文的票据" * 8):
            with self.assertRaises(ReportDownloadError) as ctx:
                self.redeem(ticket)
            self.assertEqual(ctx.exception.status_code, 410)

    def test_issue_rate_limited(self):
        report = self.add_report(self.alice)
        for _ in range(MAX_TICKETS_PER_WINDOW):
            self.issue(self.alice, [report.PublicId])
        with self.assertRaises(ReportDownloadError) as ctx:
            self.issue(self.alice, [report.PublicId])
        self.assertEqual(ctx.exception.status_code, 429)

    def test_published_definition_used_for_structure_and_disclaimer(self):
        report = self.add_report(self.alice)
        issued = self.issue(self.alice, [report.PublicId])
        payload = redeem_report_download_ticket(
            self.db,
            enterprise=self.enterprise,
            ticket=issued["ticket"],
            published_lookup=lambda _aid: {
                "id": "scale-a",
                "title": "量表A",
                "scoringType": "sum",
                "scoreRanges": [{"min": 0, "max": 20, "label": "正常"}],
                "questions": [{"id": "q1"}, {"id": "q2"}],
                "riskDimension": {"secret": True},
                "disclaimer": "当前免责声明",
            },
        )
        item = payload["reports"][0]
        self.assertEqual(item["disclaimer"], "当前免责声明")
        self.assertEqual([q["id"] for q in item["reportStructure"]["questions"]], ["q1", "q2"])
        self.assertNotIn("riskDimension", item["reportStructure"])


if __name__ == "__main__":
    unittest.main()
