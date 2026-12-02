#!/usr/bin/env python3
"""拉取多个 OJ 的做题统计，写成 Hugo 能直接读的 data/ojhunt.json。

为什么需要这个脚本：OJHunt Lite 是 Python 爬虫，静态站没法在浏览器里跑它。
所以由 CI 在构建前跑一次，把结果落成 JSON，Hugo 构建时读这个 JSON 渲染「进程」页。

用法:
    python tools/ojhunt-fetch.py                     # 读 ojhunt.config.yaml，写 data/ojhunt.json
    python tools/ojhunt-fetch.py --dry-run           # 只打印将要执行的命令，不联网
    python tools/ojhunt-fetch.py --from-json x.json  # 不联网，只做后处理（测试用）
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "ojhunt.config.yaml"
DEFAULT_OUTPUT = ROOT / "data" / "ojhunt.json"

# 只保留页面要用的字段。solved_list 是几千个题目 ID，留着会让 JSON 和提交记录白白变胖
KEEP_FIELDS = ("crawler", "title", "username", "success", "solved", "submissions", "error")

# ------------------------------------------------------------
#  本地补充抓取
# ------------------------------------------------------------
# 有些平台的 crawler 在 OJHunt Lite 里已经被归档（不在 src/ojhunt/crawlers 下），
# 但页面上还是想显示。这类平台没法交给 ojhunt 跑，就由本文件自己抓，
# 结果和 ojhunt 的输出拼在一起，对 Hugo 来说完全一样。
#
# 目前只有一个：
#   leetcode_cn   力扣中国站 leetcode.cn。注意国际站是 crawler: leetcode，
#                 两个站的账号不通用，leetcode.cn 的用户名在国际站查不到。
LOCAL_CRAWLERS = ("leetcode_cn",)

_LEETCODE_CN_URL = "https://leetcode.cn/graphql"
# numAcceptedQuestions 是「各难度 AC 的题目数」，加起来就是通过数。
# leetcode.cn 没有公开的提交次数，所以 submissions 只能记 0（页面上不显示这一列）。
#
# 为什么还要多查一个 userProfilePublicProfile：用户不存在时，leetcode.cn 不会报错，
# 而是返回一个空的 numAcceptedQuestions，跟「一题都没过」长得一模一样。
# 只有 publicProfile 为 null 才能确定是查无此人。
_LEETCODE_CN_QUERY = """
query userQuestionProgress($userSlug: String!) {
  userProfilePublicProfile(userSlug: $userSlug) { username }
  userProfileUserQuestionProgress(userSlug: $userSlug) {
    numAcceptedQuestions { difficulty count }
  }
}
"""


def fetch_leetcode_cn(username: str) -> dict:
    """查力扣中国站，返回和 ojhunt 相同形状的一条 result。"""
    import urllib.error
    import urllib.request

    result = {
        "crawler": "leetcode_cn",
        "title": "LeetCode（力扣）",
        "username": username,
        "success": False,
    }
    body = json.dumps(
        {"query": _LEETCODE_CN_QUERY, "variables": {"userSlug": username}}
    ).encode("utf-8")
    request = urllib.request.Request(
        _LEETCODE_CN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Referer": "https://leetcode.cn/",
            "User-Agent": "ojhunt-fetch/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        result["error"] = f"请求失败：{exc}"
        return result

    data = payload.get("data") or {}
    if not data.get("userProfilePublicProfile"):
        errors = payload.get("errors") or []
        message = errors[0].get("message") if errors else "用户不存在"
        result["error"] = str(message)
        return result

    progress = data.get("userProfileUserQuestionProgress") or {}
    counts = progress.get("numAcceptedQuestions") or []
    result.update(
        success=True,
        solved=sum(int(item.get("count") or 0) for item in counts),
        submissions=0,
    )
    return result


LOCAL_FETCHERS = {"leetcode_cn": fetch_leetcode_cn}


def load_config(path: Path) -> dict:
    """读取配置。.json 用标准库，.yaml 需要 pyyaml（CI 里会装）。"""
    if not path.exists():
        raise SystemExit(f"找不到配置文件：{path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml
    except ImportError:
        raise SystemExit(
            "读 YAML 配置需要 pyyaml。\n"
            "  python -m pip install pyyaml\n"
            "（CI 里已经装了；本地只是想看看命令长什么样，可以先装这个包。）"
        ) from None
    return yaml.safe_load(text) or {}


def iter_accounts(config: dict) -> list[dict]:
    """把 accounts 规整成 {crawler, username, title}，跳过没填完的。

    title 是可选的显示名覆盖，留空就用 crawler 自带的标题（见 apply_titles）。
    """
    accounts: list[dict] = []
    for index, account in enumerate(config.get("accounts") or [], start=1):
        if not isinstance(account, dict):
            print(f"跳过第 {index} 项：格式应该是带 crawler / username 的映射", file=sys.stderr)
            continue
        crawler = str(account.get("crawler") or "").strip()
        username = str(account.get("username") or "").strip()
        if not crawler or not username:
            # 空 username 是“还没填”的正常状态，不是错误，所以只提示不报错
            print(f"跳过第 {index} 项：crawler 或 username 为空", file=sys.stderr)
            continue
        accounts.append(
            {
                "crawler": crawler,
                "username": username,
                "title": str(account.get("title") or "").strip(),
            }
        )
    return accounts


def collect_targets(accounts: list[dict]) -> list[str]:
    """把账号转成 ojhunt 要的 username@crawler 参数，本地实现的那几个不交给它。"""
    return [
        f"{a['username']}@{a['crawler']}"
        for a in accounts
        if a["crawler"] not in LOCAL_FETCHERS
    ]


def collect_local_targets(accounts: list[dict]) -> list[dict]:
    """挑出由本文件自己抓的账号。"""
    return [a for a in accounts if a["crawler"] in LOCAL_FETCHERS]


def apply_titles(payload: dict, accounts: list[dict]) -> dict:
    """把配置里写的 title 覆盖到结果上。

    模板里的取法是 `or .title (index $names .crawler) .crawler`，也就是 JSON 里的
    title 优先。所以改显示名必须在这里改数据，光改 ojhunt.html 里的 $names 表
    对已经有 title 的平台是无效的。
    """
    overrides = {a["crawler"]: a["title"] for a in accounts if a["title"]}
    if not overrides:
        return payload
    for row in payload.get("results") or []:
        title = overrides.get(row.get("crawler"))
        if title:
            row["title"] = title
    return payload


def merge_local_results(payload: dict, local_results: list[dict]) -> dict:
    """把本地抓到的结果并进 ojhunt 的输出。

    summary 里的 ok / failed 先删掉，让 normalize() 按合并后的 results 重新数，
    否则本地平台永远不计入「N 个平台」。
    """
    if not local_results:
        return payload
    payload.setdefault("results", []).extend(local_results)
    summary = payload.setdefault("summary", {})
    extra = sum(int(r.get("solved") or 0) for r in local_results if r.get("success"))
    summary["unique_solved"] = int(summary.get("unique_solved") or 0) + extra
    summary.pop("ok", None)
    summary.pop("failed", None)
    return payload


def ojhunt_command(targets: list[str]) -> list[str]:
    """拼出执行 ojhunt 的命令。

    优先用当前解释器的模块形式（python -m ojhunt）：CI 里 pip 有时会把脚本装到
    ~/.local/bin 这种不在 PATH 上的目录，直接调 `ojhunt` 会找不到，而模块形式始终指向
    装了包的那个解释器。
    """
    if importlib.util.find_spec("ojhunt") is not None:
        return [sys.executable, "-m", "ojhunt", "--json", *targets]

    exe = shutil.which("ojhunt")
    if exe is not None:
        return [exe, "--json", *targets]

    raise SystemExit(
        "没有找到 ojhunt。安装：\n"
        "  python -m pip install ojhunt\n"
        "  # 或 pipx install ojhunt"
    )


def run_ojhunt(targets: list[str]) -> dict:
    """执行 ojhunt --json，返回解析后的结果。"""
    cmd = ojhunt_command(targets)
    print("执行：" + " ".join(cmd), file=sys.stderr)
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")

    # --json 模式下进度信息走 stderr，转出来方便在 Actions 日志里看
    if proc.stderr.strip():
        print(proc.stderr.rstrip(), file=sys.stderr)

    if not proc.stdout.strip():
        raise SystemExit(f"ojhunt 没有输出 JSON（退出码 {proc.returncode}）")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"ojhunt 输出的不是合法 JSON：{exc}") from None


def retry_failures(payload: dict, targets: list[str], attempts: int = 2, delay: float = 6.0) -> dict:
    """对失败的平台单独重试，成功的不再重复打扰对方服务器。

    洛谷这类站会对机房 IP 限流，同一批请求里偶发失败，隔几秒重试多半就过了。
    """
    results = payload.get("results") or []
    for attempt in range(1, attempts + 1):
        failed = [r for r in results if not r.get("success")]
        if not failed:
            break
        retry_targets = [
            f"{r.get('username')}@{r.get('crawler')}"
            for r in failed
            if f"{r.get('username')}@{r.get('crawler')}" in targets
        ]
        if not retry_targets:
            break
        time.sleep(delay * attempt)
        print(f"第 {attempt} 次重试：{' '.join(retry_targets)}", file=sys.stderr)
        again = run_ojhunt(retry_targets).get("results") or []
        fixed = {(r.get("crawler"), r.get("username")): r for r in again if r.get("success")}
        for index, row in enumerate(results):
            replacement = fixed.get((row.get("crawler"), row.get("username")))
            if replacement:
                results[index] = replacement
    return payload


def normalize(payload: dict, generated_at: str | None = None) -> dict:
    """裁剪 + 补时间戳，得到最终写盘的形状。"""
    results = [
        {field: raw[field] for field in KEEP_FIELDS if field in raw}
        for raw in (payload.get("results") or [])
    ]
    summary = payload.get("summary") or {}
    ok = sum(1 for r in results if r.get("success"))
    return {
        "generated_at": generated_at
        or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source": "ojhunt-lite",
        "results": results,
        "summary": {
            "unique_solved": summary.get("unique_solved", 0),
            "total_submissions": summary.get("total_submissions", 0),
            "ok": summary.get("ok", ok),
            "failed": summary.get("failed", len(results) - ok),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="把 OJHunt Lite 的查询结果写成 data/ojhunt.json")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="账号配置（默认 ojhunt.config.yaml）")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出路径（默认 data/ojhunt.json）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的命令，不联网、不写文件")
    parser.add_argument("--from-json", type=Path, help="跳过抓取，直接后处理一个已有的 ojhunt JSON")
    args = parser.parse_args()

    if args.from_json:
        payload = json.loads(args.from_json.read_text(encoding="utf-8"))
    else:
        accounts = iter_accounts(load_config(args.config))
        targets = collect_targets(accounts)
        local_targets = collect_local_targets(accounts)
        if not targets and not local_targets:
            print("没有需要查询的账号（ojhunt.config.yaml 里的 username 都是空的？）", file=sys.stderr)
            return 0
        if args.dry_run:
            if targets:
                print("将要执行：ojhunt --json " + " ".join(targets))
            for a in local_targets:
                print(f"将要在本地抓取：{a['username']}@{a['crawler']}")
            for a in accounts:
                if a["title"]:
                    print(f"显示名：{a['crawler']} → {a['title']}")
            return 0
        payload = run_ojhunt(targets) if targets else {}
        payload = retry_failures(payload, targets)
        local_results = [
            LOCAL_FETCHERS[a["crawler"]](a["username"]) for a in local_targets
        ]
        payload = merge_local_results(payload, local_results)
        payload = apply_titles(payload, accounts)

    data = normalize(payload)
    summary = data["summary"]

    # 失败原因必须打进日志，否则 Actions 里只能看到页面上那句「查询失败」，
    # error 字段一直躺在 data/ojhunt.json 里没人读（日志要授权的，事后也翻不到）。
    for row in data["results"]:
        if not row.get("success"):
            print(
                f"查询失败：{row.get('crawler')} / {row.get('username')} → "
                f"{row.get('error') or '（ojhunt 没给错误信息）'}",
                file=sys.stderr,
            )

    # 一个都没成功时保留上一次的好数据，别用一堆空值把页面覆盖掉
    if summary["ok"] == 0 and summary["failed"] > 0:
        print(
            f"所有 {summary['failed']} 个平台都查询失败，保留原有 {args.output} 不动。",
            file=sys.stderr,
        )
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"写入 {args.output}：{summary['unique_solved']} 题 / "
        f"{summary['total_submissions']} 次提交"
        f"（{summary['ok']} 成功，{summary['failed']} 失败）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
