"""Compare native event reads with normal terminal correction for repeated reads."""
from contextlib import nullcontext
import sys
from unittest.mock import patch

import probe_result_diagnosis as diagnosis
from probe_result_diagnosis import EVENTS, terminal
from ai_automate_contro.ai.tool_repair import argument_errors


REASON = "同批重复读取同一运行的事件。本批均未执行。请单独调用一次 read_run_events，指定足够的 lines。"


def validate(calls):
    errors = argument_errors(calls)
    if errors or len(calls) < 2 or any(c["name"] != EVENTS for c in calls):
        return errors
    # Match Diagnosis.allowed's separator handling without changing the calls.
    targets = {tuple(value.replace("\\", "/") if value is not None else None
                     for value in (c["args"]["plan_path"], c["args"].get("output_dir")))
               for c in calls}
    if len(targets) == 1:
        return {c["id"]: REASON for c in calls}
    return errors


class Transport(diagnosis.Transport):
    def valid_batch(self, names):
        return super().valid_batch(names) or set(names) == {EVENTS}


def run(trial, key, candidate):
    with patch.object(terminal, "argument_errors", validate) if candidate else nullcontext():
        return diagnosis.run(trial, key, False, transport_class=Transport)


if __name__ == "__main__":
    sys.exit(diagnosis.experiment(run, "event-repair", correction=REASON))
