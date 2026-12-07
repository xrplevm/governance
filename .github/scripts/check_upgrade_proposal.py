import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

RPCS = {
    "mainnet": "https://cosmos-rpc.xrplevm.org",
    "testnet": "https://cosmos-rpc.testnet.xrplevm.org",
    "devnet": "https://cosmos-rpc.devnet.xrplevm.org",
}
UPGRADE_TYPE = "/cosmos.upgrade.v1beta1.MsgSoftwareUpgrade"
ALLOWED_REPO = ("xrplevm", "node")
CHECKSUM_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
COMMENT_MARKER = "<!-- upgrade-proposal-check -->"
SAMPLE_BLOCKS = 5000
MAX_HTTP_BYTES = 1_048_576
MAX_REPORT_CHARS = 60_000


class HttpsOnlyRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).scheme != "https":
            raise ValueError("Blocked non-HTTPS redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = build_opener(HttpsOnlyRedirectHandler())


def fetch_bytes(url, gh=False):
    if urlparse(url).scheme != "https":
        raise ValueError("Only HTTPS URLs are allowed")
    req = Request(url, headers={"User-Agent": "xrplevm-governance-check"})
    if gh:
        req.add_header("Accept", "application/vnd.github+json")
        if token := os.environ.get("GITHUB_TOKEN"):
            req.add_unredirected_header("Authorization", f"Bearer {token}")
    with OPENER.open(req, timeout=15) as res:
        data = res.read(MAX_HTTP_BYTES + 1)
    if len(data) > MAX_HTTP_BYTES:
        raise ValueError(f"Response exceeds {MAX_HTTP_BYTES} bytes")
    return data


def fetch_json(url, gh=False):
    data = json.loads(fetch_bytes(url, gh=gh))
    if not isinstance(data, dict):
        raise ValueError("Unexpected JSON response type")
    return data


def md_code(value, max_len=120):
    text = re.sub(r"[\r\n]+", " ", str(value)).replace("`", "").replace("|", "\\|").replace("@", "@\u200b")
    if len(text) > max_len:
        text = text[:max_len] + "..."
    return f"`{text}`"


def parse_time(ts):
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", ts).replace("Z", "+00:00"))


def fmt_duration(sec):
    mins = max(0, round(sec / 60))
    days, rem = divmod(mins, 1440)
    hours, mins = divmod(rem, 60)
    return " ".join(p for p in (f"{days}d" * bool(days), f"{hours}h" * bool(days or hours), f"{mins}m") if p)


@lru_cache(maxsize=None)
def get_chain_state(network):
    rpc = RPCS[network]
    sync = fetch_json(f"{rpc}/status")["result"]["sync_info"]
    latest = int(sync["latest_block_height"])
    latest_t = parse_time(sync["latest_block_time"])
    sample = max(max(1, int(sync["earliest_block_height"])), latest - SAMPLE_BLOCKS)
    sample_t = parse_time(fetch_json(f"{rpc}/block?height={sample}")["result"]["block"]["header"]["time"])
    avg_sec = (latest_t - sample_t).total_seconds() / (latest - sample)
    return latest, latest_t, avg_sec


@lru_cache(maxsize=None)
def get_release(tag):
    owner, repo = ALLOWED_REPO
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{quote(tag, safe='')}"
    try:
        data = fetch_json(api_url, gh=True)
    except HTTPError as e:
        return None if e.code == 404 else f"GitHub API HTTP {e.code}"
    except Exception as e:
        return str(e)

    raw_assets = data.get("assets")
    if not isinstance(raw_assets, list):
        return "Malformed release assets response"

    assets = {a["name"]: (a.get("digest") or "").lower() for a in raw_assets if isinstance(a, dict) and isinstance(a.get("name"), str)}
    if any(k != "checksums.txt" and not v for k, v in assets.items()):
        txt_url = next((a.get("browser_download_url") for a in raw_assets if isinstance(a, dict) and a.get("name") == "checksums.txt"), None)
        if isinstance(txt_url, str) and urlparse(txt_url).scheme == "https" and urlparse(txt_url).hostname in CHECKSUM_HOSTS:
            try:
                for line in fetch_bytes(txt_url).decode("utf-8", errors="replace").splitlines():
                    if m := re.match(r"^([a-fA-F0-9]{64})\s+\*?(.+)$", line.strip()):
                        if not assets.get(m.group(2)):
                            assets[m.group(2)] = f"sha256:{m.group(1).lower()}"
            except Exception:
                pass
    return assets


def check_height(network, raw_height):
    try:
        target = int(raw_height)
    except (TypeError, ValueError):
        return [f"- :warning: Invalid target height: {md_code(raw_height)}"], False
    if network not in RPCS or target <= 0:
        return [f"- :warning: Skipped height check (network={md_code(network)}, height={md_code(target)})."], False
    try:
        latest, latest_t, avg_sec = get_chain_state(network)
        if target <= latest:
            return [
                f"- Target height: `{target:,}` | Current: `{latest:,}` ({latest_t:%Y-%m-%d %H:%M} UTC)",
                f"- :x: **Target height is in the past** ({latest - target:,} blocks ago)",
            ], True

        rem_sec = (target - latest) * avg_sec
        eta = latest_t + timedelta(seconds=rem_sec)
        return [
            f"- Target height: `{target:,}` | Current: `{latest:,}` ({latest_t:%Y-%m-%d %H:%M} UTC)",
            f"- Estimated time: **{eta:%Y-%m-%d %H:%M} UTC** (~{fmt_duration(rem_sec)} remaining, {avg_sec:.2f}s/block)",
        ], False
    except Exception as e:
        return [f"- :warning: RPC check failed ({RPCS[network]}): {md_code(e)}"], False


def check_binaries(raw_info):
    if not raw_info:
        return [":warning: No `binaries` declared in `plan.info`."], False
    try:
        info = json.loads(raw_info) if isinstance(raw_info, str) else raw_info
        binaries = info.get("binaries") if isinstance(info, dict) else None
    except Exception as e:
        return [f":warning: Could not parse `plan.info`: {md_code(e)}"], False
    if not isinstance(binaries, dict) or not binaries:
        return [":warning: No `binaries` declared in `plan.info`."], False

    rows, suggested, failed = [], {}, False
    for platform, raw_url in binaries.items():
        if not isinstance(raw_url, str):
            rows.append(f"| {md_code(platform)} | {md_code(raw_url)} | Missing | :warning: Binary URL is not a string |")
            continue

        url = urlparse(raw_url)
        given = (parse_qs(url.query).get("checksum") or [None])[0]
        short = md_code(given[:19] + "..." if len(given) > 22 else given) if given else "Missing"
        m = re.match(r"^/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$", url.path) if url.scheme == "https" and url.netloc == "github.com" else None

        if not m:
            rows.append(f"| {md_code(platform)} | {md_code(Path(url.path).name or raw_url)} | {short} | :warning: Expected `https://github.com/xrplevm/node/releases/download/...` (not verified) |")
            suggested[platform] = raw_url
            continue

        owner, repo, tag, asset = (unquote(x) for x in m.groups())
        if (owner, repo) != ALLOWED_REPO:
            rows.append(f"| {md_code(platform)} | {md_code(asset)} | {short} | :warning: Repo {md_code(f'{owner}/{repo}')} is not `xrplevm/node` (not verified) |")
            suggested[platform] = raw_url
            continue

        if not tag or tag in {".", ".."} or "/" in tag or "\\" in tag:
            rows.append(f"| {md_code(platform)} | {md_code(asset)} | {short} | :warning: Invalid release tag {md_code(tag)} (not verified) |")
            suggested[platform] = raw_url
            continue

        release = get_release(tag)
        if release is None:
            note = f"Release {md_code(tag)} not found (404 / private)" + ("; checksum not verified" if given else " and no checksum")
            status = f":warning: {note}"
        elif isinstance(release, str):
            status = f":warning: Could not query release {md_code(tag)} ({md_code(release)})"
        elif asset not in release:
            status = f":warning: Asset not found in release {md_code(tag)} (404)"
        elif not given:
            status = ":warning: No checksum in URL (confirm intentional)"
            if release[asset]:
                suggested[platform] = f"{raw_url}{'&' if '?' in raw_url else '?'}checksum={release[asset]}"
        elif not release[asset]:
            status = f":warning: Release {md_code(tag)} has no checksum metadata"
        elif not given.lower().startswith("sha256:"):
            status = ":warning: Only `sha256:` checksums can be verified"
        elif given.lower() == release[asset]:
            status = ":white_check_mark: Checksum matches release"
        else:
            status = f":x: **Checksum mismatch** (release: `{release[asset][:19]}...`)"
            failed = True

        suggested.setdefault(platform, raw_url)
        rows.append(f"| {md_code(platform)} | {md_code(asset)} | {short} | {status} |")

    lines = ["| Platform | Asset | Checksum | Status |", "| --- | --- | --- | --- |", *rows]
    if any(suggested.get(k) != v for k, v in binaries.items() if k in suggested):
        snippet = json.dumps({"binaries": suggested}, indent=2).replace("```", "\\`\\`\\`")
        lines += ["", "<details><summary>Copy-paste <code>binaries</code> with checksums</summary>", "", "```json", snippet, "```", "</details>"]
    return lines, failed


def check_file(file_path):
    norm = file_path.removeprefix("./").replace("\\", "/")
    net_match = re.search(r"(?:^|/)proposals/(mainnet|testnet|devnet)/[^/]+/proposal\.json$", norm)
    network = net_match.group(1) if net_match else None

    try:
        proposal = json.loads(Path(file_path).read_text(encoding="utf-8"))
        if not isinstance(proposal, dict):
            raise ValueError("Top-level JSON value must be an object")
        raw_msgs = proposal.get("messages", [])
        if not isinstance(raw_msgs, list):
            raise ValueError("`messages` must be a list")
    except Exception as e:
        return [f"#### {md_code(norm)}\n\n:warning: Could not parse proposal JSON: {md_code(e)}\n"], False

    sections, failed = [], False
    for msg in raw_msgs:
        if not isinstance(msg, dict) or msg.get("@type") != UPGRADE_TYPE:
            continue
        plan = msg.get("plan") if isinstance(msg.get("plan"), dict) else {}
        h_lines, h_fail = check_height(network, plan.get("height"))
        b_lines, b_fail = check_binaries(plan.get("info"))
        failed |= h_fail or b_fail
        sections.append("\n".join([
            f"#### {md_code(norm)} ({md_code(plan.get('name') or 'unnamed')})",
            "",
            f"**Block height ({md_code(network or 'unknown')})**",
            *h_lines,
            "",
            "**Binaries & checksums**",
            "",
            *b_lines,
            "",
        ]))
    return sections, failed


def main():
    parser = argparse.ArgumentParser(description="Validate Cosmos software upgrade proposals.")
    parser.add_argument("--out", type=Path, help="Write Markdown report to this file.")
    parser.add_argument("files", nargs="+", help="Proposal JSON files to inspect.")
    args = parser.parse_args()

    sections, failed = [], False
    for file_path in args.files:
        file_sections, file_failed = check_file(file_path)
        sections.extend(file_sections)
        failed |= file_failed

    if not sections:
        return

    report = "\n".join([COMMENT_MARKER, "### Upgrade Proposal Check", "", *sections])
    if len(report) > MAX_REPORT_CHARS:
        report = report[:MAX_REPORT_CHARS] + "\n\n*(Report truncated)*\n"

    if args.out:
        args.out.write_text(report, encoding="utf-8")
    else:
        print(report)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
