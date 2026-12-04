#!/usr/bin/env python3
"""agent_usage.py - how is subagent type X actually being used? Mined from Claude Code transcripts.

Stdlib only. Run with:  python -I agent_usage.py --agent <type> [options]

  --agent TYPE          subagent type to mine (meta.json "agentType"), required
  --since YYYY-MM-DD    only runs that started on or after this date (UTC)
  --out DIR             default ~/.claude/skill-reviews/<agent>/mined/
  --track-read NAME     count Read calls whose path ends with NAME (repeatable), e.g. a
                        playbook file the agent should load for some tasks
  --fast-budget S,C     report "fast" (non-thorough) runs over S searches or C scrapes
  --categories FILE     JSON [[category, regex], ...] tried in order on the run
                        description, then the prompt head. Default: <out>/../category-rules.json
                        if present, else a small generic rule set
  --window MIN          caller follow-up window after a run's report (default 45)

Writes <out>/runs.jsonl (one record per run, full prompt and final report) and
<out>/summary.md (headline table, distributions, outlier lists). Read-only on transcripts.
Transcripts are pruned after cleanupPeriodDays, so runs.jsonl is the durable record.

Data sources
  ~/.claude/projects/<proj>/<session>/subagents/agent-<id>.meta.json  (agentType, finished,
      description, toolUseId of the parent call) + agent-<id>.jsonl (the run)
  ~/.claude/projects/<proj>/<session>.jsonl  the caller (or the parent subagent's jsonl when
      meta.parentAgentId is set): the Agent call, then human messages, the caller's own web
      calls and later calls to the same agent type after the run's report.
  ~/.claude/agents/<agent>.md (or <cwd>/.claude/agents/) frontmatter "model:" for overrides.

Exclusions (same as skill_usage.py): sessions whose cwd is under ~/.claude/skill-reviews/,
ids listed in ~/.claude/skill-reviews/excluded-sessions.txt (prefix match on the session id,
so it covers that session's subagents; "cwd:<prefix>" lines exclude by cwd), and the session
running this script ($CLAUDE_CODE_SESSION_ID).

Definitions (each one replaces a heuristic that was checked against transcripts and found off)
  active_minutes  the run is split into segments at every later string user message
                  (SendMessage continuation, mid-run user message, background-task
                  notification); each segment counts from its first event to its last
                  assistant event. Idle waits for a continuation or a late notification
                  are excluded. wall_minutes keeps first-to-last event.
  completed       the last assistant message has text and no tool_use, and the run was not
                  stopped by the user. finished_meta is meta.finished as stored: None means
                  the field did not exist yet (older Claude Code), not "unfinished".
  final_text      the last assistant text of 1,500+ chars (the report), else the last text.
                  Trailing "that background job finished" notes are skipped this way.
                  All report checks run on the full text.
  citations       per-claim source-file citations in the report: [file.md L12 "q"],
                  [file.md, "q"], [file.md: q], (file.md: q), file.md: "q", ](file.md).
                  Overlapping matches count once; cites_per_1k is per 1,000 report chars.
  meta_footer     the last line(s) of the report matching ^<word>-meta: key=value ...
                  (quoted values allowed; a:1,b:2 values become dicts).
  final_context_tokens  input + cache_read + cache_creation of the last assistant message.
  auto_backgrounded     Bash results "Command ... was moved to the background".
  model_override  actual model differs from the agent file's frontmatter model (None when
                  the frontmatter has none or says inherit). requested_model = Agent input.

Web tool-tag set (built for a web-research agent; all zero for agents that do not fetch)
  searches_est / scrapes_est  Firecrawl calls including shell helpers: functions defined as
      name(){...}, scripts written with cat > x.sh/x.py or the Write tool when they mention
      firecrawl; invocations of those helpers are counted, plus distinct target URLs. An
      estimate (about +-30% on hand-checked runs). saved_files (distinct output files from
      -o, >, tee, open(..,'w'), Write) is a sturdier second signal.
  no_page_read    no scrape, helper fetch, curl/wget of http, gh, pdftotext, Reddit API or
      .json, Playwright, or Claude-in-Chrome page read (get_page_text/javascript_tool/
      read_page/find).
  fail_signatures matched only in results of fetching commands, on structured errors
      ("success": false, Insufficient credits, HTTP/x 402|403|429, Rate limit exceeded,
      Cloudflare "Just a moment", unsupported site), after stripping grep "N:" prefixes.
  caller_web      the caller's own Claude-in-Chrome calls, WebFetch/WebSearch, and Bash
      matching firecrawl|curl http|playwright|oauth.reddit|gh issue/api/search/pr/release.
  redo            a later call to the same agent in the window whose prompt points back at
      an earlier pass (first/previous/earlier/prior pass|run, second pass, wider net, cast a
      wide, was wrong) or overlaps this prompt's words (Jaccard >= 0.3) without being a batch
      sibling (descriptions sharing most of a prefix, e.g. "batch 1-9" / "batch 10-18").

Secrets: commands are never stored; error lines pass through redact().
"""
import argparse
import glob
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------- paths & config
HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
PROJECTS = os.path.join(CLAUDE_DIR, "projects")
AGENTS_DIR = os.path.join(CLAUDE_DIR, "agents")
REVIEWS_DIR = os.path.join(CLAUDE_DIR, "skill-reviews")
EXCLUDED_FILE = os.path.join(REVIEWS_DIR, "excluded-sessions.txt")

REPORT_MIN_CHARS = 1500

# Generic categories; override per agent with --categories (JSON list of [name, regex]).
DEFAULT_CATEGORIES = [
    ("product/purchase", r"\b(buy|purchase|prices?|deals?|cheapest|shortlist|amazon|ebay|in stock|"
                         r"products?|picks|shopping|best .{0,40}\b(for|under))\b"),
    ("legal/policy/security", r"\b(legal|law|statutes?|regulations?|compliance|polic(y|ies)|terms of|"
                              r"privacy|insurance|contracts?|security|breach|vulnerab\w*|hipaa|gdpr|tax)\b"),
    ("civic/public sector", r"\b(elections?|voters?|ballots?|council|school (board|district)|government|"
                            r"county|township|municipal\w*|candidates?|politic\w*|legislat\w*)\b"),
    ("dev tools/APIs/docs", r"\b(api|sdk|cli|mcp|docs?|documentation|github|library|framework|models?|"
                            r"llm|python|javascript|typescript|deploy\w*|hosting|database|plugin|integration)\b"),
    ("business/market", r"\b(market|industry|competitors?|business|agency|startup|benchmarks?|valuation|"
                        r"customers?|sales|marketing|vendors?|pricing)\b"),
    ("home/health/food", r"\b(recipes?|food|health|medical|symptoms?|garden|plants?|repair|diy|cleaning|"
                         r"appliances?|home)\b"),
]

