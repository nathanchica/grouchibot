import re
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from lark import Token, UnexpectedInput

from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    ALL_WEEKDAYS,
    AVAILABILITY_SLOT_MINUTES,
    MINUTES_PER_DAY,
    NOON_MINUTE,
    WEEKDAYS,
    WEEKEND_DAYS,
    MinuteRange,
    Weekday,
)
from utils.text import strip_unsafe_chars
from utils.validation import require_positive_int, require_strict_int

Meridiem = Literal["am", "pm"]

DAY_ALIAS_MAP: Final[dict[str, Weekday]] = {
    "mo": Weekday.MON,
    "mon": Weekday.MON,
    "monday": Weekday.MON,
    "mondays": Weekday.MON,
    "tu": Weekday.TUE,
    "tue": Weekday.TUE,
    "tues": Weekday.TUE,
    "tuesday": Weekday.TUE,
    "tuesdays": Weekday.TUE,
    "we": Weekday.WED,
    "wed": Weekday.WED,
    "weds": Weekday.WED,
    "wednesday": Weekday.WED,
    "wednesdays": Weekday.WED,
    "th": Weekday.THU,
    "thu": Weekday.THU,
    "thur": Weekday.THU,
    "thurs": Weekday.THU,
    "thursday": Weekday.THU,
    "thursdays": Weekday.THU,
    "fr": Weekday.FRI,
    "fri": Weekday.FRI,
    "friday": Weekday.FRI,
    "fridays": Weekday.FRI,
    "sa": Weekday.SAT,
    "sat": Weekday.SAT,
    "saturday": Weekday.SAT,
    "saturdays": Weekday.SAT,
    "su": Weekday.SUN,
    "sun": Weekday.SUN,
    "sunday": Weekday.SUN,
    "sundays": Weekday.SUN,
}

DAY_GROUP_MAP: Final[dict[str, tuple[Weekday, ...]]] = {
    "weekday": WEEKDAYS,
    "weekdays": WEEKDAYS,
    "weekend": WEEKEND_DAYS,
    "weekends": WEEKEND_DAYS,
    "daily": ALL_WEEKDAYS,
    "everyday": ALL_WEEKDAYS,
    "every day": ALL_WEEKDAYS,
    "all": ALL_WEEKDAYS,
    "all week": ALL_WEEKDAYS,
    "all days": ALL_WEEKDAYS,
}


def _build_day_pattern_alts(*, include_plurals: bool) -> str:
    aliases = (alias for alias in DAY_ALIAS_MAP if include_plurals or not alias.endswith("days"))
    return "|".join(
        alias if alias.endswith(("day", "days")) else rf"{alias}\.?" for alias in sorted(aliases, key=len, reverse=True)
    )


DAY_PATTERN_ALTS: Final[str] = _build_day_pattern_alts(include_plurals=True)
SINGULAR_DAY_PATTERN_ALTS: Final[str] = _build_day_pattern_alts(include_plurals=False)

TWENTY_FOUR_SEVEN_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])24[ \t]*\/[ \t]*7(?![A-Za-z0-9])/i"
ALL_DAY_PATTERN: Final[str] = (
    r"/(?<![A-Za-z0-9])(?:all(?:[ \t]+|-)?day|any[ \t]*time|24[ \t]*(?:hrs?|hours?|h))(?![A-Za-z0-9])/i"
)
UNAVAILABLE_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])(?:unavailable|off|none|busy|closed)(?![A-Za-z0-9])/i"
# Negative lookahead avoids matching "all" out of "all-day" or "all day".
DAY_GROUP_PATTERN: Final[str] = (
    r"/(?<![A-Za-z0-9])(?:weekdays?|weekends?|every[ \t]+day|everyday|daily"
    r"|all[ \t]+week|all[ \t]+days|all(?!(?:[ \t]+|-)day(?![A-Za-z0-9])))(?![A-Za-z0-9])/i"
)
TIME_WORD_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])(?:noon|midnight)(?![A-Za-z0-9])/i"
# Allow a trailing sentence period (e.g. "5pm.") while still rejecting incomplete forms like "6 a.m".
TIME_12H_PATTERN: Final[str] = (
    r"/(?<![A-Za-z0-9])\d+(?::\d{2})?[ \t]*(?:a\.m\.|p\.m\.|(?:am|pm|a|p)(?!\.[A-Za-z]))(?![A-Za-z0-9])/i"
)
TIME_COLON_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])\d+:\d{2}(?![A-Za-z0-9])/i"
RANGE_SEP_PATTERN: Final[str] = (
    r"/[-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d~]"
    r"|(?<![A-Za-z0-9])(?:through|thru|to|until|till|til)(?![A-Za-z0-9])/i"
)
FROM_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])from(?![A-Za-z0-9])/i"
BETWEEN_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])between(?![A-Za-z0-9])/i"
ON_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])on(?![A-Za-z0-9])/i"
EVERY_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])every(?![A-Za-z0-9])/i"
STARTING_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])starting(?:[ \t]+at)?(?![A-Za-z0-9])/i"
AT_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])at(?![A-Za-z0-9])/i"
AND_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])and(?![A-Za-z0-9])/i"

