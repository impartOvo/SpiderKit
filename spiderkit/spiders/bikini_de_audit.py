"""Compare a retained PulsarFetch run against independently collected rows."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

from .bikini_de import ASIN, NODE, atomic_json, board_url, detail_asin, page_ranks, read_json

BOARD_FIELDS = ("rank", "asin", "sourcePage", "title", "price", "currency", "priceRaw",
                "rating", "ratingRaw", "ratingCount", "ratingCountRaw", "thumb", "pdpPath")
DETAIL_FIELDS = ("asin", "actual_asin", "status", "httpStatus", "url", "title", "price",
                 "currency", "priceRaw", "listPrice", "rating", "ratingCount", "bulletsPresent",
                 "bullets", "description")


def present(value):
    return value is not None and value not in ("", [], {})


def availability(rows):
    fields = sorted({key for row in rows for key in row})
    return {field: {"present": sum(field in row for row in rows),
                    "nonempty": sum(present(row.get(field)) for row in rows)}
            for field in fields}


def read_baseline(folder):
    paths = [folder / "run.json", folder / "board.json", *sorted((folder / "pdp").glob("*.json"))]
    identities = []
    payloads = []
    for path in paths:
        body = path.read_bytes()
        identities.append((path.relative_to(folder).as_posix(), sha256(body).hexdigest()))
        payloads.append(json.loads(body.decode("utf-8-sig")))
    run, source, *detail_list = payloads
    for entry in (run, source):
        if (entry.get("marketplace") != "德国" or entry.get("department") != "fashion"
                or str(entry.get("node")) != NODE or entry.get("requestedPages") != [1, 2]):
            raise ValueError("PulsarFetch 批次的站点、部门、类目节点或页数不符")
    if run["status"] != "complete":
        raise ValueError("PulsarFetch 基准批次未完成")
    start, end = (datetime.fromisoformat(run[key].replace("Z", "+00:00"))
                  for key in ("startedAt", "finishedAt"))
    for page in source["pages"]:
        board_url(page["url"], page["page"])
        if page["status"] != "ok" or page["cards"] != 50:
            raise ValueError("PulsarFetch 页状态或条数与 Top 100 不符")
    if sorted(page["page"] for page in source["pages"]) != [1, 2]:
        raise ValueError("PulsarFetch 缺页或重复页")
    board = source["rawCards"]
    if (len(board) != 100 or sorted(row["rank"] for row in board) != list(range(1, 101))
            or len({row["asin"] for row in board}) != 100 or any(
                not ASIN.fullmatch(row["asin"]) or row["rank"] not in page_ranks(row["sourcePage"])
                for row in board
            )):
        raise ValueError("PulsarFetch 榜单的排名、身份或页归属不完整")
    details = {}
    for path, row in zip(paths[2:], detail_list, strict=True):
        asin = path.stem
        actual = detail_asin(row["url"])
        fetched_at = datetime.fromisoformat(row["fetchedAt"].replace("Z", "+00:00"))
        if (row["asin"] != asin or not actual or not start <= fetched_at <= end
                or row["status"] != "ok" or row["httpStatus"] != 200):
            raise ValueError("详情身份、响应状态或时间不属于本批次")
        blocks = row.get("blocks") or []
        details[asin] = {**row, "actual_asin": actual, "bullets": [item["text"] for item in blocks
                                                                  if item.get("source") == "bullet"]}
    if set(details) != {row["asin"] for row in board}:
        raise ValueError("基准的榜单与详情未能逐条对上")
    summary = {
        "snapshot": folder.name, "node": NODE, "site": "Amazon.de", "department": "fashion",
        "started_at": run["startedAt"], "finished_at": run["finishedAt"],
        "input_digest": sha256(json.dumps(identities).encode()).hexdigest(),
        "page_counts": dict(sorted(Counter(row["sourcePage"] for row in board).items())),
        "board_count": len(board), "detail_count": len(details),
        "same_identity": sum(key == value["actual_asin"] for key, value in details.items()),
        "related_or_redirected": [
            {"rank": row["rank"], "board_asin": row["asin"], "actual_asin": details[row["asin"]]["actual_asin"]}
            for row in board if row["asin"] != details[row["asin"]]["actual_asin"]
        ],
        "board_currency": dict(Counter(row["currency"] or "未确认" for row in board)),
        "detail_currency": dict(Counter(row["currency"] or "未确认" for row in details.values())),
        "board_fields": availability(board), "detail_fields": availability(list(details.values())),
    }
    return board, details, summary


def comparable(field, value):
    if value is None:
        return None
    if field in {"price", "listPrice", "rating"}:
        return Decimal(str(value))
    if field == "title" and isinstance(value, str):
        return " ".join(value.split())
    return value


def differences(board, details, observed):
    actual = {row["rank"]: row for row in observed["board"]}
    all_ranks = Counter(row["rank"] for row in observed["board"])
    all_ids = Counter(row["asin"] for row in observed["board"])
    rows = []
    for field, counts in (("rank", all_ranks), ("asin", all_ids)):
        rows.extend({"scope": "board", "field": field, "state": "duplicate",
                     "observed": value, "occurrences": count}
                    for value, count in counts.items() if count > 1)
    for row in board:
        rank, asin = row["rank"], row["asin"]
        position = {"page": row["sourcePage"], "rank": rank, "asin": asin}
        if rank not in actual:
            rows.append({**position, "scope": "board", "field": "rank", "state": "missing"})
            continue
        for scope, expected, received, fields in (
            ("board", row, actual[rank], BOARD_FIELDS),
            ("detail", details[asin], observed["details"].get(asin), DETAIL_FIELDS),
        ):
            if received is None:
                detail_error = observed.get("detail_errors", {}).get(asin)
                rows.append({**position, "scope": scope, "field": "record", "state": "missing",
                             "reason": detail_error or "无独立详情材料或未采到"})
                continue
            for field in fields:
                expected_value, actual_value = expected.get(field), received.get(field)
                if field not in received or field not in expected:
                    rows.append({**position, "scope": scope, "field": field, "state": "unavailable"})
                elif comparable(field, expected_value) != comparable(field, actual_value):
                    rows.append({**position, "scope": scope, "field": field, "state": "different",
                                 "expected": expected_value, "observed": actual_value})
    rows.extend({"rank": rank, "scope": "board", "field": "rank", "state": "unexpected"}
                for rank in sorted(actual.keys() - {row["rank"] for row in board}))
    return rows


def audit(baseline_path, output, collected_path=None):
    board, details, summary = read_baseline(baseline_path)
    observed = read_json(collected_path) if collected_path is not None else None
    if observed is not None and (observed["kind"], observed["snapshot"], observed["node"]) != (
        "captured", summary["snapshot"], NODE
    ):
        raise ValueError("真实对账只接受与 PulsarFetch 同批的独立 HTML 采集结果")
    if observed is not None:
        start = datetime.fromisoformat(summary["started_at"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(summary["finished_at"].replace("Z", "+00:00"))
        stamps = [entry["observed_at"] for entry in observed["sources"]]
        stamps.extend(item["observed_at"] for item in observed["details"].values())
        if len(observed["sources"]) != 2 or any(
            not start <= datetime.fromisoformat(stamp) <= end for stamp in stamps
        ):
            raise ValueError("独立 HTML 的留存时点不属于该基准运行")
    changes = differences(board, details, observed) if observed is not None else []
    compared = observed is not None
    state = {
        "baseline": summary, "compared": compared, "differences": changes,
        "compared_board_ranks": len({row["rank"] for row in board} & {
            row["rank"] for row in observed["board"]}) if compared else 0,
        "compared_details": len(set(details) & set(observed["details"])) if compared else 0,
        "unimplemented_baseline_fields": {
            "board": sorted(set(summary["board_fields"]) - set(BOARD_FIELDS)),
            "detail": sorted(set(summary["detail_fields"]) - set(DETAIL_FIELDS)),
        },
        "status": "not_compared" if not compared else
                  "matched_supported_fields" if observed["complete"] and not changes else "differences_or_partial",
    }
    output.mkdir(parents=True, exist_ok=True)
    atomic_json(output / "audit.json", state)
    headers = [
        "# 德国泳装 Top 100 真实基准与差异表",
        "",
        f"基准批次 {summary['snapshot']}，Amazon.de / fashion / {NODE}。",
        f"实际已比对榜位 {state['compared_board_ranks']}，详情 {state['compared_details']}。",
        "",
    ]
    if not compared:
        headers.extend([
            "仅检查 PulsarFetch 基准。缺同批独立榜单及详情 HTML，真实字段比较待验证。",
            "",
            "| 名次 | 榜单 ASIN | 详情实际 ASIN | 基准关系 | SpiderKit 差异 |",
            "|---:|---|---|---|---|",
        ])
        for row in sorted(board, key=lambda item: item["rank"]):
            asin = row["asin"]
            actual = details[asin]["actual_asin"]
            relation = "一致" if actual == asin else "实际 ASIN 不同"
            headers.append(f"| {row['rank']} | {asin} | {actual} | {relation} | 待验证 |")
    else:
        headers.extend(["| 页 | 名次 | 榜单 ASIN | 项目 | 字段 | 判定 |",
                        "|---|---:|---|---|---|---|"])
        for change in changes:
            headers.append("| " + " | ".join(str(change.get(key, "")) for key in
                           ("page", "rank", "asin", "scope", "field", "state")) + " |")
        headers.extend(["", "对比值、空值及缺失原因见同目录 audit.json。"])
    report = output / "第十三轮对账差异表.md"
    report.write_text("\n".join(headers) + "\n", encoding="utf-8")
    return state
