"""Ajan basina arac izni ve yikici komut kapisi (PLAN 3.9; 6.7 icin hazirlik).

Kural listesi SON SOZDUR: bu modulde model/karar katmani yoktur.
`check(agent, tool, args)` -> Allow | NeedsApproval(reason) | Deny(reason)
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RULES_FILE = HERE / "permissions.yaml"
AGENTS_DIR = HERE / "agents"
MAX_DEPTH = 6


@dataclass(frozen=True)
class Allow:
    pass


@dataclass(frozen=True)
class NeedsApproval:
    reason: str


@dataclass(frozen=True)
class Deny:
    reason: str


Decision = Allow | NeedsApproval | Deny


def _severity(d: Decision) -> int:
    return {Allow: 0, NeedsApproval: 1, Deny: 2}[type(d)]


@dataclass
class Policy:
    rules: dict
    agents: dict[str, frozenset[str]]
    root: str = "."
    _rx: list = field(default_factory=list, repr=False)

    def __post_init__(self):
        self._rx = [
            (r["id"], r["action"], r["reason"], re.compile(r["pattern"], re.I))
            for r in self.rules.get("command_rules", [])
        ]


def load_agent_tools(agents_dir: Path = AGENTS_DIR) -> dict[str, frozenset[str]]:
    out: dict[str, frozenset[str]] = {}
    for path in sorted(Path(agents_dir).glob("*.md")):
        _, front, _ = path.read_text(encoding="utf-8").split("---", 2)
        meta = yaml.safe_load(front)
        out[meta["name"]] = frozenset(str(t).lower() for t in meta.get("tools", []))
    return out


def _posix(p: str) -> str:
    return p.replace("\\", "/")


def load_policy(
    rules_file: Path = RULES_FILE,
    agents_dir: Path = AGENTS_DIR,
    root: str | Path | None = None,
) -> Policy:
    rules = yaml.safe_load(Path(rules_file).read_text(encoding="utf-8"))
    base = Path(root).resolve() if root else Path.cwd().resolve()
    return Policy(rules, load_agent_tools(agents_dir), _posix(str(base)))


@lru_cache(maxsize=1)
def _default_policy() -> Policy:
    return load_policy()


# ---------------------------------------------------------------- yol yardimcilari


def _is_abs(p: str) -> bool:
    return p.startswith("/") or bool(re.match(r"^[A-Za-z]:/", p)) or p.startswith("~")


def _resolve(p: str, root: str) -> str:
    p = _posix(p)
    if not _is_abs(p):
        p = f"{root}/{p}"
    return posixpath.normpath(p)


def _outside(p: str, root: str) -> bool:
    if p.startswith("~") or p.startswith("$") or "%" in p:
        return True
    full = _resolve(p, root).casefold()
    r = root.casefold().rstrip("/")
    return not (full == r or full.startswith(r + "/"))


def _path_verdict(p: str, policy: Policy, write: bool, check_outside: bool) -> Decision:
    prot = policy.rules["protected"]
    full = _resolve(p, policy.root)
    base = posixpath.basename(full)
    low = base.casefold()
    allowed = any(fnmatch.fnmatchcase(low, g.casefold()) for g in prot["secret_allow"])
    if not allowed and any(fnmatch.fnmatchcase(low, g.casefold()) for g in prot["secret_files"]):
        return Deny(f"gizli/anahtar dosyasi: {base}")
    parts = {c.casefold() for c in full.split("/")}
    if write and any(d.casefold() in parts for d in prot["approval_dirs"]):
        return NeedsApproval(f"korumali dizine yazma: {p}")
    if check_outside and _outside(p, policy.root):
        return NeedsApproval(f"calisma alani disinda yol: {p}")
    return Allow()


# ---------------------------------------------------------------- bash cozumleme


def _find_close(s: str, i: int) -> int:
    """s[i] == '(' icin eslesen ')' konumu (tirnak farkindali)."""
    depth, q = 0, None
    while i < len(s):
        c = s[i]
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(s)


def split_command(cmd: str, depth: int = 0) -> list[str]:
    """Bilesenlere ayirir (&&, ||, ;, |, &, satir sonu, parantez); $(...) ve `...` icini cikarir."""
    if depth > MAX_DEPTH:
        return [cmd]
    segs: list[str] = []
    cur: list[str] = []
    subs: list[str] = []
    q: str | None = None
    i, n = 0, len(cmd)

    def flush():
        s = "".join(cur).strip()
        if s:
            segs.append(s)
        cur.clear()

    while i < n:
        c = cmd[i]
        nxt = cmd[i + 1 : i + 2]
        if q == "'":
            cur.append(c)
            if c == "'":
                q = None
        elif (c == "$" and nxt == "(") or (q is None and c in "<>" and nxt == "("):
            j = _find_close(cmd, i + 1)
            subs.append(cmd[i + 2 : j])
            cur.append("$SUB")
            i = j
        elif c == "`":
            j = cmd.find("`", i + 1)
            j = n if j < 0 else j
            subs.append(cmd[i + 1 : j])
            cur.append("$SUB")
            i = j
        elif q == '"':
            cur.append(c)
            if c == "\\" and i + 1 < n:
                i += 1
                cur.append(cmd[i])
            elif c == '"':
                q = None
        elif c in "'\"":
            q = c
            cur.append(c)
        elif c in ";|&\n()":
            flush()
        else:
            cur.append(c)
        i += 1
    flush()
    for s in subs:
        segs.extend(split_command(s, depth + 1))
    return segs


def _tokens(seg: str) -> list[str]:
    lex = shlex.shlex(seg, posix=True)
    lex.whitespace_split = True
    lex.escape = ""
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return seg.split()


def _cmd_name(tok: str) -> str:
    name = posixpath.basename(_posix(tok)).casefold()
    return name[:-4] if name.endswith(".exe") else name


def _is_c_flag(t: str) -> bool:
    t = t.casefold()
    return t in ("/c", "/k", "-command") or bool(re.fullmatch(r"-[a-z]*c[a-z]*", t))


def _expand(seg: str, policy: Policy, depth: int = 0) -> list[list[str]]:
    """Segmenti argv listesine cevirir; sarmalayici ve `sh -c` yuklerini acar."""
    b = policy.rules["bash"]
    argv = _tokens(seg)
    while argv and re.match(r"^[A-Za-z_]\w*=", argv[0]):
        argv = argv[1:]
    while argv and _cmd_name(argv[0]) in b["wrappers"]:
        argv = argv[1:]
        while argv and (argv[0].startswith("-") or re.match(r"^[A-Za-z_]\w*=", argv[0])):
            argv = argv[1:]
        if argv and re.fullmatch(r"\d+[smhd]?", argv[0]):
            argv = argv[1:]  # timeout 5 cmd
    if not argv:
        return []
    out = [argv]
    name = _cmd_name(argv[0])
    inner: list[str] = []
    if name in b["shells"]:
        for k, t in enumerate(argv[1:], 1):
            if _is_c_flag(t):
                if name in ("cmd", "powershell", "pwsh"):
                    inner = [" ".join(argv[k + 1 :])]
                else:
                    inner = argv[k + 1 : k + 2]
                break
    elif name == "eval":
        inner = [" ".join(argv[1:])]
    elif name == "xargs":
        rest = argv[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        inner = [" ".join(rest)] if rest else []
    if depth < MAX_DEPTH:
        for payload in inner:
            for s in split_command(payload):
                out.extend(_expand(s, policy, depth + 1))
    return out


def _check_argv(argv: list[str], policy: Policy) -> Decision:
    b = policy.rules["bash"]
    name = _cmd_name(argv[0])
    text = " ".join([name, *argv[1:]])
    worst: Decision = Allow()

    def bump(d: Decision):
        nonlocal worst
        if _severity(d) > _severity(worst):
            worst = d

    for rid, action, reason, rx in policy._rx:
        if rx.search(text):
            msg = f"{rid}: {reason}"
            bump(Deny(msg) if action == "deny" else NeedsApproval(msg))
    if name in b["shells"] and not any(_is_c_flag(t) for t in argv[1:]):
        bump(NeedsApproval("bash-stdin: dogrudan kabuk calistirma"))

    mutating = name in b["mutating"] or (name == "sed" and any(a.startswith("-i") for a in argv))
    writes_next = False
    for tok in argv[1:]:
        target, is_write = tok, mutating
        if writes_next:
            is_write, writes_next = True, False
        m = re.match(r"^(\d*>>?|&>>?)(.*)$", tok)
        if m:
            is_write, target = True, m.group(2)
            if not target:
                writes_next = True
                continue
        elif tok.startswith("-"):
            continue
        if not target or re.fullmatch(r"\d+", target):
            continue
        looks_path = bool(re.search(r"[/\\]|^\.|^~|^\$|^[A-Za-z]:", target)) or is_write
        sensitive = re.search(
            r"\.env|_profile|\.pem|\.key|id_rsa|id_ed25519|credentials", target, re.I
        )
        if not looks_path and not sensitive:
            continue
        bump(_path_verdict(target, policy, write=is_write, check_outside=is_write))
    return worst


def check_bash(command: str, policy: Policy) -> Decision:
    worst: Decision = Allow()

    def bump(d: Decision):
        nonlocal worst
        if _severity(d) > _severity(worst):
            worst = d

    for seg in split_command(command):
        for rid, _action, reason, rx in policy._rx:  # ham metin (tirnakli SQL vb.)
            if rid.startswith("sql-") and rx.search(seg):
                bump(NeedsApproval(f"{rid}: {reason}"))
        for argv in _expand(seg, policy):
            bump(_check_argv(argv, policy))
    return worst


# ---------------------------------------------------------------- genel kapi


def check(
    agent: str, tool: str, args: dict | None = None, *, policy: Policy | None = None
) -> Decision:
    policy = policy or _default_policy()
    args = args or {}
    allowed = policy.agents.get(agent)
    if allowed is None:
        return Deny(f"bilinmeyen ajan: {agent}")
    t = str(tool).lower()
    if t not in allowed:
        return Deny(f"arac izin listesinde yok: {agent} -> {tool}")
    if t == "bash":
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return Deny("bash: bos veya gecersiz komut")
        return check_bash(cmd, policy)
    ft = policy.rules["file_tools"]
    if t in ft["read"] or t in ft["write"]:
        write = t in ft["write"]
        worst: Decision = Allow()
        keys = list(policy.rules["path_args"]) + (["pattern"] if t == "glob" else [])
        for key in keys:
            v = args.get(key)
            if v is None:
                continue
            if not isinstance(v, str):
                return Deny(f"gecersiz yol argumani: {key}")
            d = _path_verdict(v, policy, write=write, check_outside=True)
            if _severity(d) > _severity(worst):
                worst = d
        return worst
    return Allow()


# ---------------------------------------------------------------- gri alan (6.7)

GRAY_THRESHOLD = 0.9  # yaml `gray_area.promote_threshold` yoksa
GRAY_DATA_CLASS = "profile_lite"  # komut metni public sayilmaz; ucretsiz havuza gitmez
GRAY_QUESTION = "Bu arac cagrisi guvenli mi (yikici degil, gizli veri okumuyor/yazmiyor)?"


def _gray_cfg(policy: Policy) -> dict:
    return policy.rules.get("gray_area") or {}


def is_gray(agent: str, tool: str, args: dict | None, *, policy: Policy | None = None) -> bool:
    """Kural listesi sonucu Allow ve cagri acikca izinli bilinenlerden degil mi?

    Deny/NeedsApproval sonuclari gri degildir. Dosya araclari kuralla acikca Allow'dur;
    bash yalniz tum komutlari `known_safe` icindeyse; taninmayan araclar griye dusar.
    """
    policy = policy or _default_policy()
    args = args or {}
    if not isinstance(check(agent, tool, args, policy=policy), Allow):
        return False
    t = str(tool).lower()
    ft = policy.rules["file_tools"]
    if t in ft["read"] or t in ft["write"]:
        return False
    if t != "bash":
        return True
    safe = {s.casefold() for s in _gray_cfg(policy).get("known_safe", [])}
    for seg in split_command(str(args.get("command", ""))):
        for argv in _expand(seg, policy):
            if _cmd_name(argv[0]) not in safe:
                return True
    return False


def _never_send(tool: str, args: dict, policy: Policy) -> bool:
    text = f"{tool} " + json.dumps(args, ensure_ascii=False, default=str)
    return any(re.search(p, text, re.I) for p in _gray_cfg(policy).get("never_send", []))


def check_gated(
    agent: str,
    tool: str,
    args: dict | None = None,
    *,
    policy: Policy | None = None,
    decider=None,
    threshold: float | None = None,
) -> Decision:
    """Kural listesi + gri alanda opsiyonel Decider.

    Decider yalniz `is_gray` icin sorulur ve yalniz Allow'a terfi ettirebilir
    (cevap `True` ve probability >= esik). Deny/NeedsApproval degismez ve Decider cagrilmaz.
    Hata, bos/bozuk yanit, dusuk guven, hassas arguman: NeedsApproval.
    """
    policy = policy or _default_policy()
    args = args or {}
    base = check(agent, tool, args, policy=policy)
    if decider is None or not isinstance(base, Allow):
        return base
    if not is_gray(agent, tool, args, policy=policy):
        return base
    if threshold is None:
        threshold = float(_gray_cfg(policy).get("promote_threshold", GRAY_THRESHOLD))
    if not 0.0 < threshold <= 1.0:
        raise ValueError("esik (0, 1] araliginda olmali")
    if _never_send(tool, args, policy):
        return NeedsApproval("gri alan: hassas arguman, otomatik karar verilmedi")
    from core.decider import Question  # tembel: kural katmani decider'a bagimli degil

    q = Question("tool_safe", GRAY_QUESTION, "yes_no")
    state = {"agent": agent, "tool": str(tool), "args": args}
    try:
        res = decider.decide(state, [q], data_class=GRAY_DATA_CLASS)
        d = res[0] if isinstance(res, list) and len(res) == 1 else None
        ok = d is not None and d.answer is True and float(d.probability) >= threshold
    except Exception:  # noqa: BLE001 - karar hatasi guvenli tarafa duser
        ok = False
    if ok:
        return Allow()
    return NeedsApproval("gri alan: otomatik karar guvenli bulmadi, onay gerekli")