# Strip bullet markers ("- ", "*", "•") before non-separator text while keeping "+" for special-hours add mode.
_BULLET_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[-\u2010-\u2015\u2212\uff0d][ \t]+|[*•][ \t]*)(?=[^ \t,;])"
)

_TIME_12H_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\d+)(?::(\d{2}))?[ \t]*(a\.m\.|p\.m\.|am|pm|a|p)$",
    re.IGNORECASE,
)
_TIME_COLON_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+):(\d{2})$")


@dataclass(frozen=True, slots=True)
class RuleSegment:
    """Single semicolon-delimited rule slice tied to its original 1-based physical line."""

    line_number: int
    raw_line: str
    text: str


@dataclass(frozen=True, slots=True)
class Time12h:
    """Parsed 12-hour clock token (e.g. `6pm`, `6:30 p.m.`)."""

    raw: str
    hour: int
    minute: int
    meridiem: Meridiem
    hour_digits: int


@dataclass(frozen=True, slots=True)
class TimeColon:
    """Parsed colon-separated clock token without meridiem (e.g. `18:30`, `6:30`)."""

    raw: str
    hour: int
    minute: int
    has_leading_zero: bool
    hour_digits: int


@dataclass(frozen=True, slots=True)
class TimeBare:
    """Parsed bare integer hour token (e.g. `6`, `12`)."""

    raw: str
    hour: int
    has_leading_zero: bool
    hour_digits: int


@dataclass(frozen=True, slots=True)
class TimeWord:
    """Parsed named clock word (`noon`, `midnight`, `12 noon`, `12:00 midnight`)."""

    raw: str
    minute_of_day: int
    is_valid: bool = True


TimeAtom = Time12h | TimeColon | TimeBare | TimeWord
TIME_ATOM_TYPES: Final[tuple[type[TimeAtom], ...]] = (Time12h, TimeColon, TimeBare, TimeWord)


@dataclass(frozen=True, slots=True)
class TimeRange:
    """Parsed `<start> - <end>` clock range AST node."""

    start: TimeAtom
    end: TimeAtom


@dataclass(frozen=True, slots=True)
class IncompleteTimeRange:
    """Parsed incomplete clock range AST node (single time or dangling separator)."""

    atom: TimeAtom


TimeRangeItem = TimeRange | IncompleteTimeRange


def clean_schedule_text(*, raw_text: str) -> str:
    """Normalizes line endings, removes unsafe/ZWJ chars, and converts Unicode Zs spaces to ASCII spaces."""
    cleaned = strip_unsafe_chars(text=raw_text).replace("\r\n", "\n").replace("\r", "\n")
    normalized_chars: list[str] = []
    for ch in cleaned:
        # strip_unsafe_chars preserves U+200D (ZWJ) for composite emojis; drop it for schedule text.
        if ch == "\u200d":
            continue
        if unicodedata.category(ch) == "Zs":
            normalized_chars.append(" ")
        else:
            normalized_chars.append(ch)
    return "".join(normalized_chars)


def extract_rule_segments(
    *,
    cleaned_text: str,
) -> tuple[list[RuleSegment], tuple[int, str] | None]:
    """Splits cleaned multiline schedule text on newlines and semicolons while tracking line metadata."""
    segments: list[RuleSegment] = []
    first_nonempty_line: tuple[int, str] | None = None

    for line_number, physical_line in enumerate(cleaned_text.split("\n"), start=1):
        stripped_line = physical_line.strip()
        if not stripped_line:
            continue
        if first_nonempty_line is None:
            first_nonempty_line = (line_number, stripped_line)
        # Remove a single pasted list bullet while preserving raw_line for diagnostics.
        line_body = _BULLET_PREFIX_RE.sub("", stripped_line)
        for piece in line_body.split(";"):
            rule_text = piece.rstrip(" \t,").strip()
            if rule_text:
                segments.append(RuleSegment(line_number=line_number, raw_line=stripped_line, text=rule_text))

    return segments, first_nonempty_line