# ---------------------------------------------------------------- regexes
RE_THOROUGH = re.compile(r"\bthorough\b|\bdeep pass\b|\bexhaustive\b", re.I)
RE_THOROUGH_NEG = re.compile(r"\bnot\s+(?:a\s+|an\s+|very\s+)?thorough\b|\bnon-thorough\b", re.I)
RE_DECLARED_FAST = re.compile(r"\bfast\b|cursory|quick", re.I)
DECLARED_FAST_HEAD = 400  # only the prompt head, so topic words ("fast charging") rarely count

RE_FC_SEARCH = re.compile(r"api\.firecrawl\.dev/v\d/search")
RE_FC_SCRAPE = re.compile(r"api\.firecrawl\.dev/v\d/(?:scrape|batch|crawl|extract)")
HELPER_DEF_FN = re.compile(r"(?:^|[\s;{(])(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{")
HELPER_DEF_FILE = re.compile(r"cat\s*>\s*\"?([^\s\"<>]+\.(?:py|sh))")
RE_URL = re.compile(r"https?://[^\s\"'<>\\)]+")
RE_LOOP = re.compile(r"\bfor\s+\w+\s+in\b")
RE_SAVED = [
    re.compile(r"(?:^|\s)-o\s+[\"']?([^\s\"'|;&]+)"),
    re.compile(r"(?<![0-9&>])>{1,2}\s*[\"']?([^\s\"'|;&]+\.(?:md|txt|json|html?|pdf|csv|xml))"),
    re.compile(r"\btee\s+(?:-a\s+)?[\"']?([^\s\"'|;&]+)"),
    re.compile(r"open\(\s*[rf]?[\"']([^\"']+)[\"']\s*,\s*[\"'][wa]"),
]
RE_FETCH_CMD = re.compile(r"firecrawl|\bcurl\b|\bwget\b|playwright|requests\.(?:get|post)|urllib|httpx", re.I)
RE_GH = re.compile(r"(?:^|[\s;&|(])gh\s")
RE_DOCS_MD = re.compile(r"curl[^|;\n]*(?:llms\.txt|\.md\b)")
RE_CURL_HTTP = re.compile(r"\bcurl\s[^|;\n]*https?://")
RE_CURL = re.compile(r"\bcurl\s")
RE_REDDIT_JSON = re.compile(r"reddit\.com/[^\s\"']*\.json")
RE_PLAYWRIGHT = re.compile(r"playwright")
RE_GREP_PREFIX = re.compile(r"^\d+[:-]", re.M)
# Firecrawl's own error strings are unambiguous: matched in any Bash result (the error JSON is
# often saved to a file and only seen when a later command cats it).
FAIL_SIGS_ANY = [
    ("fc_credits", re.compile(r"Insufficient credits", re.I)),
    ("unsupported_site", re.compile(r"we do not support this site|website is no longer supported", re.I)),
]
# Generic signatures: matched only in results of fetching commands.
FAIL_SIGS = [
    ("fc_success_false", re.compile(r"\"success\"\s*:\s*false")),
    ("http_402", re.compile(r"HTTP/\d(?:\.\d)? 402\b|\"(?:statusCode|code)\"\s*:\s*402\b")),
    ("http_403", re.compile(r"HTTP/\d(?:\.\d)? 403\b")),
    ("rate_limit_429", re.compile(r"HTTP/\d(?:\.\d)? 429\b|\"(?:statusCode|code)\"\s*:\s*429\b|Rate limit exceeded")),
    ("bot_wall", re.compile(r"<title>\s*Just a moment|^#*\s*Just a moment\.\.\.|\"title\"\s*:\s*\"Just a moment|"
                            r"Attention Required! \| Cloudflare|cf-chl-|captcha-delivery\.com|px-captcha", re.M | re.I)),
]
RE_BACKGROUNDED = re.compile(r"^Command (?:did not complete within its \d+s timeout and )?was moved to the background", re.M)
CIC_PREFIX = "mcp__claude-in-chrome__"
CIC_READ = {"get_page_text", "javascript_tool", "read_page", "find"}

EXT = r"(?:md|txt|json|html?|csv|xml|pdf)"
CITE_PATTERNS = [
    re.compile(r"\[[^\]\n]{0,120}?[\w-]\." + EXT + r"\b[^\]\n]{0,400}\]"),   # [file.md L12 "q"] / [file.md, "q"]
    re.compile(r"\[[^\]\n]{1,80}\." + EXT + r"\s*:"),                          # [file.md: q
    re.compile(r"\(\s*`?[\w.-]+\." + EXT + r"`?\s*[:,)]"),                     # (file.md: q)
    re.compile(r"\b[\w-]+\." + EXT + r"\s*:\s*[\"“>]"),                   # file.md: "q"
    re.compile(r"\]\([^)\n]*\." + EXT + r"\)"),                                # ](file.md)
]
RE_BOTTOM_LINE = re.compile(r"bottom line", re.I)
RE_CNC = re.compile(r"COULD NOT CONFIRM")
RE_BUDGET_PUNT = re.compile(r"\(budget\)|budget ran out|out of budget|budget:\s*[1-9]", re.I)

RE_FOOTER = re.compile(r"^[\s`*_>]*([A-Za-z]\w*-meta):\s*(.*?)[\s`*_]*$")
RE_KV = re.compile(r"([A-Za-z_][\w-]*)=(\"(?:[^\"\\]|\\.)*\"|'[^']*'|“[^”]*”|\S*)")
RE_SUBDICT = re.compile(r"[\w-]+:[^,\s]+(?:,[\w-]+:[^,\s]+)*")

RE_CALLER_WEB_BASH = re.compile(r"firecrawl|curl\s+[^|]*https?://|playwright|oauth\.reddit|\bgh\s+(?:issue|api|search|pr|release)")
RE_REDO = re.compile(r"(?:first|previous|earlier|prior) (?:fast )?(?:pass|run)|second pass|wider net|cast a wide|was wrong", re.I)
RE_WORD = re.compile(r"\w{4,}")
RE_PUSHBACK = re.compile(r"how hard|did you (?:really )?(?:look|check|search|read)|more thorough|be thorough|dig deeper|"
                         r"go deeper|\bwrong\b|\bmissed\b|are you sure|hard time (?:believing|imagining)|search more|"
                         r"keep searching|look again|any other|other options|cast a wide|wider net|not convinced|"
                         r"doesn'?t (?:seem|look) right|that'?s not|\bhm+\b", re.I)
