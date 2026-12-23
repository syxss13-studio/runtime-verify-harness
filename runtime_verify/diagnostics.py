"""Log and crash classification for JVM / Forge-mod-loader and Lua game runtimes.

The classifier scans captured output line by line and groups failures into
structured categories. Each diagnostic records the first matching line, a
best-effort source file / line hint (from a Java stack frame or a Lua chunk
reference), the exception type when one is present, and a short context snippet.

Patterns target well-known log and exception formats; they are deliberately
generic and do not depend on any particular game or mod.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Iterable

CONTEXT_BEFORE = 2
CONTEXT_AFTER = 8
MAX_STACK = 25

CATEGORIES = (
    "mixin_injection_error",
    "loader_api_mismatch",
    "loader_error",
    "jvm_crash",
    "lua_runtime_error",
    "state_desync",
    "mixin_config_error",
    "unresolved_mapping_target",
    "missing_registration",
    "build_error",
    "static_check_error",
    "out_of_memory",
    "runtime_exception",
)

_STATIC_CHECK_CATEGORIES = frozenset(
    {
        "mixin_config_error",
        "unresolved_mapping_target",
        "missing_registration",
    }
)


@dataclass
class Rule:
    category: str
    pattern: re.Pattern[str]
    severity: str = "error"


def _r(category: str, pattern: str, severity: str = "error", flags: int = 0) -> Rule:
    return Rule(category, re.compile(pattern, flags), severity)


# Order matters only for readability; every rule is checked, and overlapping
# matches on the same line keep the most specific category (see _PRIORITY).
RULES: list[Rule] = [
    # --- Mixin / bytecode injection (SpongePowered Mixin, used by Forge mod loaders) ---
    _r("mixin_injection_error", r"org\.spongepowered\.asm\.mixin\.injection\.throwables\.\w+"),
    _r("mixin_injection_error", r"org\.spongepowered\.asm\.mixin\.transformer\.throwables\.\w+"),
    _r("mixin_injection_error", r"org\.spongepowered\.asm\.mixin\.transformer\.MixinTransformerError"),
    _r("mixin_injection_error", r"\bMixin apply(?: for mod \S+)? failed\b", re.I),
    _r("mixin_injection_error", r"\b(?:Critical injection failure|InjectionError)\b"),
    _r("mixin_injection_error", r"\bInvalidInjectionException\b"),
    _r("mixin_injection_error", r"@Mixin target \S+ was not found"),
    _r("mixin_injection_error", r"\b(?:Invalid|Illegal) mixin\b", re.I),
    _r("mixin_injection_error", r"mixin \S+ failed injection check", re.I),
    # --- Loader API mismatch / linkage errors ---
    _r("loader_api_mismatch", r"\bjava\.lang\.(?:NoSuchMethodError|NoSuchFieldError|NoClassDefFoundError)\b"),
    _r("loader_api_mismatch", r"\bjava\.lang\.(?:IncompatibleClassChangeError|AbstractMethodError|IllegalAccessError|VerifyError|UnsupportedClassVersionError)\b"),
    _r("loader_api_mismatch", r"\b(?:NoSuchMethodError|NoSuchFieldError|NoClassDefFoundError|IncompatibleClassChangeError|AbstractMethodError)\b"),
    # --- Mod loader / event-bus / registration errors ---
    _r("loader_error", r"\bnet\.minecraftforge\.fml\.\w*(?:Loading|LoadingFailed|ModLoading)\w*Exception\b"),
    _r("loader_error", r"\bModLoadingException\b"),
    _r("loader_error", r"Failed to create mod instance\b"),
    _r("loader_error", r"\bMod \S+ requires .+ (?:or above|or below)\b"),
    _r("loader_error", r"Missing or unsupported mandatory dependencies"),
    _r("loader_error", r"\b(?:Failed to load mods|Loading errors encountered)\b", re.I),
    _r("loader_error", r"Caught exception during event \S+ dispatch"),
    _r("loader_error", r"\bRegistry(?:Object)? \S+ (?:not present|does not exist)", re.I),
    # --- JVM fatal errors ---
    _r("jvm_crash", r"A fatal error has been detected by the Java Runtime Environment"),
    _r("jvm_crash", r"Exception in server tick loop"),
    _r("jvm_crash", r"Encountered an unexpected exception"),
    _r("out_of_memory", r"java\.lang\.OutOfMemoryError"),
    # --- Lua runtime / hook errors ---
    _r("lua_runtime_error", r"^\s*LUA ERROR\b"),
    _r("lua_runtime_error", r"\berror calling \S+ in \S+:"),
    _r("lua_runtime_error", r"\battempt to (?:call|index|perform arithmetic on|compare|get length of|concatenate) (?:a |field |global |local |method )?.+?\(a \w+ value\)"),
    _r("lua_runtime_error", r'\[string "[^"]+"\]:\d+: '),
    _r("lua_runtime_error", r"(?:^|\s)[\w./\\-]+\.lua:\d+: (?!in function|in main chunk|in method)"),
    # --- State desynchronization ---
    _r("state_desync", r"\bdesync(?:ed|hroni[sz](?:ed|ation))?\b", re.I),
    _r("state_desync", r"\bout[ -]of[ -]sync\b", re.I),
    _r("state_desync", r"\bstate mismatch\b", re.I),
    _r("state_desync", r"\bmismatched (?:state|checksum|hash)\b", re.I),
    # --- Pre-boot static checks (mixin configs, mapping targets, registrations/resources) ---
    _r("mixin_config_error", r"\bmixin config(?:uration)?\b.*\b(?:malformed|invalid|failed to parse|parse error|syntax error|corrupt)\b", flags=re.I),
    _r("mixin_config_error", r"\b(?:malformed|invalid|corrupt|failed to parse|unable to parse|cannot parse)\b.*\bmixin config(?:uration)?\b", flags=re.I),
    _r("mixin_config_error", r"\b(?:InvalidMixinConfig|MixinConfig)Exception\b|\bMixinConfigError\b"),
    _r("unresolved_mapping_target", r"\b(?:unresolved|unmapped)\s+(?:(?:mapping|mixin|injection)\s+)?target\b", flags=re.I),
    _r("unresolved_mapping_target", r"\b(?:could not|cannot|unable to|failed to)\s+resolve\s+(?:(?:mapping|mixin|injection)\s+)?target\b", flags=re.I),
    _r("unresolved_mapping_target", r"\b(?:mapping|mixin|injection)\s+target\b.*\b(?:not found|does not exist|no longer exists|missing|unresolved)\b", flags=re.I),
    _r("unresolved_mapping_target", r"\btarget\s+(?:class|method|field|descriptor)\b.*\b(?:not found|does not exist|unresolved|cannot be resolved)\b", flags=re.I),
    _r("unresolved_mapping_target", r"\b(?:refmap|mapping)\s+entry\b.*\b(?:not found|missing|unresolved)\b", flags=re.I),
    _r("missing_registration", r"\bmissing\s+(?:required\s+)?(?:registration|registry entry|resource|mod metadata|metadata)\b", flags=re.I),
    _r("missing_registration", r"\b(?:required\s+)?(?:registration|registry entry|resource|mod metadata|metadata(?:\s+file)?)\b.*\b(?:is missing|not found|does not exist)\b", flags=re.I),
    # --- Build / compile errors ---
    _r("build_error", r"^\s*FAILURE: Build failed with an exception"),
    _r("build_error", r"\berror: (?:cannot find symbol|incompatible types|package \S+ does not exist|.+ is not abstract and does not override)"),
    _r("build_error", r"^.*\.java:\d+: error: "),
    _r("build_error", r"\bCompilation failed\b|\bcompilation error\b", re.I),
    _r("build_error", r"^\s*Execution failed for task "),
    _r("build_error", r"Could not resolve (?:all )?(?:files|dependencies)", re.I),
    _r("build_error", r"\bSyntaxError: "),
]

_PRIORITY = {name: i for i, name in enumerate(CATEGORIES)}

# Lines that mark a default "fatal during boot" condition for headless_boot.
DEFAULT_FATAL_PATTERNS: list[re.Pattern[str]] = [
    rule.pattern
    for rule in RULES
    if rule.category
    in ("mixin_injection_error", "loader_api_mismatch", "loader_error", "jvm_crash", "out_of_memory", "lua_runtime_error")
]

_JAVA_FRAME = re.compile(r"^\s*at (?:[\w.$]+/)?([\w.$]+)\.([\w<>$]+)\((?:([\w$]+\.java):(\d+)|([^)]*))\)")
_JAVA_EXCEPTION = re.compile(r"((?:[a-z_]\w*\.)+[A-Z]\w*(?:Exception|Error|Throwable))\b(?::\s*(.*))?")
_CAUSED_BY = re.compile(r"^\s*Caused by: ((?:[\w.$]+))(?::\s*(.*))?")
_LUA_LOC = re.compile(r'(?:\[string "([^"]+)"\]|((?:[\w./\\-]+)?[\w-]+\.lua)):(\d+):')
_LUA_TRACE_START = re.compile(r"stack traceback:")
_BUILD_LOC = re.compile(r"([^\s:]+\.(?:java|kt)):(\d+)(?::\d+)?:?\s*(?:error:)?")
_MIXIN_CONFIG_CLASS_LOC = re.compile(r"([A-Za-z0-9_./\\-]+\.json:[A-Za-z0-9_.$]+)")
_MIXIN_CONFIG_FILE_LOC = re.compile(r"([A-Za-z0-9_./\\-]*mixin[A-Za-z0-9_./\\-]*\.json)", re.I)
_STATIC_FILE_PATH = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:json|toml|mcmeta|ya?ml|cfg|properties|tsrg|srg|tiny|lang|xml|png|ogg|lua|java|kt))",
    re.I,
)
_MAPPING_TARGET = re.compile(
    r"(L[A-Za-z0-9_/$]+;[A-Za-z0-9_$<>]+(?:\([^)]*\)[A-Z\[][A-Za-z0-9_/$;]*)?"
    r"|[A-Za-z_][\w$]*(?:/[A-Za-z_][\w$]*)+(?:#[A-Za-z0-9_$<>]+(?:\([^)]*\)[A-Z\[][A-Za-z0-9_/$;]*)?|\.[A-Za-z_][\w$<>]+)"
    r"|[a-z_][\w$]*(?:/[a-z_][\w$]*)+/[A-Z][\w$]*"
    r"|[a-z_][\w$]*(?:\.[a-z_][\w$]*)*\.[A-Z][\w$]*#[A-Za-z0-9_$<>]+(?:\([^)]*\)[A-Z\[][A-Za-z0-9_/$;]*)?)"
)
_REGISTRATION_ID = re.compile(r"(?<![:/\w])([a-z][a-z0-9_.-]*:[a-z0-9_][a-z0-9_./-]*)")
_TICK = re.compile(r"\btick[ =:#]*(\d+)\b", re.I)


@dataclass
class Diagnostic:
    category: str
    severity: str
    message: str
    line_number: int  # 1-based line in the captured log
    source: str | None = None  # which stream/file the line came from, e.g. "boot"
    file: str | None = None
    line: int | None = None
    exception: str | None = None
    caused_by: list[str] = field(default_factory=list)
    tick: int | None = None
    stack: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _normalize_location_token(token: str) -> str:
    return token.strip(" \t\r\n'\"()[]{}<>").rstrip(".,;:")


def _extract_mixin_location(lines: Iterable[str]) -> str | None:
    """Extract a normalized mixin config token (e.g. ``mod.mixins.json:MyMixin``)."""
    materialized = list(lines)
    for raw in materialized:
        m = _MIXIN_CONFIG_CLASS_LOC.search(raw)
        if m:
            cleaned = _normalize_location_token(m.group(1))
            if cleaned:
                return cleaned
    for raw in materialized:
        m = _MIXIN_CONFIG_FILE_LOC.search(raw)
        if m:
            cleaned = _normalize_location_token(m.group(1))
            if cleaned:
                return cleaned
    return None


def _extract_static_check_location(category: str, line: str) -> str | None:
    """Extract a normalized config, mapping target, or resource/registration location."""
    if category == "mixin_config_error":
        mixin_loc = _extract_mixin_location((line,))
        if mixin_loc:
            return mixin_loc
        m = _STATIC_FILE_PATH.search(line)
        return _normalize_location_token(m.group(1)) if m else None
    if category == "unresolved_mapping_target":
        m = _MAPPING_TARGET.search(line)
        if m:
            return m.group(1).strip(" \t\r\n'\"[]{}<>").rstrip(".,:")
        mixin_loc = _extract_mixin_location((line,))
        if mixin_loc:
            return mixin_loc
        m = _STATIC_FILE_PATH.search(line)
        return _normalize_location_token(m.group(1)) if m else None
    if category == "missing_registration":
        m = _STATIC_FILE_PATH.search(line)
        if m:
            return _normalize_location_token(m.group(1))
        m = _REGISTRATION_ID.search(line)
        return _normalize_location_token(m.group(1)) if m else None
    return None


def _is_stack_continuation(raw: str) -> bool:
    s = raw.strip()
    return bool(_JAVA_FRAME.match(raw)) or s.startswith("Caused by:") or s.startswith("...") or s.startswith(
        "Suppressed:"
    )


def _collect_java_stack(lines: list[str], start: int) -> tuple[list[str], str | None, int | None, list[str]]:
    """Collect Java frames following ``start``, skipping wrapped exception headers.

    Returns (frames, first source file, first source line, caused-by chain).
    """
    stack: list[str] = []
    file_hint: str | None = None
    line_hint: int | None = None
    causes: list[str] = []
    file_is_framework = False
    header_budget = 3
    started = False
    for raw in lines[start + 1 : start + 1 + 250]:
        m = _JAVA_FRAME.match(raw)
        if m:
            started = True
            if len(stack) < MAX_STACK:
                stack.append(raw.strip())
            if m.group(3):
                framework = m.group(1).startswith(_FRAMEWORK_PREFIXES)
                if file_hint is None or (file_is_framework and not framework):
                    file_hint = m.group(3)
                    line_hint = int(m.group(4))
                    file_is_framework = framework
            continue
        c = _CAUSED_BY.match(raw)
        if c:
            started = True
            causes.append(c.group(1) + (f": {c.group(2)}" if c.group(2) else ""))
            if len(stack) < MAX_STACK:
                stack.append(raw.strip())
            continue
        if raw.strip().startswith("...") and started:
            continue
        if started:
            break
        if raw.strip() == "":
            break
        header_budget -= 1
        if header_budget < 0:
            break
    return stack, file_hint, line_hint, causes


_FRAMEWORK_PREFIXES = (
    "org.spongepowered.asm.",
    "org.objectweb.asm.",
    "java.",
    "javax.",
    "jdk.",
    "sun.",
    "net.minecraftforge.fml.loading.",
    "cpw.mods.",
)

_LUA_FRAME = re.compile(r'\.lua:\d+|\[C\]:|\[string "')


def _collect_lua_stack(lines: list[str], start: int) -> tuple[list[str], str | None, int | None]:
    stack: list[str] = []
    file_hint: str | None = None
    line_hint: int | None = None
    loc = _LUA_LOC.search(lines[start])
    if loc:
        file_hint = loc.group(1) or loc.group(2)
        line_hint = int(loc.group(3))
    in_trace = bool(_LUA_TRACE_START.search(lines[start]))
    for raw in lines[start + 1 : start + 1 + 80]:
        if _LUA_TRACE_START.search(raw):
            in_trace = True
            continue
        if in_trace:
            if _LUA_FRAME.search(raw) or raw.strip().startswith("..."):
                if len(stack) < MAX_STACK:
                    stack.append(raw.strip())
                if file_hint is None:
                    loc2 = _LUA_LOC.search(raw)
                    if loc2:
                        file_hint = loc2.group(1) or loc2.group(2)
                        line_hint = int(loc2.group(3))
                continue
            break
        if loc is None and raw.strip():
            loc2 = _LUA_LOC.search(raw)
            if loc2:
                file_hint = loc2.group(1) or loc2.group(2)
                line_hint = int(loc2.group(3))
                continue
        if raw.strip() == "":
            break
    return stack, file_hint, line_hint


def classify_lines(lines: Iterable[str], source: str | None = None) -> list[Diagnostic]:
    """Classify failures in captured output. Returns diagnostics in log order."""
    lines = list(lines)
    found: list[Diagnostic] = []
    consumed: set[int] = set()
    for idx, line in enumerate(lines):
        if idx in consumed:
            continue
        matches: list[Rule] = [rule for rule in RULES if rule.pattern.search(line)]
        if not matches:
            continue
        best = min(matches, key=lambda r: _PRIORITY[r.category])
        category = best.category
        diag = Diagnostic(
            category=category,
            severity=best.severity,
            message=line.strip(),
            line_number=idx + 1,
            source=source,
        )
        exc = _JAVA_EXCEPTION.search(line)
        if exc and category != "lua_runtime_error":
            diag.exception = exc.group(1)
        tick = _TICK.search(line)
        if tick:
            diag.tick = int(tick.group(1))
        span_end = idx
        if category == "lua_runtime_error":
            diag.stack, diag.file, diag.line = _collect_lua_stack(lines, idx)
            j = idx + 1
            while j < len(lines) and j <= idx + 80:
                raw = lines[j]
                if _LUA_TRACE_START.search(raw) or _LUA_FRAME.search(raw) or _LUA_LOC.search(raw):
                    consumed.add(j)
                    span_end = j
                    j += 1
                    continue
                break
        elif category == "build_error":
            loc = _BUILD_LOC.search(line)
            if loc:
                diag.file, diag.line = loc.group(1), int(loc.group(2))
            else:
                for follow in lines[idx + 1 : idx + 4]:
                    loc = _BUILD_LOC.search(follow)
                    if loc and "error" in follow:
                        diag.file, diag.line = loc.group(1), int(loc.group(2))
                        break
        elif category == "state_desync":
            pass
        elif category in _STATIC_CHECK_CATEGORIES:
            diag.file = _extract_static_check_location(category, line)
            diag.line = None
        else:
            diag.stack, diag.file, diag.line, diag.caused_by = _collect_java_stack(lines, idx)
            consumed_lines = [line]
            j = idx + 1
            seen_frame = False
            budget = 3
            while j < len(lines):
                raw = lines[j]
                if _is_stack_continuation(raw):
                    seen_frame = True
                    consumed.add(j)
                    consumed_lines.append(raw)
                    span_end = j
                    j += 1
                    continue
                if not seen_frame and raw.strip() and budget > 0:
                    budget -= 1
                    same_category = any(rule.category == category for rule in RULES if rule.pattern.search(raw))
                    if same_category:
                        consumed.add(j)
                        consumed_lines.append(raw)
                        span_end = j
                        if diag.exception is None:
                            e2 = _JAVA_EXCEPTION.search(raw)
                            if e2:
                                diag.exception = e2.group(1)
                        j += 1
                        continue
                break
            if category == "mixin_injection_error":
                mixin_loc = _extract_mixin_location(consumed_lines)
                if mixin_loc:
                    diag.file = mixin_loc
                    diag.line = None
        lo = max(0, idx - CONTEXT_BEFORE)
        hi = min(len(lines), max(idx + CONTEXT_AFTER, span_end) + 1)
        diag.context = lines[lo:hi]
        found.append(diag)
    return found


def summarize(diags: Iterable[Diagnostic]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in diags:
        counts[d.category] = counts.get(d.category, 0) + 1
    return {k: counts[k] for k in CATEGORIES if k in counts}
