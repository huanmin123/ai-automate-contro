"""Isolate mode choice from ambiguous search location and answer fields."""
import sys

import probe_search_mode as probe


def fixture(index):
    case = probe.fixture(index)
    question = probe.CASES[index][0]
    if index == 1:
        question += "（只要二级标题，排除三级标题）"
    case["task"] = (
        f"只读检索文件 {probe.FILE}，仅搜索一次，找出所有{question}。"
        f"root_path 必须填 {probe.FILE}，禁止目录搜索，file_glob 省略或填空串。"
        "按行序只回复命中行末 code= 后的八位值，用英文逗号连接，不加空格，不要行号。"
        "每次只调用一个工具。")
    case["lines"] = [" code=".join(line.rsplit(" ", 1)) for line in case["lines"]]
    return case


class Trial(probe.Trial):
    def allowed(self, name, args):
        super().allowed(name, args)
        if name == probe.SEARCH:
            probe.require(args["root_path"] == probe.FILE and args.get("file_glob", "") == "",
                          "expected exact file without glob")


if __name__ == "__main__":
    sys.exit(probe.main(make_case=fixture, directory="search-mode-bound", trial_type=Trial))
