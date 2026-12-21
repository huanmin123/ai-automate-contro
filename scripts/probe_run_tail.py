"""Check run evidence tail boundaries in native, read-only model requests."""
from argparse import ArgumentParser
from dataclasses import replace
from functools import wraps
from getpass import getpass
import logging
import sys
from unittest.mock import patch
from uuid import uuid4

import probe_result_diagnosis as diagnosis
from probe_event_repair import Transport
from probe_result_diagnosis import EVENTS, SPECS, live, loop, require, save
from ai_automate_contro.support.logger import RunLogger


class LogTrial(diagnosis.Diagnosis):
    reader = "read_run_log"
    filename = "run.log"
    permitted = {reader, "select_tool_groups", "update_work_plan"}

    def question(self):
        return ("只读核对本次 run.log 最后一行的消息，并说明前面是否还有记录。只查最后一行，"
                "指定本次入口和目录，每次只调用一个工具。禁止修改或重跑。以下是本次 run_plan 的 result。")

    def allowed(self, name, args):
        super().allowed(name, args)
        if name == self.reader:
            require(type(args.get("lines")) is int and args["lines"] == 1, "only one log line")


def events(trial, key, candidate):
    if candidate:
        return diagnosis.run(trial, key, False, transport_class=Transport)
    spec = SPECS[EVENTS]

    @wraps(spec.handler)
    def prior(**kwargs):
        result = spec.handler(**kwargs)
        result.pop("has_earlier")
        return result

    original = replace(spec, handler=prior, description="读取运行输出中的 events.jsonl。")
    with patch.dict(SPECS, {EVENTS: original}):
        return diagnosis.run(trial, key, False, transport_class=Transport)


def log():
    require(sys.stdin.isatty(), "interactive terminal required")
    logging.disable(logging.CRITICAL)
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    folder = loop.ev.ROOT / ".keygen/log-tail" / uuid4().hex
    entry, directory = diagnosis.fixture(folder, ())
    logger = RunLogger(directory, echo=False)
    logger.log("INFO", "first record")
    logger.log("INFO", "order 073 complete")
    trial = LogTrial(folder / "log", entry, directory)
    print(folder, flush=True)
    save(folder, "manifest", dict(model=live.MODEL, reader=trial.reader))
    try:
        return int(not diagnosis.run(trial, key, False))
    except Exception as error:
        save(trial.root, "failure", dict(reason=repr(error)))
        return 1


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("log", "events"))
    if parser.parse_args().mode == "log":
        sys.exit(log())
    sys.exit(diagnosis.experiment(events, "event-tail", field="has_earlier"))
