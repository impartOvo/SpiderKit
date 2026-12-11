"""Self-owned dynamic pages for the German Top 100 offline acceptance."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from spiderkit.spiders.bikini_de import NODE, atomic_json, page_ranks, read_json, sha256

ROOT = Path(__file__).resolve().parent.parent
STAMP = "2026-12-10T12:00:00Z"
ORIGIN = "https://www.amazon.de"


def asin(rank):
    return f"T{rank:09d}"


def write_html(folder, filename, content, url):
    path = folder / filename
    body = content.encode("utf-8")
    path.write_bytes(body)
    return {"html": filename, "url": url, "status": 200, "observed_at": STAMP,
            "sha256": sha256(body).hexdigest()}


def card(rank):
    price = "" if rank == 5 else '<span class="p13n-sc-price">21,50 €</span>'
    return (f'<div id="gridItemRoot" data-asin="{asin(rank)}"><span class="zg-bdg-text">#{rank}</span>'
            f'<a href="/dp/{asin(rank)}"><span class="line-clamp">Test {rank}</span></a>{price}</div>')


def board_page(page, mode, frozen, gap, delay):
    ids = list(page_ranks(page))
    initial = [rank for rank in ids[:30] if rank != gap]
    middle = [rank for rank in ids[30:42] if rank != gap]
    tail = [rank for rank in ids[42:] if rank != gap]
    if mode == "replace":
        middle.reverse()
        tail.reverse()
    batches = json.dumps(["".join(map(card, middle)), "".join(map(card, tail))])
    script = "" if frozen else f"""
<script>
  const data = {batches};
  const container = document.querySelector("main");
  let stage = 0, busy = false;
  addEventListener("scroll", () => {{
    if (busy || stage >= data.length) return;
    busy = true;
    const next = stage++;
    setTimeout(() => {{
      if ({json.dumps(mode)} === "replace") container.innerHTML = data[next];
      else container.insertAdjacentHTML("beforeend", data[next]);
      busy = false;
    }}, next ? {delay} : 350);
  }});
