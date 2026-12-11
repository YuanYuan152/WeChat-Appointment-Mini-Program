"""量表定义与计分结果的来访端可见范围。

风险维度（定义里的 ``riskDimension``、计分结果里的 ``risk``）只给管理端看：
所有面向来访者的接口（公开量表详情、企业站点量表、提交 / 查看报告）返回前都要经过这里，
管理端接口则直接使用完整数据。报告快照本身仍完整存库，只在输出时剥离。
人口学计分方案（``scoringVariants``，含各方案的风险规则）只在服务端计分时使用，同样不对外输出。
"""

from __future__ import annotations

from typing import Any

STAFF_ONLY_DEFINITION_FIELDS = ("riskDimension", "scoringVariants")
STAFF_ONLY_RESULT_FIELDS = ("risk",)
# 维度说明只给编辑人员看，来访端结果页不展示
STAFF_ONLY_DIMENSION_FIELDS = ("intro",)


def _has_staff_dimension_fields(dimensions: Any) -> bool:
    return isinstance(dimensions, list) and any(
        isinstance(item, dict) and any(field in item for field in STAFF_ONLY_DIMENSION_FIELDS)
        for item in dimensions
    )


def _public_dimensions(dimensions: Any) -> Any:
    if not _has_staff_dimension_fields(dimensions):
        return dimensions
    return [
        {key: value for key, value in item.items() if key not in STAFF_ONLY_DIMENSION_FIELDS}
        if isinstance(item, dict)
        else item
        for item in dimensions
    ]


def _public_source_reports(reports: Any) -> Any:
    if not isinstance(reports, list) or not any(
        isinstance(report, dict) and _has_staff_dimension_fields(report.get("dimensions"))
        for report in reports
    ):
        return reports
    return [
        {**report, "dimensions": _public_dimensions(report.get("dimensions"))}
        if isinstance(report, dict) and "dimensions" in report
        else report
        for report in reports
    ]


def public_definition(definition: Any) -> Any:
    """返回去掉仅管理端字段后的量表定义副本（浅拷贝，不修改入参）。"""
    if not isinstance(definition, dict):
        return definition
    has_staff_fields = any(field in definition for field in STAFF_ONLY_DEFINITION_FIELDS)
    dimensions = _public_dimensions(definition.get("dimensions"))
    source_reports = _public_source_reports(definition.get("sourceReports"))
    if (
        not has_staff_fields
        and dimensions is definition.get("dimensions")
        and source_reports is definition.get("sourceReports")
    ):
        return definition
    cleaned = {
        key: value
        for key, value in definition.items()
        if key not in STAFF_ONLY_DEFINITION_FIELDS
    }
    if "dimensions" in cleaned:
        cleaned["dimensions"] = dimensions
    if "sourceReports" in cleaned:
        cleaned["sourceReports"] = source_reports
    return cleaned


def public_result(result: Any) -> Any:
    """返回去掉风险维度后的计分结果副本（浅拷贝，不修改入参）。"""
    if not isinstance(result, dict):
        return result
    if not any(field in result for field in STAFF_ONLY_RESULT_FIELDS):
        return result
    return {
        key: value for key, value in result.items() if key not in STAFF_ONLY_RESULT_FIELDS
    }


def public_report_snapshot(snapshot: Any) -> Any:
    """报告快照里的定义和结果都要剥离风险信息。"""
    if not isinstance(snapshot, dict):
        return snapshot
    cleaned = dict(snapshot)
    if "assessment" in cleaned:
        cleaned["assessment"] = public_definition(cleaned["assessment"])
    if "result" in cleaned:
        cleaned["result"] = public_result(cleaned["result"])
    return cleaned