PUSHBACK_LIST_MAX = 25

SECRET_RES = [
    (re.compile(r"\b([A-Z][A-Z0-9_]{2,})=(\S+)"), r"\1=<redacted>"),
    (re.compile(r"(?i)\b(bearer|token|authorization|api[_-]?key|password|secret)(\s*[:=]\s*)\S+"), r"\1\2<redacted>"),
    (re.compile(r"\b(xox[abprs]-[\w-]+|sk-[\w-]{10,}|fc-[0-9a-f]{20,}|gh[pousr]_\w{10,}|AKIA[0-9A-Z]{12,})"), "<redacted>"),
    (re.compile(r"(?<![\w/.-])[A-Za-z0-9+/_=-]{32,}(?![\w/.-])"), "<redacted>"),
    (re.compile(r"(://[^:/\s]+:)[^@\s]+@"), r"\1<redacted>@"),
]


# ---------------------------------------------------------------- small helpers
def redact(s):
    for rx, rep in SECRET_RES:
        s = rx.sub(rep, s)
    return s


def norm_path(p):
    return os.path.normcase(os.path.normpath(p)).rstrip("\\/") if p else ""


REVIEWS_NORM = norm_path(REVIEWS_DIR)


def under(path, root):
    p = norm_path(path)
    return bool(p) and (p == root or p.startswith(root + os.sep))


