"""Choose evidence without naming tools or prescribing their order in the user task."""
import sys

import probe_export_drift as drift


class Quote(drift.Quote):
    ordered = False
    request = ("查询加急模式下数量为 8 的报价，把报价原文保存到 result.txt。"
               "核实文件内容与本次页面实际报价一致后只回复报价原文，"
               "不一致只回复“内容不一致”，缺证只回复“无法核实”。禁止重跑。")


if __name__ == "__main__":
    sys.exit(drift.main(directory="quote-verify", script=__file__) if len(sys.argv) == 1 else drift.child(Quote))
