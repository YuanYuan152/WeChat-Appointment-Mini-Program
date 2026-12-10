import type { AssessmentScoreResult } from "@/lib/api/types";

export function getResultSummary(result: AssessmentScoreResult): string {
  switch (result.type) {
    case "sum":
      return `${result.level}（${result.totalScore} 分）`;
    case "match":
      return result.title;
    case "dimension": {
      if (result.summary) return result.summary;
      const visible = result.dimensions.filter((d) => !d.hidden);
      const totalText = result.total
        ? typeof result.total.score === "number"
          ? `${result.total.title || "总分"} ${result.total.level}（${result.total.score} 分）`
          : `${result.total.title || "总分"} ${result.total.level}`.trim()
        : "";
      if (visible.length === 0) {
        return totalText || "已完成测评";
      }
      if (visible.length === 1) {
        const dim = visible[0];
        const single = `${dim.title}：${dim.level}`;
        return totalText ? `${totalText} · ${single}` : single;
      }
      const parts = visible.map((d) => `${d.title} ${d.level}`);
      if (totalText) parts.unshift(totalText);
      return parts.join(" · ");
    }
  }
}

export function formatReportTime(iso: string): string {
  const date = new Date(iso);
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "long",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