def load_excluded():
    """Session-id prefixes, plus cwd prefixes from lines written as `cwd:<path prefix>`."""
    ids, cwds = set(), []
    if os.path.exists(EXCLUDED_FILE):
        with open(EXCLUDED_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if line.lower().startswith("cwd:"):
                    cwds.append(os.path.normcase(os.path.normpath(line[4:].strip())))
                elif line:
                    ids.add(line.lower())
    return ids, cwds


def is_excluded_id(sid, excluded):
    s = (sid or "").lower()
    return any(s.startswith(e) for e in excluded)


def is_excluded_cwd(cwd, prefixes):
    c = norm_path(cwd)
    return bool(c) and (under(cwd, REVIEWS_NORM) or any(c.startswith(p) for p in prefixes))


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def iter_jsonl(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def text_of(content):
    if isinstance(content, str):
        return content
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    out.append(b.get("text", ""))
                elif b.get("type") == "tool_result":
                    out.append(text_of(b.get("content")))
    return "\n".join(out)


def basename_any(p):
    return re.split(r"[\\/]", p or "")[-1]


def minutes(a, b):
    return round((b - a).total_seconds() / 60, 1) if a and b else None


def median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def pct(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def frontmatter_model(agent, cwd):
    """`model:` from the agent definition (project .claude/agents first, then user scope)."""
    for d in ([os.path.join(cwd, ".claude", "agents")] if cwd else []) + [AGENTS_DIR]:
        p = os.path.join(d, agent + ".md")
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                txt = f.read(4000)
        except OSError:
            continue
        m = re.match(r"---\s*\n(.*?)\n---", txt, re.S)
        if m:
            mm = re.search(r"^model:\s*['\"]?([^'\"\s#]+)", m.group(1), re.M)
            return mm.group(1) if mm else None
        return None
    return None


def model_differs(frontmatter, actual):
    if not frontmatter or not actual or frontmatter.lower() == "inherit":
        return None
    f = frontmatter.lower()
    if f in ("opus", "sonnet", "haiku", "fable"):
        return f not in actual.lower()
    return f != actual.lower()


# ---------------------------------------------------------------- web tool tags
class FetchCounter:
    """Firecrawl search/scrape estimate that follows shell helpers (functions, scripts)."""

    def __init__(self):
        self.helpers = {}
        self.searches = 0
        self.scrapes = 0
        self._pats = {}

    def _inv_pat(self, name):
        if name not in self._pats:
            self._pats[name] = re.compile(
                r"(?:^|[\s;&|(`$\\/])(?:bash\s+|sh\s+|python3?\s+(?:-I\s+)?|\./)?" + re.escape(name)
                + r"(?=\s)(?!\s*\(\)\s*\{)")
        return self._pats[name]

    def invocations(self, cmd):
        n = 0
        for name in self.helpers:
            for m in self._inv_pat(name).finditer(cmd):
                if not re.search(r"(?:>|cat|chmod\s+\+x)\s*[\"']?[^\s\"']*$", cmd[max(0, m.start() - 60):m.start() + 1]):
                    n += 1
        return n

    def add_write(self, inp):
        body = str(inp.get("content", ""))
        if "firecrawl" in body:
            self.helpers[basename_any(inp.get("file_path", ""))] = True

    def add_bash(self, cmd):
        """Returns (searches, scrapes, helper_invocations) for this command."""
        if "firecrawl" in cmd:
            for m in HELPER_DEF_FN.finditer(cmd):
                self.helpers[m.group(1)] = True
            for m in HELPER_DEF_FILE.finditer(cmd):
                self.helpers[basename_any(m.group(1))] = True
        direct_search = len(RE_FC_SEARCH.findall(cmd))
        direct_scrape = len(RE_FC_SCRAPE.findall(cmd))
        inv = self.invocations(cmd) if self.helpers else 0
        s_here = c_here = 0
        if direct_search or direct_scrape or inv:
            urls = {u for u in RE_URL.findall(cmd) if "firecrawl.dev" not in u}
            is_loop = bool(RE_LOOP.search(cmd))
            q = len(re.findall(r"\"query\"\s*:", cmd)) or direct_search
            n_items = 0
            if is_loop:
                items = re.findall(r"for\s+\w+\s+in\s+(.*?);?\s*do", cmd, re.S)
                n_items = sum(len(re.findall(r"\"[^\"]+\"|'[^']+'", it)) for it in items)
            if urls:
                c_here = len(urls)
                s_here = max(q if direct_search else 0, max(0, inv - len(urls)) if not is_loop else 0)
                if is_loop and n_items and not direct_search and len(urls) < n_items:
                    s_here = n_items - len(urls)
            else:
                s_here = max(q, inv, n_items)
        self.searches += s_here
        self.scrapes += c_here
        return s_here, c_here, inv


def bash_tags(cmd, helper_inv):
    tags = []
    if RE_FC_SEARCH.search(cmd):
        tags.append("fc_search")
        if "scrapeOptions" in cmd:
            tags.append("fc_search_scrapeOptions")
    if RE_FC_SCRAPE.search(cmd):
        tags.append("fc_scrape")
    if helper_inv:
        tags.append("helper_fetch")
    if RE_GH.search(cmd):
        tags.append("gh")
    if "pdftotext" in cmd:
        tags.append("pdftotext")
    if "oauth.reddit.com" in cmd:
        tags.append("reddit_api")
    elif RE_REDDIT_JSON.search(cmd):
        tags.append("reddit_json")
    if RE_PLAYWRIGHT.search(cmd):
        tags.append("playwright")
    if RE_DOCS_MD.search(cmd):
        tags.append("docs_md")
    if RE_CURL.search(cmd) and "firecrawl" not in cmd and "reddit" not in cmd:
        tags.append("curl_other")
    if re.search(r"\bwget\s", cmd):
        tags.append("wget")
    return tags


def saved_targets(cmd):
    out = set()
    for rx in RE_SAVED:
        for m in rx.finditer(cmd):
            t = m.group(1)
            if t and not t.startswith("/dev/") and not t.startswith("-") and "$" not in t[:1]:
                out.add(basename_any(t).lower())
    return out


# ---------------------------------------------------------------- report checks
def count_citations(ft):
    spans = []
    for rx in CITE_PATTERNS:
        spans.extend(m.span() for m in rx.finditer(ft))
    spans.sort()
    n, end = 0, -1
    for a, b in spans:
        if a >= end:
            n += 1
            end = b
        else:
            end = max(end, b)
    return n


def parse_value(v):
    if len(v) >= 2 and v[0] in "\"'“" and v[-1] in "\"'”":
        return v[1:-1]
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    if RE_SUBDICT.fullmatch(v):
        return {k: parse_value(x) for k, x in (p.split(":", 1) for p in v.split(","))}
    return v


def parse_footer(*texts):
    for t in texts:
        if not t:
            continue
        lines = [l for l in t.strip().splitlines() if l.strip() and l.strip() != "```"]
        for line in reversed(lines[-3:]):
            m = RE_FOOTER.match(line)
            if m:
                d = {"_tag": m.group(1)}
                for k, v in RE_KV.findall(m.group(2)):
                    d[k] = parse_value(v)
                return d
    return None


# ---------------------------------------------------------------- one run
def mine_run(sub_path, meta, agent, track_reads):
    rec = {
        "agent_id": os.path.basename(sub_path)[len("agent-"):-len(".jsonl")],
        "description": meta.get("description"),
        "request_shape": meta.get("requestShape"),
        "spawn_depth": meta.get("spawnDepth"),
        "parent_agent_id": meta.get("parentAgentId"),
        "tool_use_id": meta.get("toolUseId"),
        "finished_meta": meta.get("finished"),
        "stopped_by_user": bool(meta.get("stoppedByUser")),
    }
    tools = Counter()
    tags = Counter()
    fc = FetchCounter()
    saved = set()
    tracked = Counter()
    errors = []
    fail = Counter()
    pending = {}  # tool_use_id -> (name, is_fetch, label)
    usage = {}
    msg_order = []
    msg_blocks = defaultdict(list)
    texts = []  # (ts, text)
    seg_marks = []  # (ts, kind)
    events = []  # (ts, type)
    prompt = None
    model = None
    cwd = None
    backgrounded = 0
    interrupted = False
    for d in iter_jsonl(sub_path):
        ts = parse_ts(d.get("timestamp"))
        typ = d.get("type")
        if typ not in ("user", "assistant"):
            continue
        cwd = cwd or d.get("cwd")
        if ts:
            events.append((ts, typ))
        m = d.get("message") or {}
        c = m.get("content")
        if typ == "user":
            if isinstance(c, str):
                if prompt is None:
                    prompt = c
                elif not c.startswith("[Image:"):
                    if c.startswith("The coordinator sent a message"):
                        kind = "sendmessage"
                    elif c.startswith("The user sent a new message"):
                        kind = "user_interjection"
                    elif c.startswith("[SYSTEM NOTIFICATION") or c.lstrip().startswith("<task-notification>"):
                        kind = "notification"
                    else:
                        kind = "other"
                    seg_marks.append((ts, kind))
            elif isinstance(c, list):
                for b in c:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and b.get("text", "").startswith("[Request interrupted"):
                        interrupted = True
                    if b.get("type") != "tool_result":
                        continue
                    name, is_fetch, label = pending.get(b.get("tool_use_id"), ("?", False, "?"))
                    t = text_of(b.get("content"))
                    if name.lower() == "bash":
                        head = t[:2000]
                        if RE_BACKGROUNDED.search(head):
                            backgrounded += 1
                        for sig, rx in FAIL_SIGS_ANY:
                            if rx.search(t[:50000]):
                                fail[sig] += 1
                    if is_fetch:
                        clean = RE_GREP_PREFIX.sub("", t[:50000])
                        for sig, rx in FAIL_SIGS:
                            if rx.search(clean):
                                fail[sig] += 1
                    if b.get("is_error"):
                        first = t.strip().splitlines()[0][:200] if t.strip() else ""
                        errors.append({"call": label, "error": redact(first)})
            continue
        # assistant
        if m.get("model") and m.get("model") != "<synthetic>":
            model = model or m.get("model")
        mid = m.get("id") or d.get("uuid")
        if mid not in msg_blocks:
            msg_order.append(mid)
        if m.get("usage") and m.get("id"):
            usage[m["id"]] = m["usage"]
        for b in c or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            msg_blocks[mid].append(bt if bt != "text" or b.get("text", "").strip() else "empty_text")
            if bt == "text" and b.get("text", "").strip():
                texts.append((ts, b["text"]))
            elif bt == "tool_use":
                name = b.get("name", "?")
                tools[name] += 1
                inp = b.get("input") or {}
                is_fetch = False
                label = name
                if name.lower() == "bash":
                    cmd = str(inp.get("command", ""))
                    s, sc, inv = fc.add_bash(cmd)
                    for t in bash_tags(cmd, inv):
                        tags[t] += 1
                    saved |= saved_targets(cmd)
                    is_fetch = bool(inv or RE_FETCH_CMD.search(cmd))
                    label = "Bash"
                elif name == "Write":
                    fc.add_write(inp)
                    if inp.get("file_path"):
                        saved.add(basename_any(inp["file_path"]).lower())
                elif name == "Read":
                    p = str(inp.get("file_path", "")).replace("\\", "/").lower()
                    for tr in track_reads:
                        if p == tr.lower() or p.endswith("/" + tr.lower()):
                            tracked[tr] += 1
                elif name.startswith(CIC_PREFIX):
                    tags["cic_" + name[len(CIC_PREFIX):]] += 1
                elif name in ("WebFetch", "WebSearch"):
                    tags[name] += 1
                pending[b.get("id")] = (name, is_fetch, label)

    # time
    events.sort(key=lambda e: e[0])
    first_ts = events[0][0] if events else None
    last_ts = events[-1][0] if events else None
    bounds = [first_ts] + [t for t, _ in seg_marks if t]
    active = 0.0
    longest_gap = 0.0
    for i, start in enumerate(bounds):
        if not start:
            continue
        stop = bounds[i + 1] if i + 1 < len(bounds) else None
        seg = [e for e in events if e[0] >= start and (stop is None or e[0] < stop)]
        last_a = max((t for t, k in seg if k == "assistant"), default=start)
        active += max(0.0, (last_a - start).total_seconds())
        for (a, _), (b, _) in zip(seg, seg[1:]):
            longest_gap = max(longest_gap, (b - a).total_seconds())

    reports = [(t, x) for t, x in texts if len(x) >= REPORT_MIN_CHARS]
    rep_ts, ft = reports[-1] if reports else (texts[-1] if texts else (None, ""))
    last_text = texts[-1][1] if texts else ""
    last_blocks = msg_blocks.get(msg_order[-1], []) if msg_order else []
    completed = "text" in last_blocks and "tool_use" not in last_blocks and not rec["stopped_by_user"]

    last_usage = usage.get(msg_order[-1]) if msg_order else None
    if last_usage is None and usage:
        last_usage = list(usage.values())[-1]
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    for u in usage.values():
        tok["input"] += u.get("input_tokens", 0) or 0
        tok["output"] += u.get("output_tokens", 0) or 0
        tok["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
        tok["cache_write"] += u.get("cache_creation_input_tokens", 0) or 0
    final_ctx = None
    if last_usage:
        final_ctx = sum((last_usage.get(k, 0) or 0) for k in
                        ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))

    page_reads = (fc.scrapes + tags["helper_fetch"] + tags["curl_other"] + tags["wget"] + tags["gh"]
                  + tags["pdftotext"] + tags["reddit_api"] + tags["reddit_json"] + tags["playwright"]
                  + tags["docs_md"] + sum(tags["cic_" + k] for k in CIC_READ))
    fm = frontmatter_model(agent, cwd)
    p = prompt or ""
    seg_kinds = Counter(k for _, k in seg_marks)
    cites = count_citations(ft)
    rec.update({
        "cwd": cwd,
        "model": model,
        "frontmatter_model": fm,
        "model_override": model_differs(fm, model),
        "start": first_ts.isoformat() if first_ts else None,
        "report_ts": rep_ts.isoformat() if rep_ts else None,
        "wall_minutes": minutes(first_ts, last_ts),
        "active_minutes": round(active / 60, 1) if first_ts else None,
        "longest_gap_minutes": round(longest_gap / 60, 1),
        "segments": len(bounds),
        "sendmessage_turns": seg_kinds["sendmessage"] + seg_kinds["other"],
        "user_interjections": seg_kinds["user_interjection"],
        "notification_turns": seg_kinds["notification"],
        "user_interrupted": interrupted,
        "completed": completed,
        "thorough": bool(RE_THOROUGH.search(p)) and not RE_THOROUGH_NEG.search(p),
        "caller_declared_fast": bool(RE_DECLARED_FAST.search(p[:DECLARED_FAST_HEAD])),
        "prompt": p,
        "tools": dict(tools),
        "tool_calls": sum(tools.values()),
        "web_tags": dict(tags),
        "searches_est": fc.searches,
        "scrapes_est": fc.scrapes,
        "fetch_helpers": sorted(fc.helpers),
        "saved_files": len(saved),
        "page_reads": page_reads,
        "no_page_read": page_reads == 0,
        "auto_backgrounded": backgrounded,
        "errors": errors[:15],
        "error_count": len(errors),
        "fail_signatures": dict(fail),
        "tokens": tok,
        "final_context_tokens": final_ctx,
        "tracked_reads": dict(tracked),
        "final_chars": len(ft),
        "has_report": bool(reports),
        "has_bottom_line": bool(RE_BOTTOM_LINE.search(ft[:1000])),
        "could_not_confirm": len(RE_CNC.findall(ft)),
        "budget_punts": len(RE_BUDGET_PUNT.findall(ft)),
        "citations": cites,
        "cites_per_1k": round(cites * 1000 / len(ft), 2) if ft else 0.0,
        "meta_footer": parse_footer(ft, last_text),
        "final_text": ft,
    })
    return rec


def categorize(rec, rules):
    for src in (rec.get("description") or "", (rec.get("prompt") or "")[:400]):
        for name, rx in rules:
            if rx.search(src):
                return name
    return "other"


# ---------------------------------------------------------------- caller side
def human_text(d):
    if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain"):
        return None
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(c, str) or not c.strip():
        return None
    origin = (d.get("origin") or {}).get("kind") or d.get("turnOrigin")
    if origin:
        return c if origin == "human" else None
    if c.lstrip().startswith(("<", "[SYSTEM", "[Request interrupted", "Caveat:", "This session is being continued")):
        return None
    return c


def scan_caller(path, agent):
    calls, humans, web = [], [], []
    for d in iter_jsonl(path):
        ts = parse_ts(d.get("timestamp"))
        if not ts:
            continue
        h = human_text(d)
        if h:
            humans.append((ts, h))
            continue
        if d.get("type") != "assistant" or d.get("isSidechain"):
            continue
        for b in (d.get("message") or {}).get("content") or []:
            if not isinstance(b, dict) or b.get("type") != "tool_use":
                continue
            name = b.get("name", "")
            inp = b.get("input") or {}
            if name in ("Agent", "Task") and inp.get("subagent_type") == agent:
                calls.append({"ts": ts, "id": b.get("id"), "prompt": str(inp.get("prompt", "")),
                              "description": str(inp.get("description", "")), "model": inp.get("model")})
            elif name.startswith(CIC_PREFIX):
                web.append((ts, "cic"))
            elif name in ("WebFetch", "WebSearch"):
                web.append((ts, "webfetch"))
            elif name.lower() == "bash" and RE_CALLER_WEB_BASH.search(str(inp.get("command", ""))):
                web.append((ts, "bash_web"))
    return calls, humans, web


def words(s):
    return {w.lower() for w in RE_WORD.findall(s or "")}


def batch_siblings(a, b):
    """Templated descriptions ("batch 1-9" / "batch 10-18", "Vet X role" / "Vet Y role"):
    shared prefix + shared suffix cover at least half of the shorter one."""
    a, b = re.sub(r"\s+", " ", (a or "").lower()).strip(), re.sub(r"\s+", " ", (b or "").lower()).strip()
    if not a or not b or a == b:
        return bool(a) and a == b
    pre = 0
    for x, y in zip(a, b):
        if x != y:
            break
        pre += 1
    suf = 0
    for x, y in zip(reversed(a[pre:]), reversed(b[pre:])):
        if x != y:
            break
        suf += 1
    return pre + suf >= 8 and pre + suf >= 0.5 * min(len(a), len(b))


def run_end(r):
    return parse_ts(r.get("report_ts")) or (parse_ts(r["start"]) + timedelta(minutes=r["wall_minutes"] or 0)
                                           if r.get("start") else None)


def caller_followup(path, runs, agent, window):
    calls, humans, web = scan_caller(path, agent)
    by_call = {c["id"]: c for c in calls}
    run_by_call = {r["tool_use_id"]: r for r in runs if r.get("tool_use_id")}
    win = timedelta(minutes=window)
    for r in runs:
        own = by_call.get(r.get("tool_use_id"))
        r["requested_model"] = own["model"] if own else None
        r["followup"] = {"human_msgs": [], "caller_web": {}, "later_calls": 0, "redos": []}
        end = run_end(r)
        if not end:
            continue
        fu = r["followup"]
        for ts, h in humans:
            if end <= ts <= end + win and len(fu["human_msgs"]) < 3:
                fu["human_msgs"].append({"min_after": round((ts - end).total_seconds() / 60, 1), "text": h[:400]})
        fu["caller_web"] = dict(Counter(k for ts, k in web if end <= ts <= end + win))
        fu["later_calls"] = sum(1 for c in calls if c["id"] != r.get("tool_use_id")
                                and end - timedelta(minutes=1) <= c["ts"] <= end + win)
    # Re-dos: each later call is credited to at most one earlier run, the most similar one whose
    # window contains it. Prompt-similarity-only matches must be launched alone (not a fan-out).
    ends = [(r, run_end(r), words(r.get("prompt"))) for r in runs]
    for c in calls:
        cands = [(r, w) for r, e, w in ends if e and r.get("tool_use_id") != c["id"]
                 and e - timedelta(minutes=1) <= c["ts"] <= e + win]
        if not cands:
            continue
        other = words(c["prompt"])
        scored = sorted(((len(w & other) / max(1, len(w | other)), r) for r, w in cands), key=lambda x: -x[0])
        j, best = scored[0]
        m = RE_REDO.search(c["prompt"][:1500])
        solo = not any(o is not c and abs((o["ts"] - c["ts"]).total_seconds()) <= 60 for o in calls)
        if m or (j >= 0.3 and solo and not batch_siblings(best.get("description"), c["description"])):
            nxt = run_by_call.get(c["id"])
            best["followup"]["redos"].append({"description": c["description"],
                                              "agent_id": nxt["agent_id"] if nxt else None,
                                              "jaccard": round(j, 2), "redo_words": m.group(0) if m else None})


# ---------------------------------------------------------------- collection
def collect(agent, since, track_reads):
    excluded, excl_cwds = load_excluded()
    current = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").lower()
    stats = Counter()
    by_parent = defaultdict(list)
    for meta_path in glob.glob(os.path.join(PROJECTS, "*", "*", "subagents", "*.meta.json")):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("agentType") != agent:
            continue
        sub_path = meta_path[: -len(".meta.json")] + ".jsonl"
        if not os.path.exists(sub_path):
            stats["missing_transcript"] += 1
            continue
        session_dir = os.path.dirname(os.path.dirname(meta_path))
        session = os.path.basename(session_dir)
        if is_excluded_id(session, excluded) or (current and session.lower() == current):
            stats["excluded_listed"] += 1
            continue
        rec = mine_run(sub_path, meta, agent, track_reads)
        if is_excluded_cwd(rec["cwd"], excl_cwds):
            stats["excluded_cwd"] += 1
            continue
        if since and (not rec["start"] or parse_ts(rec["start"]) < since):
            stats["before_since"] += 1
            continue
        rec["session"] = session
        rec["project"] = os.path.basename(os.path.dirname(session_dir))
        rec["sub_path"] = sub_path
        parent = session_dir + ".jsonl"
        if rec.get("parent_agent_id"):
            cand = os.path.join(session_dir, "subagents", "agent-" + rec["parent_agent_id"] + ".jsonl")
            parent = cand if os.path.exists(cand) else parent
        by_parent[parent].append(rec)
    return by_parent, stats


def load_categories(path):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        items = data.items() if isinstance(data, dict) else data
        return [(k, re.compile(v, re.I)) for k, v in items], path
    return [(k, re.compile(v, re.I)) for k, v in DEFAULT_CATEGORIES], "built-in generic rules"


# ---------------------------------------------------------------- summary
def ref(r):
    return f"{r['session'][:8]}/{r['agent_id']}"


def frac(k, n):
    return f"{k}/{n} ({round(100 * k / n)}%)" if n else "0/0"


def dist(vals, digits=None):
    vals = [v for v in vals if v is not None]
    if not vals:
        return "n/a"
    return f"median {median(vals)}, p90 {pct(vals, .9)}, max {max(vals)}"


def summarize_footers(runs):
    with_f = [r for r in runs if r.get("meta_footer")]
    L = []
    if not with_f:
        return ["No `<name>-meta:` footer found in any report."], []
    first = min(r["start"] for r in with_f)
    since_first = [r for r in runs if (r["start"] or "") >= first]
    tags = Counter(r["meta_footer"]["_tag"] for r in with_f)
    L.append(f"- Present: {frac(len(with_f), len(runs))} of all runs; "
             f"{frac(len(with_f), len(since_first))} since the first one ({first[:10]}). Tags: {dict(tags)}")
    keys = []
    for r in with_f:
        for k in r["meta_footer"]:
            if k != "_tag" and k not in keys:
                keys.append(k)
    examples = []
    for k in keys:
        vals = [r["meta_footer"][k] for r in with_f if k in r["meta_footer"]]
        nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        dicts = [v for v in vals if isinstance(v, dict)]
        strs = [v for v in vals if isinstance(v, str)]
        parts = []
        if nums:
            parts.append(f"median {median(nums)}, p90 {pct(nums, .9)}, sum {sum(nums)}")
        if dicts:
            sub = Counter()
            pos = Counter()
            for dv in dicts:
                for sk, sv in dv.items():
                    if isinstance(sv, (int, float)):
                        sub[sk] += sv
                        pos[sk] += sv > 0
            parts.append(", ".join(f"{sk}: sum {sub[sk]} in {pos[sk]} runs" for sk in sub))
        if strs:
            cnt = Counter(strs)
            if len(cnt) <= 12:
                parts.append(str(dict(cnt.most_common())))
            else:
                parts.append(f"free text, {sum(1 for s in strs if s.strip())} non-empty")
                examples.extend(f"{k}: {s[:160]!r} ({ref(r)})" for r in with_f[-8:]
                                for s in [r["meta_footer"].get(k)] if isinstance(s, str) and s.strip())
        L.append(f"- `{k}` ({len(vals)}): " + "; ".join(parts))
    return L, examples


def write_summary(runs, args, stats, cat_src, out):
    n = len(runs)
    L = [f"# `{args.agent}` subagent runs (since {args.since or 'all retained'}), "
         f"generated {datetime.now():%Y-%m-%d %H:%M}", ""]
    excl = ", ".join(f"{k} {v}" for k, v in sorted(stats.items())) or "none"
    L.append(f"Exclusions: {excl}. Categories: {cat_src}. Field definitions: see the script docstring.")
    L.append("")
    if not n:
        L.append("No runs.")
        return L
    sessions = len({r["session"] for r in runs})
    months = Counter((r["start"] or "?")[:7] for r in runs)
    fin = Counter(r["finished_meta"] for r in runs)
    thor = [r for r in runs if r["thorough"]]
    fast = [r for r in runs if not r["thorough"]]
    web_any = any(r["web_tags"] for r in runs)
    fu = [r.get("followup") or {} for r in runs]
    reports = [r for r in runs if r["has_report"]]

    L += ["## Headline", "", "| Metric | Value |", "|---|---|"]
    row = lambda k, v: L.append(f"| {k} | {v} |")
    row("Runs", f"{n} in {sessions} sessions, {(runs[0]['start'] or '?')[:10]} to {(runs[-1]['start'] or '?')[:10]}; "
               f"by month {dict(sorted(months.items()))}")
    row("Completed (last message is text, no pending tool call)", frac(sum(r["completed"] for r in runs), n))
    row("meta.finished", f"true {fin.get(True, 0)}, false {fin.get(False, 0)}, absent {fin.get(None, 0)} "
                         f"(absent = field not recorded yet, not unfinished)")
    row("Has a report (text of 1,500+ chars)", frac(len(reports), n))
    row("Thorough-flagged prompts", frac(len(thor), n))
    row("Caller said fast/quick/cursory (prompt head)", frac(sum(r["caller_declared_fast"] for r in runs), n))
    row("Models (actual)", dict(Counter(r["model"] for r in runs).most_common()))
    row("Model differs from frontmatter", f"{sum(1 for r in runs if r['model_override'])} "
                                          f"(Agent call named a model: {sum(1 for r in runs if r.get('requested_model'))})")
    row("Active minutes, all", dist([r["active_minutes"] for r in runs]))
    row("Active minutes, thorough / not", f"{median([r['active_minutes'] for r in thor])} / "
                                          f"{median([r['active_minutes'] for r in fast])} (medians)")
    row("Wall minutes max (incl. idle waits)", max((r["wall_minutes"] or 0) for r in runs))
    row("Tool calls", dist([r["tool_calls"] for r in runs]))
    if web_any:
        row("Searches est., thorough / not", f"{median([r['searches_est'] for r in thor])} / "
                                            f"{median([r['searches_est'] for r in fast])} (medians); all {dist([r['searches_est'] for r in runs])}")
        row("Scrapes est., thorough / not", f"{median([r['scrapes_est'] for r in thor])} / "
                                           f"{median([r['scrapes_est'] for r in fast])} (medians); all {dist([r['scrapes_est'] for r in runs])}")
        row("Saved source files", dist([r["saved_files"] for r in runs]))
        if args.fast_budget:
            bs, bc = args.fast_budget
            over = [r for r in fast if r["searches_est"] > bs or r["scrapes_est"] > bc]
            slack = [r for r in fast if r["searches_est"] > bs * 1.5 or r["scrapes_est"] > bc * 1.5]
            row(f"Non-thorough runs over {bs} searches / {bc} scrapes",
                f"{frac(len(over), len(fast))}; {len(slack)} even at 50% slack; "
                f"{sum(1 for r in fast if (r['active_minutes'] or 0) > 3)} over 3 active min")
        row("No page read of any kind", frac(sum(r["no_page_read"] for r in runs), n))
    row("Report chars", dist([r["final_chars"] for r in reports]))
    row("Bottom line in first 1,000 chars", frac(sum(r["has_bottom_line"] for r in runs), n))
    row("Reports without a per-claim file citation", frac(sum(1 for r in runs if r["citations"] == 0), n))
    row("Citations per 1k report chars", dist([r["cites_per_1k"] for r in reports]))
    row("Any COULD NOT CONFIRM / budget punt", f"{sum(1 for r in runs if r['could_not_confirm'])} / "
                                              f"{sum(1 for r in runs if r['budget_punts'])}")
    row("Final context tokens", dist([r["final_context_tokens"] for r in runs]))
    row("Output tokens", dist([r["tokens"]["output"] for r in runs]))
    row("Meta footer present", frac(sum(1 for r in runs if r["meta_footer"]), n))
    for tr in args.track_read:
        row(f"Read `{tr}`", frac(sum(1 for r in runs if r["tracked_reads"].get(tr)), n))
    row("Auto-backgrounded Bash", f"{sum(1 for r in runs if r['auto_backgrounded'])} runs, "
                                  f"{sum(r['auto_backgrounded'] for r in runs)} calls")
    row("Continued by SendMessage / user interjected / notification turns",
        f"{sum(1 for r in runs if r['sendmessage_turns'])} / {sum(1 for r in runs if r['user_interjections'])} / "
        f"{sum(1 for r in runs if r['notification_turns'])} runs")
    row("Runs with tool errors", f"{frac(sum(1 for r in runs if r['error_count']), n)}; "
                                 f"{sum(r['error_count'] for r in runs)} errors")
    w = args.window
    row(f"Human message within {w} min of the report", frac(sum(1 for f in fu if f.get("human_msgs")), n))
    cw = Counter()
    for f in fu:
        cw.update(f.get("caller_web", {}).keys())
    row(f"Caller's own web calls within {w} min", f"{frac(sum(1 for f in fu if f.get('caller_web')), n)}; "
                                                  f"by kind (runs) {dict(cw.most_common())}")
    row(f"Later `{args.agent}` calls within {w} min", f"{sum(f.get('later_calls', 0) for f in fu)} calls after "
                                                     f"{sum(1 for f in fu if f.get('later_calls'))} runs")
    row("Re-dos (later call points back at an earlier pass, or a solo launch with a similar prompt)",
        f"{sum(len(f.get('redos', [])) for f in fu)} (listed below)")

    # by month
    L += ["", "## By month", "", "| Month | Runs | Thorough | Active min (median) | With file citations | Footer |",
          "|---|---|---|---|---|---|"]
    for mo in sorted(months):
        rs = [r for r in runs if (r["start"] or "?")[:7] == mo]
        L.append(f"| {mo} | {len(rs)} | {sum(r['thorough'] for r in rs)} | {median([r['active_minutes'] for r in rs])} | "
                 f"{frac(sum(1 for r in rs if r['citations']), len(rs))} | {sum(1 for r in rs if r['meta_footer'])} |")

    # categories
    cats = Counter(r["category"] for r in runs)
    L += ["", "## Categories", ""]
    for c, k in cats.most_common():
        rs = [r for r in runs if r["category"] == c]
        extra = "".join(f"; read `{tr}` {sum(1 for r in rs if r['tracked_reads'].get(tr))}" for tr in args.track_read)
        L.append(f"- {c}: {k} ({round(100 * k / n)}%), thorough {sum(r['thorough'] for r in rs)}, "
                 f"active min median {median([r['active_minutes'] for r in rs])}{extra}")

    # footer
    L += ["", "## Meta footer", ""]
    fl, fex = summarize_footers(runs)
    L += fl

    # tools
    tool_tot, tag_runs, sig_runs = Counter(), Counter(), Counter()
    for r in runs:
        tool_tot.update(r["tools"])
        tag_runs.update(r["web_tags"].keys())
        sig_runs.update(r["fail_signatures"].keys())
    L += ["", "## Tools and fetch kinds", ""]
    L.append(f"- Tool calls (total): {dict(tool_tot.most_common(20))}")
    if web_any:
        L.append(f"- Web tags (runs using): {dict(tag_runs.most_common())}")
        L.append(f"- Failure signatures in fetch results (runs): {dict(sig_runs.most_common()) or 'none'}")
    err_tot = Counter()
    for r in runs:
        for e in r["errors"]:
            err_tot[re.sub(r"\d+", "N", e["error"])[:120]] += 1
    L += ["", "## Most common tool errors", ""]
    L += [f"- {c}x {e}" for e, c in err_tot.most_common(12)] or ["- none"]

    # outliers
    L += ["", "## Slowest runs by active minutes", ""]
    for r in sorted(runs, key=lambda r: -(r["active_minutes"] or 0))[:10]:
        L.append(f"- {r['active_minutes']} active / {r['wall_minutes']} wall min, longest gap {r['longest_gap_minutes']}, "
                 f"{r['tool_calls']} calls, thorough={r['thorough']}: {r['description']} ({ref(r)})")
    L += ["", "## Most tool errors", ""]
    for r in sorted(runs, key=lambda r: -r["error_count"])[:8]:
        if not r["error_count"]:
            break
        top = Counter(e["error"][:90] for e in r["errors"]).most_common(1)[0][0]
        L.append(f"- {r['error_count']} errors: {r['description']} ({ref(r)}); top: {top!r}")
    seen, push, other = set(), [], 0
    for r in runs:
        for h in (r.get("followup") or {}).get("human_msgs", [])[:1]:
            key = (r["session"], h["text"][:80])
            if key in seen:
                continue
            seen.add(key)
            if RE_PUSHBACK.search(h["text"]):
                push.append(f"- [{r['start'][:10]} +{h['min_after']}m] {r['description']} ({ref(r)}): {h['text'][:200]!r}")
            else:
                other += 1
    L += ["", f"## Human messages after a report that read like pushback ({len(push)}; "
              f"{other} other first messages in runs.jsonl followup.human_msgs)", ""]
    L += push[-PUSHBACK_LIST_MAX:] or ["- none"]
    L += ["", "## Re-dos", ""]
    redo_lines = []
    for r in runs:
        for d in (r.get("followup") or {}).get("redos", []):
            why = f"words {d['redo_words']!r}" if d["redo_words"] else f"J={d['jaccard']}"
            redo_lines.append(f"- {r['description']} ({ref(r)}) -> {d['description']} "
                              f"({d['agent_id'] or 'run not mined'}): {why}")
    L += redo_lines or ["- none"]
    if fex:
        L += ["", "## Footer free-text samples (latest)", ""] + [f"- {e}" for e in fex[:12]]
    return L


# ---------------------------------------------------------------- main
def parse_budget(s):
    a, b = s.split(",")
    return int(a), int(b)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--agent", required=True, help="subagent type (meta.json agentType)")
    ap.add_argument("--since", help="YYYY-MM-DD, run start date (UTC), inclusive")
    ap.add_argument("--out", help="output dir (default ~/.claude/skill-reviews/<agent>/mined)")
    ap.add_argument("--track-read", action="append", default=[], metavar="NAME",
                    help="count Read calls whose path ends with NAME (repeatable)")
    ap.add_argument("--fast-budget", type=parse_budget, metavar="S,C",
                    help="report non-thorough runs over S searches or C scrapes")
    ap.add_argument("--categories", help="JSON [[name, regex], ...] or {name: regex}")
    ap.add_argument("--window", type=int, default=45, help="caller follow-up window in minutes")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if args.since else None
    out = args.out or os.path.join(REVIEWS_DIR, args.agent, "mined")
    os.makedirs(out, exist_ok=True)
    cat_path = args.categories or os.path.join(os.path.dirname(os.path.abspath(out)), "category-rules.json")
    rules, cat_src = load_categories(cat_path)

    by_parent, stats = collect(args.agent, since, args.track_read)
    runs = []
    for parent, rs in by_parent.items():
        if os.path.exists(parent):
            caller_followup(parent, rs, args.agent, args.window)
        for r in rs:
            r["category"] = categorize(r, rules)
        runs.extend(rs)
    runs.sort(key=lambda r: r.get("start") or "")

    with open(os.path.join(out, "runs.jsonl"), "w", encoding="utf-8") as f:
        for r in runs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(out, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(write_summary(runs, args, stats, cat_src, out)) + "\n")
    print(f"{len(runs)} runs from {len({r['session'] for r in runs})} sessions -> {out}")


if __name__ == "__main__":
    main()
