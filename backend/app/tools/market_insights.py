"""Market statistics of a role from the job store (tools of the Career
Advisor Agent).

Three read-only tools over the crawled job posts, matched on the job title:

    levels   how the role's open jobs split across seniority levels and which
             skills each level asks for (the promotion path)
    salary   stated salaries per level, by currency and pay period
    trend    the role's share of all jobs posted each month

They count; they do not predict. Every number the Career Advisor quotes
about the market comes from them, and their caveats say how far the data
reaches: a few months of posts, salaries stated on a minority of posts, a
level often not stated. The agent's LLM decides which of them to run and
for which role.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from app.schemas.recommendation import (
    LevelShare,
    MarketOutlook,
    MonthDemand,
    SalaryBand,
    TrendDirection,
)
from app.tools.cv_search import fold

MarketCheck = Literal["levels", "salary", "trend"]

LEVEL_ORDER = (
    "intern",
    "fresher",
    "junior",
    "middle",
    "senior",
    "lead",
    "manager",
    "director",
)
ENTRY_LEVELS = ("intern", "fresher", "junior")
UNKNOWN_LEVEL = "unknown"
TOP_SKILLS = 6
MAX_TERMS = 4
# A salary band needs this many posts.
MIN_SALARY_JOBS = 3
MAX_SALARY_BANDS = 8
# Months with fewer posts in the whole store are left out of the trend.
MIN_MONTH_TOTAL = 100
# A role with fewer posts in the trend has no direction.
MIN_TREND_JOBS = 20
# Later share / earlier share beyond this ratio counts as a change.
TREND_RATIO = 1.25
TREND_MONTHS = 12

# Words that name a level, not a role: the levels are what the tools break
# the role down by.
LEVEL_WORDS = frozenset(
    {
        "intern",
        "internship",
        "fresher",
        "junior",
        "jr",
        "middle",
        "mid",
        "senior",
        "sr",
        "principal",
        "staff",
    }
)
# Vietnamese role names -> how job titles write them.
ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "ky su du lieu": ("data engineer",),
    "phan tich du lieu": ("data analyst",),
    "chuyen vien phan tich du lieu": ("data analyst",),
    "khoa hoc du lieu": ("data scientist",),
    "nha khoa hoc du lieu": ("data scientist",),
    "lap trinh vien": ("developer",),
    "ky su phan mem": ("software engineer",),
    "kiem thu": ("tester", "qa"),
    "kiem thu phan mem": ("tester", "qa"),
    "phan tich nghiep vu": ("business analyst",),
    "quan tri he thong": ("system administrator",),
    "thiet ke ui/ux": ("ui/ux designer",),
}
# Vietnamese role nouns put before the field -> the English noun after it
# ("lập trình viên Java" -> "java developer").
VI_ROLE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("lap trinh vien ", "developer"),
    ("ky su ", "engineer"),
    ("chuyen vien ", ""),
)
# Job titles use these role nouns interchangeably.
ROLE_NOUNS: dict[str, tuple[str, ...]] = {
    "developer": ("engineer",),
    "engineer": ("developer",),
}

TREND_LABELS: dict[TrendDirection, str] = {
    "up": "tăng",
    "down": "giảm",
    "flat": "đi ngang",
    "unknown": "chưa đủ dữ liệu để kết luận",
}
LEVEL_NAMES = {"all": "mọi cấp bậc", UNKNOWN_LEVEL: "không ghi cấp bậc"}
PERIOD_LABELS = {"annual": "năm", "monthly": "tháng", "hourly": "giờ"}


@dataclass(frozen=True)
class LevelCount:
    level: str
    jobs: int
    # Skills the level's posts ask for, most requested first.
    skills: Sequence[tuple[str, int]] = ()


@dataclass(frozen=True)
class SalaryRows:
    bands: Sequence[SalaryBand]
    # Posts of the role that state a salary.
    stated: int


@dataclass(frozen=True)
class MonthCount:
    month: str
    jobs: int
    total: int


class MarketStats(Protocol):
    """Counts over the job store (``PostgresMarketStats``). ``patterns`` are
    case-insensitive regexes on the job title; a job matches any of them."""

    async def level_counts(self, patterns: Sequence[str]) -> list[LevelCount]: ...

    async def salary_bands(
        self, patterns: Sequence[str], *, min_jobs: int
    ) -> SalaryRows: ...

    async def monthly_counts(
        self, patterns: Sequence[str], *, since: datetime
    ) -> list[MonthCount]: ...


def role_terms(role: str) -> list[str]:
    """Title keywords for a role: the role without level words, the English
    title for a Vietnamese name, and the other role noun (developer and
    engineer are used interchangeably)."""
    words = [
        word
        for word in re.split(r"[\s,;()]+", fold(role))
        if word and word not in LEVEL_WORDS
    ]
    base = " ".join(words)
    for phrase in ("thuc tap sinh", "thuc tap"):
        base = base.replace(phrase, " ")
    base = re.sub(r"\s+", " ", base).strip()
    if len(base) < 2:
        return []
    if base not in ROLE_ALIASES:
        for prefix, noun in VI_ROLE_PREFIXES:
            if base.startswith(prefix) and len(base) > len(prefix) + 1:
                base = f"{base[len(prefix):]} {noun}".strip()
                break
    terms = list(ROLE_ALIASES.get(base, (base,)))
    for noun, others in ROLE_NOUNS.items():
        for term in list(terms):
            if term == noun or term.endswith(" " + noun):
                head = term[: len(term) - len(noun)]
                terms.extend(f"{head}{other}".strip() for other in others)
    unique = list(dict.fromkeys(term for term in terms if len(term) >= 2))
    return unique[:MAX_TERMS]


def role_label(role: str) -> str:
    """The role as the user or the agent named it, without level words."""
    words = [word for word in role.split() if fold(word).strip(",;()") not in LEVEL_WORDS]
    return " ".join(words or role.split())[:150]


def title_patterns(terms: Sequence[str]) -> list[str]:
    """Case-insensitive PostgreSQL regexes: the term as whole words, so "IT"
    matches "IT Support" but not "Digital", and "java developer" does not
    match "javascript developer"."""
    patterns = []
    for term in terms:
        escaped = re.sub(r"([\\.^$|?*+()\[\]{}])", r"\\\1", term)
        escaped = r"\s+".join(escaped.split())
        patterns.append(f"(^|[^[:alnum:]]){escaped}($|[^[:alnum:]])")
    return patterns


def trend_direction(months: Sequence[MonthDemand]) -> TrendDirection:
    """Compare the role's share of posts in the later half of the months
    with the earlier half (pooled, so a small month weighs less)."""
    if len(months) < 3 or sum(item.jobs for item in months) < MIN_TREND_JOBS:
        return "unknown"
    half = len(months) // 2
    earlier, later = months[:half], months[-half:]
    earlier_total = sum(item.total for item in earlier)
    later_total = sum(item.total for item in later)
    if not earlier_total or not later_total:
        return "unknown"
    earlier_share = sum(item.jobs for item in earlier) / earlier_total
    later_share = sum(item.jobs for item in later) / later_total
    if earlier_share == 0:
        return "up" if later_share > 0 else "unknown"
    ratio = later_share / earlier_share
    if ratio >= TREND_RATIO:
        return "up"
    if ratio <= 1 / TREND_RATIO:
        return "down"
    return "flat"


def money(value: float) -> str:
    return f"{round(value):,}".replace(",", ".")


def percent(value: float) -> str:
    return f"{value * 100:.1f}%".replace(".", ",")


def band_label(band: SalaryBand) -> str:
    period = PERIOD_LABELS.get(band.period, band.period)
    return (
        f"{band.currency}/{period}: trung vị {money(band.median)} "
        f"({money(band.p25)}–{money(band.p75)}, {band.jobs} tin)"
    )


def add_caveat(outlook: MarketOutlook, caveat: str) -> None:
    if caveat not in outlook.caveats and len(outlook.caveats) < 8:
        outlook.caveats.append(caveat)


class MarketInsights:
    def __init__(
        self,
        stats: MarketStats,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._stats = stats
        self._now = now

    @staticmethod
    def outlook(role: str) -> MarketOutlook:
        return MarketOutlook(role=role_label(role) or "?", terms=role_terms(role))

    @staticmethod
    def has_data(outlook: MarketOutlook) -> bool:
        return outlook.jobs > 0

    async def check(self, kind: MarketCheck, outlook: MarketOutlook) -> str:
        """Run one tool for the role and return what it found, in
        Vietnamese, for the agent to read. Fills ``outlook``."""
        if kind == "levels":
            text = await self._levels(outlook)
        elif kind == "salary":
            text = await self._salary(outlook)
        else:
            text = await self._trend(outlook)
        outlook.checked.append(kind)
        return text

    # ------------------------------------------------------------------
    async def _levels(self, outlook: MarketOutlook) -> str:
        counts = await self._stats.level_counts(title_patterns(outlook.terms))
        total = sum(item.jobs for item in counts)
        unknown = sum(item.jobs for item in counts if item.level == UNKNOWN_LEVEL)
        known = [item for item in counts if item.level != UNKNOWN_LEVEL and item.jobs]
        known_total = sum(item.jobs for item in known)
        rank = {level: index for index, level in enumerate(LEVEL_ORDER)}
        known.sort(key=lambda item: rank.get(item.level, len(LEVEL_ORDER)))
        outlook.jobs = max(outlook.jobs, total)
        outlook.unknown_level = unknown
        outlook.levels = [
            LevelShare(
                level=item.level,
                jobs=item.jobs,
                share=round(item.jobs / known_total, 4) if known_total else 0.0,
                top_skills=self._top_skills(item.skills),
            )
            for item in known
        ]
        if not total:
            add_caveat(
                outlook,
                f"Không có tin tuyển dụng nào có tiêu đề khớp “{outlook.role}”.",
            )
            return f"Không có tin nào có tiêu đề khớp {', '.join(outlook.terms)}."
        self._sample_caveats(outlook)
        if unknown / total > 0.2:
            add_caveat(outlook, f"{unknown}/{total} tin không ghi cấp bậc.")
        entry = sum(item.jobs for item in known if item.level in ENTRY_LEVELS)
        if known_total and entry / known_total < 0.1:
            add_caveat(
                outlook,
                f"Chỉ {entry} tin cho intern/fresher/junior, số liệu cho người "
                "mới vào nghề còn mỏng.",
            )
        lines = [
            f"{outlook.role}: {total} tin (khớp tiêu đề: {', '.join(outlook.terms)}); "
            f"{known_total} tin ghi cấp bậc, {unknown} tin không ghi."
        ]
        for level in outlook.levels:
            skills = ", ".join(level.top_skills) or "không rõ kỹ năng"
            lines.append(
                f"- {level.level}: {level.jobs} tin ({percent(level.share)}); "
                f"kỹ năng hay gặp: {skills}"
            )
        return "\n".join(lines)

    async def _salary(self, outlook: MarketOutlook) -> str:
        rows = await self._stats.salary_bands(
            title_patterns(outlook.terms), min_jobs=MIN_SALARY_JOBS
        )
        rank = {level: index for index, level in enumerate(("all", *LEVEL_ORDER))}
        bands = sorted(
            rows.bands,
            key=lambda band: (rank.get(band.level, 99), -band.jobs),
        )
        outlook.salaries = list(bands[:MAX_SALARY_BANDS])
        if not rows.stated:
            add_caveat(outlook, "Không có tin nào của vị trí này ghi lương.")
            return "Không có tin nào của vị trí này ghi lương."
        jobs = f"/{outlook.jobs}" if outlook.jobs else ""
        add_caveat(
            outlook,
            f"Chỉ {rows.stated}{jobs} tin ghi lương; lương tách theo tiền tệ và "
            "kỳ trả, không quy đổi.",
        )
        overall = [band for band in outlook.salaries if band.level == "all"]
        vnd = sum(band.jobs for band in overall if band.currency == "VND")
        if sum(band.jobs for band in overall) and vnd * 2 < sum(
            band.jobs for band in overall
        ):
            add_caveat(
                outlook,
                "Phần lớn tin có lương là tin quốc tế (không phải VND), "
                "không phản ánh mức lương tại Việt Nam.",
            )
        if not outlook.salaries:
            return (
                f"{rows.stated} tin ghi lương nhưng không nhóm (cấp bậc, tiền tệ, "
                f"kỳ trả) nào có từ {MIN_SALARY_JOBS} tin trở lên."
            )
        lines = [f"Lương {outlook.role} ({rows.stated} tin ghi lương):"]
        for band in outlook.salaries:
            level = LEVEL_NAMES.get(band.level, band.level)
            lines.append(f"- {level}, {band_label(band)}")
        return "\n".join(lines)

    async def _trend(self, outlook: MarketOutlook) -> str:
        since = self._now() - timedelta(days=31 * TREND_MONTHS)
        counts = await self._stats.monthly_counts(
            title_patterns(outlook.terms), since=since
        )
        usable = [item for item in counts if item.total >= MIN_MONTH_TOTAL]
        if not any(item.jobs for item in usable):
            add_caveat(outlook, "Chưa có đủ tin theo tháng để xem xu hướng.")
            return (
                f"Không có tin nào có tiêu đề khớp {', '.join(outlook.terms)} "
                "trong các tháng có dữ liệu."
            )
        outlook.trend = [
            MonthDemand(
                month=item.month,
                jobs=item.jobs,
                total=item.total,
                share=round(item.jobs / item.total, 5),
            )
            for item in usable
        ]
        direction = trend_direction(outlook.trend)
        outlook.trend_direction = direction
        outlook.window = [outlook.trend[0].month, outlook.trend[-1].month]
        outlook.jobs = max(outlook.jobs, sum(item.jobs for item in outlook.trend))
        months = len(outlook.trend)
        add_caveat(
            outlook,
            f"Dữ liệu chỉ gồm {months} tháng ({outlook.window[0]} đến "
            f"{outlook.window[1]}): thấy được xu hướng ngắn hạn, không đủ để dự "
            "báo nhiều năm tới.",
        )
        if any(item.jobs < 10 for item in outlook.trend):
            add_caveat(
                outlook,
                "Có tháng chỉ vài tin của vị trí này nên tỷ lệ theo tháng dễ dao động.",
            )
        self._sample_caveats(outlook)
        lines = [f"Tỷ lệ tin {outlook.role} trên tổng tin đăng mỗi tháng:"]
        lines.extend(
            f"- {item.month}: {percent(item.share)} ({item.jobs}/{item.total})"
            for item in outlook.trend
        )
        lines.append(f"Xu hướng {months} tháng: {TREND_LABELS[direction]}.")
        return "\n".join(lines)

    @staticmethod
    def _top_skills(skills: Sequence[tuple[str, int]]) -> list[str]:
        merged: dict[str, int] = {}
        labels: dict[str, str] = {}
        for skill, jobs in skills:
            key = fold(skill).strip()
            if not key:
                continue
            labels.setdefault(key, skill)
            merged[key] = merged.get(key, 0) + jobs
        ranked = sorted(merged, key=lambda key: merged[key], reverse=True)
        return [labels[key] for key in ranked[:TOP_SKILLS]]

    @staticmethod
    def _sample_caveats(outlook: MarketOutlook) -> None:
        if 0 < outlook.jobs < 30:
            add_caveat(
                outlook,
                f"Chỉ {outlook.jobs} tin khớp vị trí này, số liệu chỉ để tham khảo.",
            )


def outlook_note(outlook: MarketOutlook) -> str:
    """One compact line of the numbers, for the plan writer and the reply."""
    parts = [f"{outlook.role}: {outlook.jobs} tin"]
    if outlook.levels:
        parts.append(
            "cấp bậc "
            + ", ".join(
                f"{level.level} {percent(level.share)}" for level in outlook.levels
            )
        )
        senior = [
            level
            for level in outlook.levels
            if level.level in ("senior", "lead", "manager") and level.top_skills
        ]
        if senior:
            parts.append(
                f"tin {senior[0].level} hay đòi hỏi " + ", ".join(senior[0].top_skills[:5])
            )
    overall = [band for band in outlook.salaries if band.level == "all"]
    if overall:
        parts.append("lương " + "; ".join(band_label(band) for band in overall[:2]))
    if outlook.trend:
        first, last = outlook.trend[0], outlook.trend[-1]
        parts.append(
            f"tỷ lệ tin {first.month} {percent(first.share)} → {last.month} "
            f"{percent(last.share)}, xu hướng "
            + TREND_LABELS[outlook.trend_direction or "unknown"]
        )
    return "; ".join(parts) + "."
