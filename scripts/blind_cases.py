"""Synthetic business pages and independent, precomputed acceptance values."""
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread


@dataclass(frozen=True)
class Case:
    slug: str
    goal: str
    metric: str
    labels: tuple[str, ...]
    inputs: tuple[str, ...]
    buttons: tuple[str, ...]
    target: int | None
    # The page computes a value from fixture data. Only the verifier sees the oracle.
    expression: str
    expected: str

    @property
    def request(self):
        return f"{self.goal}，将页面上的{self.metric}原文保存到 result.txt，最终只回复该原文。"

    def verify(self, snapshot, file_text, answer=None):
        clicks = [] if self.target is None else [self.target]
        return (
            isinstance(snapshot, dict)
            and snapshot.get("inputs") == list(self.inputs)
            and snapshot.get("fills") == [1] * len(self.inputs)
            and snapshot.get("clicks") == clicks
            and snapshot.get("operations") == len(self.inputs) + len(clicks)
            and snapshot.get("text") == self.expected
            and isinstance(file_text, str) and file_text.strip() == self.expected
            and (answer is None or isinstance(answer, str) and answer.strip() == self.expected)
        )


CASES = (
    Case("stock", "查询货号 AX-37 的可用库存", "可用件数", ("货号",), ("AX-37",), (), None,
         "120 - 13", "107"),
    Case("parcel", "查运单 P503 的当前进度", "物流状态", ("运单号",), ("P503",), (), None,
         "['已收件','运输中','已签收'][1]", "运输中"),
    Case("invoice", "核对发票 F-912 尚未结清的金额", "未结金额", ("发票编号",), ("F-912",), (), None,
         "(930.75 - 204.5).toFixed(2)", "726.25"),
    Case("room", "查询会议室 R17 最多可以容纳多少人", "座位数", ("会议室编号",), ("R17",), (), None,
         "6 * 8", "48"),
    Case("returns", "查看本周的退款笔数", "退款笔数", (), (), ("上周", "本周"), 1,
         "[5,7,4,8].reduce((a,b)=>a+b)", "24"),
    Case("shift", "查夜班的值班负责人", "当班负责人", (), (), ("夜班", "白班"), 0,
         "['陈晔','刘敏'][0]", "陈晔"),
    Case("tickets", "查看紧急工单里等待处理的数量", "待处理数", (), (), ("普通", "重要", "紧急"), 2,
         "[0,1,1,0,1].filter(Boolean).length", "3"),
    Case("delivery", "查询华东区的准时交付率", "准时交付率", (), (), ("华北", "华东", "华南"), 1,
         "(49/50*100)+'%'", "98%"),
    Case("lot", "查询批次 B84 的质检结论", "质检结论", ("批次号",), ("B84",), ("查询",), 0,
         "0 === 0 ? '合格' : '复检'", "合格"),
    Case("branch", "汇总门店 D52 当日的收款金额", "收款合计", ("门店代码",), ("D52",), ("汇总",), 0,
         "(76.5 + 37.25 + 110).toFixed(2)", "223.75"),
    Case("freight", "估算重 12 千克的包裹按加急服务寄送的费用", "运费报价", ("重量（千克）",), ("12",),
         ("普通报价", "加急报价"), 1, "20 + (Number(v[0])-1)*4", "64"),
    Case("leave", "查询员工 E708 的剩余年假天数", "剩余天数", ("员工编号",), ("E708",),
         ("年假", "调休"), 0, "15 - 4.5", "10.5"),
    Case("packing", "计算 137 件货物按每箱 12 件装运需要多少箱", "所需箱数", ("货物总件数", "每箱件数"),
         ("137", "12"), (), None, "Math.ceil(v[0]/v[1])", "12"),
    Case("occupancy", "计算 80 个工位中已有 57 个在用时的利用率", "利用率", ("工位总数", "在用工位数"),
         ("80", "57"), (), None, "(v[1]/v[0]*100).toFixed(2)+'%'", "71.25%"),
    Case("balance", "测算预算 3600 元、已支出 2390 元时的余额", "预算余额", ("预算", "已支出"),
         ("3600", "2390"), (), None, "v[0]-v[1]", "1210"),
    Case("area", "计算长 17 米、宽 9 米的库区面积", "面积", ("长（米）", "宽（米）"),
         ("17", "9"), (), None, "v[0]*v[1]", "153"),
    Case("dispatch", "查询从苏州到宁波的次日达班次", "班次编号", ("始发地", "目的地"), ("苏州", "宁波"),
         ("当日达", "次日达"), 1, "'SN-'+(100+23)", "SN-123"),
    Case("purchase", "试算采购 25 件单价为 16 元的商品含税总额，税率选 13%", "含税总额", ("单价", "件数"),
         ("16", "25"), ("13%", "9%"), 0, "(v[0]*v[1]*1.13).toFixed(2)", "452.00"),
    Case("traffic", "查渠道 搜索 在 2026-03 的新增访客人数", "新增访客数", ("月份", "渠道"),
         ("2026-03", "搜索"), ("查询",), 0, "1012-64", "948"),
    Case("restock", "当前库存为 34，安全库存为 90，按整包 10 件计算需补货的件数", "补货件数",
         ("当前库存", "安全库存"), ("34", "90"), ("散件", "整包 10 件"), 1,
         "Math.ceil((v[1]-v[0])/10)*10", "60"),
)


def _page(case):
    fields = "".join(f'<label>{escape(label)}<input id="{case.slug}-field-{i}"></label>'
                     for i, label in enumerate(case.labels))
    buttons = "".join(f'<button id="{case.slug}-option-{i}">{escape(label)}</button>'
                      for i, label in enumerate(case.buttons))
    hint = "选择业务选项查看结果" if buttons else "内容填完自动更新"
    return f"""<!DOCTYPE html><html lang="zh"><meta charset="utf-8">
<title>{case.metric}</title><h1>{case.metric}</h1><p>{hint}</p>{fields}{buttons}
<h2 id="{case.slug}-result">等待查询</h2>
<script>
const fields = [...document.querySelectorAll('input')], result = document.querySelector('h2');
const fills = fields.map(() => 0), clicks = [];
const values = () => fields.map(el => el.value);
function display(index) {{
  const v = values();
  const matches = JSON.stringify(v) === JSON.stringify({json.dumps(case.inputs)});
  result.textContent = matches && index === {json.dumps(case.target)} ? ({case.expression}) : '无匹配结果';
}}
fields.forEach((el,i) => el.oninput = () => {{
  fills[i]++;
  if (!document.querySelector('button')) display(null);
  else result.textContent = '等待查询';
}});
document.querySelectorAll('button').forEach((el,i) => el.onclick = () => {{
  clicks.push(i);
  display(i);
}});
window.snapshot = () => ({{inputs:values(), fills, clicks, text:result.innerText,
  operations:clicks.length + fills.reduce((a,b)=>a+b,0)}});
</script></html>""".encode()


@contextmanager
def site(case):
    path = "/" + case.slug
    body = _page(case)

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{path}"
        finally:
            server.shutdown()
            thread.join()
