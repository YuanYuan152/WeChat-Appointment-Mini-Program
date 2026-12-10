"""企业站报告下载票据：微信等内置浏览器无法下载文件时，转到系统浏览器免登录下载本人报告。

安全约束：
- 票据为 256 位随机串，库里只存 SHA-256，明文只在签发响应里出现一次；
- 有效期短（REPORT_DOWNLOAD_TICKET_TTL），兑换一次即作废（条件 UPDATE 保证并发下只成功一次）；
- 签发时校验每份报告都属于当前企业、当前登录人员，兑换时再校验一次，人员被删除则拒绝；
- 兑换只返回来访端口径的报告内容（剥离风险维度），不返回原始作答。
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from assessment_report_service import AssessmentReportError, report_detail
from assessment_visibility import public_definition
from enterprise_data_service import (
    report_matches_enterprise,
    report_structure,
    scoring_variant_applied,
)
from models import (
    AppAssessmentReport,
    EnterpriseReportDownloadTicket,
    EnterpriseSitePersonnel,
)

REPORT_DOWNLOAD_TICKET_TTL = timedelta(minutes=10)
MAX_REPORTS_PER_TICKET = 20
# 同一人员 10 分钟内最多签发的票据数，防止被脚本刷库
MAX_TICKETS_PER_WINDOW = 10
TICKET_ISSUE_WINDOW = timedelta(minutes=10)
# 过期 / 已用票据保留一天后清理
TICKET_RETENTION = timedelta(days=1)
_PUBLIC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")

PublishedLookup = Callable[[str], Optional[dict[str, Any]]]


class ReportDownloadError(Exception):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _hash_ticket(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def _load_dict(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _personnel_id(meta: dict[str, Any]) -> int:
    personnel = meta.get("_personnel")
    if not isinstance(personnel, dict):
        return 0
    try:
        return int(personnel.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_public_ids(public_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in public_ids or []:
        value = str(raw or "").strip()
        if not value or value in seen:
            continue
        if not _PUBLIC_ID_RE.match(value):
            raise ReportDownloadError("报告编号无效")
        seen.add(value)
        result.append(value)
    if not result:
        raise ReportDownloadError("请选择要下载的报告")
    if len(result) > MAX_REPORTS_PER_TICKET:
        raise ReportDownloadError(f"一次最多下载 {MAX_REPORTS_PER_TICKET} 份报告")
    return result


def _owned_reports(
    db: Session,
    *,
    enterprise: dict[str, Any],
    personnel_id: int,
    public_ids: list[str],
) -> list[AppAssessmentReport]:
    """按请求顺序返回属于该企业、该人员且未删除的报告；任一不满足则整体拒绝。"""
    rows = (
        db.query(AppAssessmentReport)
        .filter(
            AppAssessmentReport.PublicId.in_(public_ids),
            AppAssessmentReport.DeletedAt.is_(None),
        )
        .all()
    )
    by_id = {row.PublicId: row for row in rows}
    ordered: list[AppAssessmentReport] = []
    for public_id in public_ids:
        row = by_id.get(public_id)
        if row is None:
            raise ReportDownloadError("报告不存在或无权下载", status_code=404)
        meta = _load_dict(row.DemographicAnswers)
        if not report_matches_enterprise(meta, enterprise) or _personnel_id(meta) != personnel_id:
            # 不区分“不存在”和“不是本人”，避免借此探测他人报告编号
            raise ReportDownloadError("报告不存在或无权下载", status_code=404)
        ordered.append(row)
    return ordered


def issue_report_download_ticket(
    db: Session,
    *,
    enterprise: dict[str, Any],
    person: EnterpriseSitePersonnel,
    public_ids: list[str],
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    current = now or datetime.utcnow()
    ids = _normalize_public_ids(public_ids)
    _owned_reports(db, enterprise=enterprise, personnel_id=int(person.Id), public_ids=ids)

    db.query(EnterpriseReportDownloadTicket).filter(
        EnterpriseReportDownloadTicket.ExpiresAt < current - TICKET_RETENTION
    ).delete(synchronize_session=False)
    recent = (
        db.query(EnterpriseReportDownloadTicket.Id)
        .filter(
            EnterpriseReportDownloadTicket.PersonnelId == int(person.Id),
            EnterpriseReportDownloadTicket.CreatedAt >= current - TICKET_ISSUE_WINDOW,
        )
        .count()
    )
    if recent >= MAX_TICKETS_PER_WINDOW:
        db.commit()
        raise ReportDownloadError("下载过于频繁，请稍后再试", status_code=429)

    ticket = secrets.token_urlsafe(32)
    expires_at = current + REPORT_DOWNLOAD_TICKET_TTL
    db.add(
        EnterpriseReportDownloadTicket(
            TokenHash=_hash_ticket(ticket),
            EnterpriseId=str(enterprise.get("id") or ""),
            EnterpriseSlug=str(enterprise.get("slug") or ""),
            PersonnelId=int(person.Id),
            ReportPublicIdsJson=json.dumps(ids, ensure_ascii=False),
            ExpiresAt=expires_at,
            CreatedAt=current,
        )
    )
    db.commit()
    return {
        "ticket": ticket,
        "expiresAt": expires_at.isoformat() + "Z",
        "expiresInSeconds": int(REPORT_DOWNLOAD_TICKET_TTL.total_seconds()),
    }


def _consume_ticket(
    db: Session,
    ticket: str,
    current: datetime,
) -> Optional[EnterpriseReportDownloadTicket]:
    token_hash = _hash_ticket(ticket)
    updated = (
        db.query(EnterpriseReportDownloadTicket)
        .filter(
            EnterpriseReportDownloadTicket.TokenHash == token_hash,
            EnterpriseReportDownloadTicket.UsedAt.is_(None),
            EnterpriseReportDownloadTicket.ExpiresAt > current,
        )
        .update({"UsedAt": current}, synchronize_session=False)
    )
    db.commit()
    if updated != 1:
        return None
    return (
        db.query(EnterpriseReportDownloadTicket)
        .filter(EnterpriseReportDownloadTicket.TokenHash == token_hash)
        .first()
    )


def _published_public_definition(
    lookup: Optional[PublishedLookup],
    assessment_id: str,
) -> Optional[dict[str, Any]]:
    if lookup is None:
        return None
    try:
        definition = lookup(assessment_id)
    except Exception:
        return None
    return public_definition(definition) if isinstance(definition, dict) else None


def _report_item(
    row: AppAssessmentReport,
    published_lookup: Optional[PublishedLookup],
) -> dict[str, Any]:
    detail = report_detail(row, include_raw_answers=False)
    snapshot = detail.get("reportSnapshot") if isinstance(detail.get("reportSnapshot"), dict) else {}
    snapshot_assessment = snapshot.get("assessment") if isinstance(snapshot.get("assessment"), dict) else {}
    report_content = snapshot.get("reportContent") if isinstance(snapshot.get("reportContent"), dict) else {}
    result = detail.get("result")
    published = _published_public_definition(published_lookup, row.AssessmentId)

    # 与企业站结果页一致：按人口学计分方案计分时用快照里的计分结构，否则用当前发布版
    if scoring_variant_applied(result) or published is None:
        structure = report_structure(snapshot_assessment)
    else:
        structure = report_structure(published)
    disclaimer = (
        str(published.get("disclaimer") or "")
        if published is not None
        else str(report_content.get("disclaimer") or snapshot_assessment.get("disclaimer") or "")
    )
    subtitle = detail.get("assessmentSubtitle") or (
        str(published.get("subtitle") or published.get("description") or "企业专属量表")
        if published
        else ""
    )
    return {
        "publicId": row.PublicId,
        "assessmentId": row.AssessmentId,
        "assessmentTitle": detail.get("assessmentTitle") or row.AssessmentTitle or "",
        "assessmentSubtitle": subtitle,
        "resultSummary": detail.get("resultSummary") or "",
        "result": result if isinstance(result, dict) else None,
        "reportStructure": structure,
        "disclaimer": disclaimer,
    }


def redeem_report_download_ticket(
    db: Session,
    *,
    enterprise: dict[str, Any],
    ticket: str,
    published_lookup: Optional[PublishedLookup] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    code = str(ticket or "").strip()
    expired = ReportDownloadError("下载链接已失效或已使用，请回到原页面重新点击下载报告", status_code=410)
    if not _TICKET_RE.match(code):
        raise expired
    current = now or datetime.utcnow()
    row = _consume_ticket(db, code, current)
    if row is None or row.EnterpriseId != str(enterprise.get("id") or ""):
        raise expired

    person = (
        db.query(EnterpriseSitePersonnel)
        .filter(EnterpriseSitePersonnel.Id == row.PersonnelId)
        .first()
    )
    if person is None or str(person.EnterpriseId) != row.EnterpriseId:
        raise expired

    try:
        public_ids = json.loads(row.ReportPublicIdsJson or "[]")
    except (TypeError, json.JSONDecodeError):
        raise expired
    if not isinstance(public_ids, list):
        raise expired
    reports = _owned_reports(
        db,
        enterprise=enterprise,
        personnel_id=int(person.Id),
        public_ids=_normalize_public_ids([str(item) for item in public_ids]),
    )
    try:
        items = [_report_item(report, published_lookup) for report in reports]
    except AssessmentReportError as exc:
        raise ReportDownloadError("报告数据异常，暂时无法下载", status_code=500) from exc
    return {
        "siteName": str(enterprise.get("siteName") or ""),
        "companyName": str(enterprise.get("companyName") or ""),
        "reports": items,
    }