</script>"""
    return ('<!doctype html><meta charset="utf-8"><style>body{min-height:2500px}</style>'
            f'<h1>Eigene Testseite</h1><main>{"".join(map(card, initial))}</main>{script}')


def make_fixture(folder, modes=("append", "replace"), *, frozen=False, holes=False, delayed=False):
    folder.mkdir()
    pages = []
    for page, mode in enumerate(modes, 1):
        gap = {1: 47, 2: 95}[page] if holes else None
        data = board_page(page, mode, frozen, gap, 6500 if delayed and page == 2 else 350)
        pages.append({"page": page, **write_html(folder, f"board-{page}.html", data,
                                                f"{ORIGIN}/gp/bestsellers/fashion/{NODE}?pg={page}")})
    details = []
    for rank in range(1, 101):
        related = rank in {24, 88}
        actual = f"V{rank:09d}" if related else asin(rank)
        variant = f'<div id="twister"><button data-asin="{asin(rank)}"></button></div>' if related else ""
        price = "" if rank in {25, 89} else (
            '<div id="corePrice_feature_div"><span class="a-price">'
            '<span class="a-offscreen">25,90 €</span></span></div>'
        )
        content = (f'<!doctype html><meta charset="utf-8"><span id="productTitle">Test {rank}</span>'
                   f'{variant}{price}<div id="feature-bullets"><ul><li>'
                   '<span class="a-list-item">Testpunkt</span></li></ul></div>')
        details.append({"asin": asin(rank), **write_html(folder, f"{asin(rank)}.html", content,
                                                        f"{ORIGIN}/dp/{actual}")})
    manifest = folder / "manifest.json"
    atomic_json(manifest, {"snapshot": folder.name, "node": NODE, "kind": "fixture",
                           "pages": pages, "details": details})
    return manifest


def command(manifest, out, seconds, budget):
    return [sys.executable, "-B", str(ROOT / "run.py"), "bikini-de-top100", "--manifest", str(manifest),
            "--out", str(out), "--wait-seconds", str(seconds), "--page-budget", str(budget)]


def launch(manifest, out, seconds=8, budget=2, expected=0):
    process = subprocess.run(command(manifest, out, seconds, budget), cwd=ROOT,
                             encoding="utf-8", capture_output=True, timeout=80,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if process.returncode != expected:
        raise RuntimeError(process.stderr + "\n" + process.stdout)
    return read_json(out / "collected.json")


def verify_complete(result):
    assert [(r["rank"], r["asin"]) for r in result["board"]] == [(n, asin(n)) for n in range(1, 101)]
    assert len(result["details"]) == 100 and result["complete"]
    assert all(result["details"][asin(n)]["actual_asin"] == f"V{n:09d}" for n in (24, 88))
    assert all(result["details"][asin(n)]["price"] is None for n in (25, 89))
    assert result["board"][4]["price"] is None and result["details"][asin(5)]["price"] == "25.90"
    assert all(page["confirmed"] == 50 and not page["missing"] for page in result["pages"])


def interrupt_after_batch(manifest, out):
    args = command(manifest, out, 12, 2)
    out.mkdir()
    with (out / "interrupted-process.log").open("wb") as log:
        process = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=log,
                                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        try:
            deadline = time.monotonic() + 40
            while process.poll() is None and time.monotonic() < deadline:
                path = out / "swimwear.sqlite"
                if path.exists():
                    try:
                        with sqlite3.connect(path, timeout=0.1) as db:
                            page_counts = dict(db.execute("SELECT page, COUNT(*) FROM board GROUP BY page"))
                        db.close()
                        if page_counts == {1: 50, 2: 42}:
                            return {"pid": process.pid, "page_counts": page_counts}
                    except sqlite3.OperationalError:
                        pass
                time.sleep(.04)
            raise RuntimeError("没有按预期到达第二页第 42 条中断点")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    first_manifest = make_fixture(output / "normal")
    all_rows = launch(first_manifest, output / "all")
    verify_complete(all_rows)
    assert [[frame["confirmed"] for frame in page["views"]] for page in all_rows["pages"]] == [
        [30, 42, 50], [30, 42, 50],
    ], all_rows["pages"]
    assert [[frame["visible"] for frame in page["views"]] for page in all_rows["pages"]] == [
        [30, 42, 50], [30, 12, 8],
    ], all_rows["pages"]

    swapped_manifest = make_fixture(output / "swapped", ("replace", "append"))
    swapped = launch(swapped_manifest, output / "all-swapped")
    verify_complete(swapped)
    assert swapped["board"] == all_rows["board"] and swapped["details"] == all_rows["details"]

    out_paused = output / "paused"
    paused = launch(first_manifest, out_paused, budget=1, expected=2)
    assert len(paused["board"]) == len(paused["details"]) == 50 and paused["read_pages"] == [1]
    resumed = launch(first_manifest, out_paused)
    verify_complete(resumed)
    assert resumed["read_pages"] == [2] and resumed["read_details"] == [asin(i) for i in range(51, 101)]
    assert resumed["board"] == all_rows["board"] and resumed["details"] == all_rows["details"]
    already_full = launch(first_manifest, out_paused)
    assert already_full["read_pages"] == already_full["read_details"] == []

    frozen_manifest = make_fixture(output / "freeze", frozen=True)
    frozen = launch(frozen_manifest, output / "permanent-30", seconds=0.8, expected=2)
    assert [page["missing"] for page in frozen["pages"]] == [list(range(31, 51)), list(range(81, 101))]
    assert len(frozen["board"]) == 60 and not frozen["complete"]

    holes_manifest = make_fixture(output / "holes", holes=True)
    holes = launch(holes_manifest, output / "positions-missing", seconds=3.0, expected=2)
    assert [page["missing"] for page in holes["pages"]] == [[47], [95]]
    assert len(holes["board"]) == 98

    delayed_manifest = make_fixture(output / "delayed", delayed=True)
    killed_out = output / "killed"
    interrupted = interrupt_after_batch(delayed_manifest, killed_out)
    after_kill = launch(delayed_manifest, killed_out, seconds=12)
    verify_complete(after_kill)
    assert after_kill["read_pages"] == [2] and after_kill["pages"][1]["views"][-1]["new"] == 8
    assert after_kill["board"] == all_rows["board"] and after_kill["details"] == all_rows["details"]

    summary = {"normal": all_rows["pages"], "swapped": swapped["pages"], "permanent_30": frozen["pages"],
               "missing_positions": holes["pages"], "paused": paused["pages"],
               "budget_resume": {"pages": resumed["pages"], "read_pages": resumed["read_pages"],
                                 "read_details": len(resumed["read_details"])},
               "completed_rerun": {"read_pages": already_full["read_pages"],
                                   "read_details": already_full["read_details"]},
               "interrupted": interrupted, "after_kill": after_kill["pages"],
               "final_boards_match": True, "final_details_match": True,
               "controlled_detail_records": len(all_rows["details"]), "controlled_variant_redirects": 2,
               "observed_detail_null_prices": 2, "external_requests": 0}
    atomic_json(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    print(json.dumps(run(parser.parse_args().out), indent=2))