def normalize_weekday_token(*, text: str) -> Weekday:
    """Normalizes a weekday lexeme (e.g. `Mon.`, `Thurs`) to its `Weekday` enum value."""
    key = text.strip().rstrip(".").lower()
    return DAY_ALIAS_MAP[key]


def prepare_schedule_segments(
    *,
    raw_text: str,
    allow_empty: bool = True,
    max_length: int,
) -> list[RuleSegment]:
    """Validates length, cleans text, and extracts semicolon/line rule segments."""
    max_len = require_positive_int(value=max_length, name="max_length")
    if len(raw_text) > max_len:
        raise AvailabilityError.input_too_long(max_length=max_len, actual_length=len(raw_text))

    cleaned = clean_schedule_text(raw_text=raw_text)
    if not cleaned.strip():
        if allow_empty:
            return []
        raise AvailabilityError.invalid_schedule(
            issues=(
                AvailabilityParseIssue(
                    line_number=1,
                    raw_line="",
                    code=AvailabilityParseIssueCode.EMPTY_RULE,
                ),
            )
        )

    segments, first_nonempty_line = extract_rule_segments(cleaned_text=cleaned)
    if not segments:
        assert first_nonempty_line is not None
        line_num, line_raw = first_nonempty_line
        raise AvailabilityError.invalid_schedule(
            issues=(
                AvailabilityParseIssue(
                    line_number=line_num,
                    raw_line=line_raw,
                    code=AvailabilityParseIssueCode.EMPTY_RULE,
                ),
            )
        )
    return segments


def extract_syntax_error_token(*, rule_text: str, err: UnexpectedInput) -> str | None:
    """Extracts the offending token or slice from a Lark `UnexpectedInput` exception."""
    token = getattr(err, "token", None)
    if isinstance(token, Token) and token.type != "$END" and token.value.strip():
        return token.value.strip()

    column = getattr(err, "column", None)
    if isinstance(column, int) and column >= 1:
        idx = min(column - 1, max(len(rule_text) - 1, 0))
        tail = rule_text[idx:].strip()
        if tail:
            return tail.split(maxsplit=1)[0]
    return rule_text.strip() or None


def parse_time_12h_token(*, raw: str) -> Time12h:
    """Converts a raw `TIME_12H` lexeme into a `Time12h` AST node."""
    stripped = raw.strip()
    match = _TIME_12H_RE.match(stripped)
    if match is None:  # pragma: no cover - guaranteed by TIME_12H terminal regex
        raise ValueError(f"Unexpected TIME_12H token: {stripped!r}")
    hour_str = match.group(1)
    hour = int(hour_str)
    minute = int(match.group(2)) if match.group(2) is not None else 0
    meridiem_raw = match.group(3).lower().replace(".", "")
    meridiem: Meridiem = "am" if meridiem_raw.startswith("a") else "pm"
    return Time12h(
        raw=stripped,
        hour=hour,
        minute=minute,
        meridiem=meridiem,
        hour_digits=len(hour_str),
    )


def parse_time_colon_token(*, raw: str) -> TimeColon:
    """Converts a raw `TIME_COLON` lexeme into a `TimeColon` AST node."""
    stripped = raw.strip()
    match = _TIME_COLON_RE.match(stripped)
    if match is None:  # pragma: no cover - guaranteed by TIME_COLON terminal regex
        raise ValueError(f"Unexpected TIME_COLON token: {stripped!r}")
    hour_str = match.group(1)
    hour_digits = len(hour_str)
    return TimeColon(
        raw=stripped,
        hour=int(hour_str),
        minute=int(match.group(2)),
        has_leading_zero=hour_digits >= 2 and hour_str.startswith("0"),
        hour_digits=hour_digits,
    )


def parse_time_bare_token(*, raw: str) -> TimeBare:
    """Converts a raw bare integer hour lexeme into a `TimeBare` AST node."""
    stripped = raw.strip()
    hour_digits = len(stripped)
    return TimeBare(
        raw=stripped,
        hour=int(stripped),
        has_leading_zero=hour_digits >= 2 and stripped.startswith("0"),
        hour_digits=hour_digits,
    )


def parse_time_word_token(*, raw: str) -> TimeWord:
    """Converts `noon` or `midnight` into a `TimeWord` AST node."""
    stripped = raw.strip()
    minute = NOON_MINUTE if stripped.lower() == "noon" else 0
    return TimeWord(raw=stripped, minute_of_day=minute)


