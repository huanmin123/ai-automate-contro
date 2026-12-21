"""Durable barriers between explicitly requested independent library runs."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

from ai_automate_contro.agent import _run_plan
from ai_automate_contro.app.agent_preflight import preflight
from ai_automate_contro.app.agent_run import REQUEST_ID_PATTERN
from ai_automate_contro.debug.fill_binding import _check_path, _tree_digest
from ai_automate_contro.plans.config import load_plan_config
from ai_automate_contro.support.evidence_json import decode_evidence_json


def _digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _save(path: Path, value: dict) -> None:
    # Exclusive creation is also the cross-process claim. Never replace a prior record.
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, allow_nan=False, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def _load(path: Path) -> dict:
    _check_path(path)
    value = decode_evidence_json(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"批次记录格式错误：{path}")
    return value


def _run_id(item_id: str) -> str:
    return "item-" + _digest(item_id)[:48]


def _binding(root: Path, entry: Path) -> str:
    return _digest([str(root.resolve()), str(entry), _tree_digest(entry.parent),
                    load_plan_config(root, entry.parent)])


def _reports(entry: Path, run_id: str, receipt: dict) -> str:
    run = entry.parent / "output" / f"agent-{run_id}"
    _check_path(run, directory=True)
    if receipt != dict(version=1, request_id=run_id, status="passed", output_dir=str(run), error=None):
        raise ValueError(f"批次回执与运行目录不一致：{run_id}")
    hashes = []
    for name in ("state.json", "result.json"):
        path = run / name
        _check_path(path)
        raw = path.read_bytes()
        report = decode_evidence_json(raw)
        required = dict(status="passed", output_dir=str(run), plan_path=str(entry), error=None)
        if (not isinstance(report, dict) or not report.get("finished_at")
                or not required.items() <= report.items()):
            raise ValueError(f"批次运行证据不一致：{path}")
        hashes.append(hashlib.sha256(raw).hexdigest())
    return _digest(hashes)


def _manifest(root: Path, entry: Path, args: dict, folder: Path) -> dict:
    items = args.get("items")
    binding = _binding(root, entry)
    if items is not None:
        ids = [item["item_id"] for item in items]
        if len(set(ids)) != len(ids) or any(not re.fullmatch(REQUEST_ID_PATTERN, key) for key in ids):
            raise ValueError("业务编号不合法或重复")
        for item in items:
            preflight(entry, root, item["variables"])
        expected = dict(batch_id=args["batch_id"], binding=binding, ids=ids, inputs=_digest(items))
    path = folder / "manifest.json"
    if not folder.exists():
        if items is None or args["index"] != 0:
            raise ValueError("批次不存在，必须从 index=0 开始")
        for key in ids:
            run_id = _run_id(key)
            if (folder.parent / f"{run_id}.json").exists() or (entry.parent / "output" / f"agent-{run_id}").exists():
                raise ValueError(f"业务项已预留，禁止跨批次重放：{key}")
        folder.mkdir(parents=True, exist_ok=False)
        _save(path, dict(manifest=expected, fingerprint=_digest(expected)))
    _check_path(folder, directory=True)
    saved = _load(path)
    record = saved["manifest"]
    if not isinstance(record, dict) or saved["fingerprint"] != _digest(record):
        raise ValueError("批次清单损坏")
    if record.get("batch_id") != args["batch_id"] or record.get("binding") != binding:
        raise ValueError("批次、原计划包、项目根或有效配置已变化")
    if items is not None and record != expected:
        raise ValueError("批次任务顺序、业务编号或参数已变化")
    return record


def _progress(entry: Path, folder: Path, manifest: dict, reply: dict) -> None:
    ids = manifest["ids"]
    fingerprint = _digest(manifest)
    for index, item_id in enumerate(ids):
        run_id = _run_id(item_id)
        claim = folder.parent / f"{run_id}.json"
        done = folder / f"done-{index}.json"
        if not claim.exists():
            if done.exists() or (entry.parent / "output" / f"agent-{run_id}").exists():
                raise ValueError(f"业务项缺失预留记录：{item_id}")
            reply["next_index"] = index
            return
        reply.update(run_request_id=run_id, item_id=item_id, output_dir=None)
        if _load(claim) != dict(manifest=fingerprint, index=index):
            raise ValueError(f"业务项已被其他批次预留或记录冲突：{item_id}")
        if not done.exists():
            reply.update(status="unknown", error="已预留，可能仍在运行或回执丢失，请核实，禁止重试。")
            return
        result = _load(done)
        receipt = result["receipt"]
        if (result["manifest"] != fingerprint or receipt["request_id"] != run_id
                or result["receipt_digest"] != _digest(receipt)):
            raise ValueError(f"批次回执归属不符：{item_id}")
        reply["output_dir"] = receipt["output_dir"]
        if receipt["status"] != "passed":
            reply.update(status=receipt["status"], error=receipt["error"])
            return
        if result["reports"] != _reports(entry, run_id, receipt):
            raise ValueError(f"批次运行报告已变化：{item_id}")
        reply["completed"] += 1


def batch_call(root: Path, entry: Path, args: dict) -> dict:
    reply = dict(request_id=args["request_id"], batch_id=args["batch_id"], status="passed",
                 completed=0, next_index=None)
    reserved = False
    try:
        if not re.fullmatch(REQUEST_ID_PATTERN, args["batch_id"]):
            raise ValueError("批次编号不合法")
        if "items" in args and type(args["index"]) is not int:
            raise ValueError("索引必须是整数")
        output = entry.parent / "output"
        batches = output / "batches"
        folder = batches / _digest(args["batch_id"])
        for path in (output, batches):
            if path.exists() or path.is_symlink():
                _check_path(path, directory=True)
        manifest = _manifest(root, entry, args, folder)
        _progress(entry, folder, manifest, reply)
        if "items" not in args or reply["status"] != "passed":
            return reply
        index = args["index"]
        if index != reply["next_index"]:
            raise ValueError("索引与当前进度不符，请先查询 plan_batch_status")
        item = args["items"][index]
        run_id = _run_id(item["item_id"])
        reply.update(item_id=item["item_id"], run_request_id=run_id, output_dir=None, next_index=None)
        fingerprint = _digest(manifest)
        _save(batches / f"{run_id}.json", dict(manifest=fingerprint, index=index))
        reserved = True
        receipt = _run_plan(entry, root, run_id, item["variables"])
        reply.update(status=receipt["status"], error=receipt["error"], output_dir=receipt["output_dir"])
        record = dict(manifest=fingerprint, receipt=receipt, receipt_digest=_digest(receipt))
        if receipt["status"] == "passed":
            if manifest["binding"] != _binding(root, entry):
                raise ValueError("执行期间计划包或配置发生变化，无法确认进度")
            record["reports"] = _reports(entry, run_id, receipt)
        _save(folder / f"done-{index}.json", record)
        if receipt["status"] == "passed":
            reply["completed"] += 1
            if reply["completed"] < len(args["items"]):
                reply["next_index"] = reply["completed"]
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        reply.update(status="unknown" if reserved else "rejected", next_index=None,
                     error=f"{type(exc).__name__}: {exc}")
    return reply