def parse_prefixed_time_word_tokens(*, prefix_raw: str, word_raw: str) -> TimeWord:
    """Converts `<hour> noon|midnight` into a `TimeWord`, flagging prefixes other than `12` or `12:00`."""
    prefix = prefix_raw.strip()
    word = word_raw.strip()
    minute = NOON_MINUTE if word.lower() == "noon" else 0
    return TimeWord(
        raw=f"{prefix} {word}",
        minute_of_day=minute,
        is_valid=prefix in {"12", "12:00"},
    )


def time_12h_to_minutes(*, hour: int, minute: int, meridiem: Meridiem) -> int:
    """Converts 12-hour clock components to minutes since midnight (`0..1410`)."""
    hour_mod = 0 if hour == 12 else hour
    base = 0 if meridiem == "am" else NOON_MINUTE
    return base + hour_mod * 60 + minute


def _format_suggested_start(*, atom: TimeColon | TimeBare, meridiem: Meridiem) -> str:
    if isinstance(atom, TimeBare):
        return f"{atom.hour}{meridiem}"
    return f"{atom.hour}:{atom.minute:02d}{meridiem}"


def validate_time_atom_syntax(
    *,
    atom: TimeAtom,
    is_start: bool,
    line_number: int,
    raw_line: str,
    require_slot_granularity: bool = True,
) -> AvailabilityParseIssue | None:
    """Validates clock value ranges, `24:00` start prohibition, and optional 30-minute granularity."""
    if isinstance(atom, TimeWord):
        if not atom.is_valid:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        return None

    if isinstance(atom, Time12h):
        if atom.hour_digits > 2 or not (1 <= atom.hour <= 12) or not (0 <= atom.minute <= 59):
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if require_slot_granularity and atom.minute % AVAILABILITY_SLOT_MINUTES != 0:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_GRANULARITY,
                token=atom.raw,
            )
        return None

    if isinstance(atom, TimeColon):
        if atom.hour_digits > 2:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if atom.hour == 24 and atom.minute == 0:
            if is_start:
                return AvailabilityParseIssue(
                    line_number=line_number,
                    raw_line=raw_line,
                    code=AvailabilityParseIssueCode.INVALID_START_2400,
                    token=atom.raw,
                )
            return None
        if atom.hour > 23 or atom.minute > 59:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if require_slot_granularity and atom.minute % AVAILABILITY_SLOT_MINUTES != 0:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_GRANULARITY,
                token=atom.raw,
            )
        return None

    if atom.hour_digits > 2 or atom.hour > 24:
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
            token=atom.raw,
        )
    return None


def _can_inherit_meridiem(*, start: TimeAtom, end: TimeAtom) -> bool:
    if not isinstance(end, Time12h):
        return False
    return isinstance(start, (TimeBare, TimeColon)) and 1 <= start.hour <= 12 and not start.has_leading_zero


def atom_to_minutes(*, atom: Time12h | TimeColon | TimeWord) -> int:
    """Converts a validated non-bare time atom to minutes since midnight (`0..1440`)."""
    if isinstance(atom, TimeWord):
        return atom.minute_of_day
    if isinstance(atom, Time12h):
        return time_12h_to_minutes(hour=atom.hour, minute=atom.minute, meridiem=atom.meridiem)
    return atom.hour * 60 + atom.minute


def resolve_time_atom_to_minutes(
    *,
    atom: TimeAtom,
    is_start: bool,
    line_number: int,
    raw_line: str,
    require_slot_granularity: bool = True,
) -> int | AvailabilityParseIssue:
    """Validates a standalone time atom (requiring meridiem or `:MM`) and resolves minute-of-day."""
    issue = validate_time_atom_syntax(
        atom=atom,
        is_start=is_start,
        line_number=line_number,
        raw_line=raw_line,
        require_slot_granularity=require_slot_granularity,
    )
    if issue is not None:
        return issue
    if isinstance(atom, TimeBare):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.MISSING_MERIDIEM,
            token=atom.raw,
        )
    return atom_to_minutes(atom=atom)


def resolve_time_range(
    *,
    node: TimeRangeItem,
    line_number: int,
    raw_line: str,
) -> MinuteRange | AvailabilityParseIssue:
    """Validates and resolves a `TimeRangeItem` into `(start_minute, end_minute)` or a diagnostic issue."""
    if isinstance(node, IncompleteTimeRange):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE,
            token=node.atom.raw,
        )

    start_issue = validate_time_atom_syntax(
        atom=node.start,
        is_start=True,
        line_number=line_number,
        raw_line=raw_line,
    )
    if start_issue is not None:
        return start_issue

    end_issue = validate_time_atom_syntax(
        atom=node.end,
        is_start=False,
        line_number=line_number,
        raw_line=raw_line,
    )
    if end_issue is not None:
        return end_issue

    start = node.start
    end = node.end

    if _can_inherit_meridiem(start=start, end=end):
        assert isinstance(end, Time12h)
        assert isinstance(start, (TimeBare, TimeColon))
        start_minute_part = 0 if isinstance(start, TimeBare) else start.minute
        start_min = time_12h_to_minutes(hour=start.hour, minute=start_minute_part, meridiem=end.meridiem)
        end_min = time_12h_to_minutes(hour=end.hour, minute=end.minute, meridiem=end.meridiem)
        if start_min < end_min:
            return (start_min, end_min)

        if start_min == 0 and end_min == 0:
            suggested_range: str | None = None
        else:
            opposite: Meridiem = "pm" if end.meridiem == "am" else "am"
            suggested_start = _format_suggested_start(atom=start, meridiem=opposite)
            suggested_range = f"{suggested_start}-{end.raw}"

        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
            start_token=start.raw,
            end_token=end.raw,
            suggested_range=suggested_range,
        )

    if isinstance(start, TimeBare):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.MISSING_MERIDIEM,
            token=start.raw,
        )
    if isinstance(end, TimeBare):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.MISSING_MERIDIEM,
            token=end.raw,
        )

    start_min = atom_to_minutes(atom=start)
    end_min = atom_to_minutes(atom=end)

    return finalize_minute_range(
        start_minute=start_min,
        end_minute=end_min,
        start_token=start.raw,
        end_token=end.raw,
        line_number=line_number,
        raw_line=raw_line,
    )


def finalize_minute_range(
    *,
    start_minute: int,
    end_minute: int,
    start_token: str,
    end_token: str,
    line_number: int,
    raw_line: str,
) -> MinuteRange | AvailabilityParseIssue:
    """Normalizes full-day midnight endpoints (`0..0`/`0..1440`) and rejects non-midnight zero-length ranges."""
    if start_minute == 0 and end_minute in {0, MINUTES_PER_DAY}:
        return (0, MINUTES_PER_DAY)

    if start_minute == end_minute:
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.ZERO_LENGTH_RANGE,
            start_token=start_token,
            end_token=end_token,
        )

    return (start_minute, end_minute)


class TimeAtomTransformerMixin:
    """Shared Lark transformer methods for clock atoms and basic time ranges."""

    def time_12h(self, items: list[Token]) -> Time12h:
        return parse_time_12h_token(raw=items[0].value)

    def time_colon(self, items: list[Token]) -> TimeColon:
        return parse_time_colon_token(raw=items[0].value)

    def time_bare(self, items: list[Token]) -> TimeBare:
        return parse_time_bare_token(raw=items[0].value)

    def time_word(self, items: list[Token]) -> TimeWord:
        return parse_time_word_token(raw=items[0].value)

    def prefixed_time_word(self, items: list[Token]) -> TimeWord:
        return parse_prefixed_time_word_tokens(prefix_raw=items[0].value, word_raw=items[1].value)

    def time_range(self, items: list[object]) -> TimeRange:
        start = items[0]
        end = items[2]
        assert isinstance(start, TIME_ATOM_TYPES)
        assert isinstance(end, TIME_ATOM_TYPES)
        return TimeRange(start=start, end=end)

    def incomplete_time_range(self, items: list[object]) -> IncompleteTimeRange:
        atom = items[0]
        assert isinstance(atom, TIME_ATOM_TYPES)
        return IncompleteTimeRange(atom=atom)


def format_minute_12h(*, minute: int) -> str:
    """Formats a minute-of-day integer (`0..1440`) as `H:MM AM/PM` (`0` and `1440` -> `12:00 AM`)."""
    minute_int = require_strict_int(value=minute, name="minute")
    if not (0 <= minute_int <= MINUTES_PER_DAY):
        raise ValueError(f"minute must be in 0..{MINUTES_PER_DAY}, got {minute_int!r}")
    if minute_int in {0, MINUTES_PER_DAY}:
        return "12:00 AM"
    hour24, rem = divmod(minute_int, 60)
    ampm = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12 or 12
    return f"{hour12}:{rem:02d} {ampm}"
