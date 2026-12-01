"""Read-only, local OCR of broker screenshots. Never create fills from holding balances."""
import base64
import json
import os
import re
import subprocess
import unicodedata
import warnings
from bisect import bisect_left, bisect_right
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from statistics import median
from typing import NamedTuple

from PIL import Image, ImageOps, UnidentifiedImageError

from bot.feishu_trade_parser import parse_trade_message

# Only this fixed script is executed. Screenshot bytes travel over stdin and stay in memory.
_WINRT = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]
$null=[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null=[Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null=[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null=[Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
$asTask=([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {$_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0]
function Done($operation,$type) { $task=$asTask.MakeGenericMethod($type).Invoke($null,@($operation)); $task.Wait(); return $task.Result }
$lang=[Windows.Globalization.Language]::new('zh-Hans-CN')
$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if (-not $engine) { exit 3 }
$bytes=[Convert]::FromBase64String([Console]::In.ReadToEnd())
$stream=[Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer=[Windows.Storage.Streams.DataWriter]::new($stream)
$writer.WriteBytes($bytes)
$null=Done ($writer.StoreAsync()) ([uint32])
$null=$writer.DetachStream()
$stream.Seek(0)
$decoder=Done ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap=Done ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$english = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US'))
if (-not $english) { exit 3 }
function Recognize($recognizer) {
  $result = Done ($recognizer.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
  foreach ($line in $result.Lines) { foreach ($word in $line.Words) {
    $r=$word.BoundingRect
    ,@($word.Text,$r.X,$r.Y,$r.Width,$r.Height)
  } }
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::Write((ConvertTo-Json -InputObject @{zh=@(Recognize $engine); en=@(Recognize $english)} -Depth 4 -Compress))"""


class _Word(NamedTuple):
    text: str
    x: float
    y: float
    width: float
    height: float

    @property
    def cy(self):
        return self.y + self.height / 2

    @property
    def cx(self):
        return self.x + self.width / 2


class _OcrError(ValueError):
    pass


def _ocr_words(data: bytes):
    if not data or len(data) > 12 * 1024 * 1024:
        raise _OcrError("图片为空或超过 12 MB，请裁剪后重发。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as source:
                if (source.format not in {"PNG", "JPEG", "WEBP", "BMP"} or source.width * source.height > 16_000_000
                        or max(source.size) > 8000 or getattr(source, "n_frames", 1) != 1):
                    raise _OcrError("请发送一张清晰的静态截图，必要时裁剪或缩小。")
                frame = ImageOps.exif_transpose(source).convert("RGB")
        frame.thumbnail((4000, 4000), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise _OcrError("图片无效或过大，请重新发送截图。") from None
    zh, en = _native_read(frame)
    return zh, en, frame


def _native_read(frame):
    if os.name != "nt":
        raise _OcrError("当前主机未提供本地 Windows OCR，可改发成交文字。")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    package_hint = "请在 Windows 语言设置安装简体中文与英语的 OCR 语言功能，或改发成交文字。"
    try:
        buf = BytesIO()
        frame.save(buf, format="PNG")
        read = subprocess.run(
            [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _WINRT],
            input=base64.b64encode(buf.getvalue()), capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        )
        if read.returncode == 3:
            raise _OcrError(package_hint)
        if read.returncode:
            raise _OcrError("本机 OCR 未能读取图片。" + package_hint)
        words = json.loads(read.stdout)
        return words["zh"], words["en"]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise _OcrError("本地 OCR 超时或不可用，可裁剪表格或改发文字。") from None


def _rows(words):
    lines = []
    for word in sorted(words, key=lambda w: w.cy):
        if not lines or abs(word.cy - median(w.cy for w in lines[-1])) > median(w.height for w in lines[-1]) * .60:
            lines.append([])
        lines[-1].append(word)
    return [sorted(line, key=lambda w: w.x) for line in lines]


def _text(words):
    return "".join(w.text for w in words)


# Match the actual printed column names. OCR sometimes splits a single 价 glyph into 亻 and 介.
_ALIASES = {
    "symbol": ("证券代码", "股票代码"), "name": ("证券名称", "股票名称"),
    "quantity": ("股份余额", "股票余额", "持仓数量"), "actual": ("实际数量",),
    "unit_cost": ("成本价", "成本价1", "成本亻介", "成本亻介1"), "last_price": ("市价", "当前价", "现价"),
    "unrealized_pnl": ("浮动盈亏", "浮动盈丐", "盈亏", "盈丐"),
    "market_value": ("最新市值", "最新市亻自", "市值", "市亻自"),
    "buy_today": ("当日买入",), "sell_today": ("当日卖出",),
    "date": ("成交日期",), "time": ("成交时间",), "side": ("买卖标志", "买卖方向", "操作", "交易方向"),
    "qty": ("成交数量", "成交量"), "price": ("成交价格", "成交价", "成交均价", "成交亻介格", "成交亻介"),
    "amount": ("成交金额", "成交全额", "成交额"), "fee": ("手续费",), "tax": ("印花税", "税费"),
    "_": ("可用余额", "可用股份", "冻结数量", "盈亏比例(%)", "盈亏比(%)", "盈丐比例(%)", "盈丐比(%)",
          "盈亏比", "盈丐比", "当日盈亏", "当日盈丐", "当日盈亏比(%)", "当日盈丐比(%)",
          "仓位占比(%)", "交易市场", "成交编号", "股份余额变化", "资金余额", "业务名称", "合同编号"),
}
_KEY = {label: col for col, labels in _ALIASES.items() for label in labels}
_LABEL = re.compile("|".join(re.escape(label) for label in sorted(_KEY, key=len, reverse=True)))
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_GUIDE = "请截取含券商、成交日期、时间、六位证券代码、买卖方向、成交数量和成交价的完整成交表，或按“记账”格式发送文字。"


def _char_bounds(row):
    return [(w.x + i * w.width / len(w.text), w.x + (i + 1) * w.width / len(w.text))
            for w in row for i in range(len(w.text))]


def _grid_edges(frame, row):
    """Table rules span the header's height. Text strokes and blank space generally do not."""
    if frame is None:
        return []
    import numpy as np
    middle = median(w.cy for w in row)
    radius = max(8, median(w.height for w in row) * 1.25)
    strip = frame.crop((0, max(0, int(middle-radius)), frame.width, min(frame.height, int(middle+radius))))
    pixels = np.asarray(strip.convert("L"), dtype=np.int16)
    contrasts = np.minimum(pixels[:, :-2] - pixels[:, 1:-1], pixels[:, 2:] - pixels[:, 1:-1])
    return (np.flatnonzero(np.mean(contrasts >= 8, axis=0) > .60) + 1).tolist()


def _columns(row, frame=None):
    text = _text(row)
    loc = _char_bounds(row)
    hits = [(m.group(), loc[m.start()][0], loc[m.end()-1][1]) for m in _LABEL.finditer(text)]
    if not hits:
        return []
    margin = median(w.height for w in row) * 2
    edges = [hits[0][1] - margin] + [(a[2] + b[1]) / 2 for a, b in zip(hits, hits[1:])] + [hits[-1][2] + margin]
    rules = _grid_edges(frame, row) if len(hits) >= 3 else []
    columns = []
    for i, (label, x1, x2) in enumerate(hits):
        lo, hi = bisect_left(rules, x1), bisect_right(rules, x2)
        left = rules[lo-1] if lo and x1 - rules[lo-1] < 3 * margin else edges[i]
        right = rules[hi] if hi < len(rules) and rules[hi] - x2 < 3 * margin else edges[i+1]
        columns.append((_KEY[label], left, right))
    return columns


def _magnified_words(frame, words, left=0, right=None):
    """Re-read a missing header or timestamp at another scale, preserving full-frame coordinates."""
    left = max(0, int(left))
    right = frame.width if right is None else min(frame.width, int(right))
    top = max(0, int(min(w.y for w in words)) - 6)
    bottom = min(frame.height, int(max(w.y + w.height for w in words)) + 6)
    crop = frame.crop((left, top, right, bottom))
    scale = min(2, 3980 / max(crop.size))
    crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.LANCZOS)
    raw, _ = _native_read(crop)
    return sorted((_Word(unicodedata.normalize("NFKC", t), x / scale + left, y / scale + top, w / scale, h / scale)
                   for t, x, y, w, h in raw if t.strip()), key=lambda word: word.x)


def _values(words, cols):
    return {key: _text([w for w in words if left <= w.cx < right]) for key, left, right in cols if key != "_"}


def _numeric_row(row, en):
    center = median(w.cy for w in row)
    tolerance = median(w.height for w in row) * .65
    return sorted((w for w in en if abs(w.cy - center) < tolerance), key=lambda w: w.x)


def _number_token(text):
    return text.replace("一", "-").replace("−", "-").replace("–", "-")


def _confirmed(a, b, key):
    first, second = _number_token(a.get(key, "")), _number_token(b.get(key, ""))
    return first if first and first == second else ""


def _account(lines):
    text = "\n".join(_text(row) for row in lines)
    hits = [broker for broker in ("中信", "财信") if broker + "证券" in text]
    return hits[0] if len(hits) == 1 else None


def _unknown(note):
    return {"kind": "unknown", "summary": note, "trades": [], "warnings": [note]}


def _overview(lines, en):
    totals = {}
    as_of = None
    reliable = True
    for row in lines:
        merged, bounds = _text(row), _char_bounds(row)
        english = _numeric_row(row, en)
        for key, label, pattern in (
            ("market_value", "股票市(?:值|亻自)", r"[0-9]+\.[0-9]{2}"),
            ("total_equity", "总资产", r"[0-9]+\.[0-9]{2}"),
            ("cash", "可用[金全]额", r"[0-9]+\.[0-9]{2}"),
            ("pnl", "持仓盈[亏丐]", r"[-一]?[0-9]+\.[0-9]{2}"),
            ("date", "(?:持仓日期|报告日期|资金日期|对账日期)", r"[0-9]{4}[-一/][0-9]{2}[-一/][0-9]{2}|[0-9]{8}"),
        ):
            if not re.search(label, merged):
                continue
            match = re.search(label + r"[:：]?(" + pattern + r")(?![0-9.])", merged)
            if not match:
                reliable = False
                continue
            left, right = bounds[match.start(1)][0], bounds[match.end(1)-1][1]
            other = _text([w for w in english if left - 2 <= w.cx <= right + 2])
            if _number_token(match[1]) != _number_token(other):
                reliable = False
                continue
            if key == "date":
                try:
                    seen = date.fromisoformat(_number_token(other).replace("/", "-")).isoformat()
                    reliable &= as_of in (None, seen)
                    as_of = seen
                except ValueError:
                    reliable = False
            else:
                amount = float(_number_token(other))
                reliable &= totals.get(key, amount) == amount
                totals[key] = amount
    return totals, as_of, reliable


def _holdings(account, lines, header, cols, en, frame):
    if frame is not None and "unrealized_pnl" not in {key for key, _, _ in cols}:
        try:
            sharp = _magnified_words(frame, lines[header])
            for key, left, right in _columns(sharp, frame):
                if key == "unrealized_pnl" and key not in {k for k, _, _ in cols}:
                    cols = [*cols, (key, left, right)]
        except _OcrError:
            pass
    records, summaries = [], []
    uncertain = False
    for row in lines[header + 1:]:
        values = _values(row, cols)
        english = _values(_numeric_row(row, en), cols)
        symbol = _confirmed(values, english, "symbol")
        if not re.fullmatch(r"[0-9]{6}", symbol):
            uncertain |= bool(re.search("[0-9]", values.get("symbol", "") + values.get("quantity", "")))
            continue
        quantity = _confirmed(values, english, "quantity") or _confirmed(values, english, "actual")
        if not re.fullmatch(r"[0-9]{1,12}", quantity):
            uncertain = True
            continue
        item = {"symbol": symbol, "quantity": int(quantity)}
        name = values.get("name", "")
        if re.search(r"[\u3400-\u9fffA-Za-z]", name) and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9*]{2,30}", name):
            item["name"] = name
        description = [f"{symbol}　{int(quantity)} 股"]
        for key, title in (("unit_cost", "成本"), ("last_price", "现价"), ("market_value", "市值"),
                           ("unrealized_pnl", "浮盈亏"), ("buy_today", "当日买入"), ("sell_today", "当日卖出")):
            raw = _confirmed(values, english, key)
            expression = r"[0-9]{1,12}" if key in {"buy_today", "sell_today"} else _NUMBER
            if raw and re.fullmatch(expression, raw):
                item[key] = int(raw) if key in {"buy_today", "sell_today"} else float(raw)
                description.append(f"{title} {raw}")
        if "last_price" in item:
            item["price"] = item["last_price"]
        records.append(item)
        summaries.append(" · ".join(description))
    totals, as_of, reliable = _overview(lines[:header], en)
    printed_pnl = totals.pop("pnl", None)
    title = f"{account or '券商未识别'} · 持仓核对"
    total_line = " · ".join(f"{label} {totals[key]:,.2f}" for key, label in
                            (("cash", "可用金额"), ("market_value", "股票市值"), ("total_equity", "总资产")) if key in totals)
    complete = bool(account and reliable and not uncertain and records and len(totals) == 3
                    and len({r["symbol"] for r in records}) == len(records)
                    and all({"unit_cost", "price", "market_value", "unrealized_pnl"} <= r.keys()
                            and r["price"] > 0 and r["quantity"] > 0
                            and abs(r["price"] * r["quantity"] - r["market_value"]) < .011 for r in records)
                    and (printed_pnl is None or abs(sum(r["unrealized_pnl"] for r in records) - printed_pnl) < .011)
                    and abs(sum(r["market_value"] for r in records) - totals["market_value"]) < .011
                    and abs(totals["cash"] + totals["market_value"] - totals["total_equity"]) < .011)
    notes = []
    if not complete:
        notes.append("持仓字段或金额合计未能完整核实，请与原图核对。")
    if not account:
        notes.append("未识别到唯一券商，请保留顶部券商名称。")
    summary = "\n".join(filter(None, [title, total_line, *summaries[:24], *notes, "持仓及当日买卖汇总仅供对账，不生成成交。"]))
    return dict(kind="holdings", account=account, holdings=records, totals=totals, as_of=as_of, snapshot_complete=complete,
                summary=summary, trades=[], warnings=notes)


def _trades(account, lines, header, cols, en, frame):
    if not account:
        return _unknown("截图未显示唯一券商。"+_GUIDE)
    required = {"date", "time", "symbol", "side", "qty", "price"}
    keys = [key for key, _, _ in cols if key != "_"]
    if not required.issubset(keys) or len(keys) != len(set(keys)):
        return _unknown("成交表头缺少必要字段或列不明确。"+_GUIDE)
    if re.search("佣|过户|杂费|规费|经手|证管|附加", _text(lines[header])):
        return _unknown("包含分项费用，无法核实费用合计，请使用券商 CSV 或填写完整成交文字。")
    fills = []
    time_check = None
    for row in lines[header + 1:]:
        fields = _values(row, cols)
        if not any(fields.values()):
            continue
        if len(fills) >= 12:
            return _unknown("截图超过单次 12 笔，请分批裁剪并保留券商及完整表头。")
        english = _values(_numeric_row(row, en), cols)
        if not english["time"] and fields["time"] and frame is not None and len(lines[header+1:]) <= 12:
            if time_check is None:
                try:
                    _, left, right = next(col for col in cols if col[0] == "time")
                    time_check = _magnified_words(frame, [w for line in lines[header+1:] for w in line], left, right)
                except _OcrError:
                    time_check = []
            english["time"] = _text(_numeric_row(row, time_check))
        values = {key: _confirmed(fields, english, key) for key in keys if key not in {"side", "name", "quantity"}}
        direction = {"买入": "买入", "卖出": "卖出", "证券买入": "买入", "证券卖出": "卖出"}.get(fields["side"])
        try:
            day = date.fromisoformat(values["date"])
            qty = values["qty"]
            if not direction or not re.fullmatch(r"-?[0-9]+(?:\.0+)?", qty) or (direction == "买入" and qty.startswith("-")):
                raise ValueError
            shares = abs(int(Decimal(qty)))
            if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", values["time"]):
                raise ValueError
            trade = f"{account} {direction} {values['symbol']} {shares} {values['price']} {values['time']}"
            for key, label in (("fee", "手续费"), ("tax", "税费")):
                if key in keys:
                    trade += " " + label + values[key]
            fill, = parse_trade_message(trade, default_date=day)
            if "amount" in keys and abs(Decimal(values["amount"]) - Decimal(values["price"]) * shares) > Decimal("0.01"):
                raise ValueError
        except (ValueError, InvalidOperation):
            return _unknown("成交行中有缺失、截断或无法核实的字段，整张图片未生成成交。"+_GUIDE)
        fills.append(fill)
    if not fills:
        return _unknown("未读取到完整的成交行。"+_GUIDE)
    return dict(kind="trades", account=account, summary=f"{account} · 已识别 {len(fills)} 笔成交，请逐笔核对预览。",
                trades=fills, warnings=[])


def recognize_trade_image(image: bytes, *, default_date: date) -> dict:
    """Classify one screenshot locally; only a fully validated statement can produce a preview."""
    try:
        zh_raw, en_raw, frame = _ocr_words(image)
    except _OcrError as exc:
        return _unknown(str(exc))
    def words(items):
        return [_Word(unicodedata.normalize("NFKC", w[0]).replace(" ", ""), *w[1:]) for w in items if w[0].strip()]
    lines, en = _rows(words(zh_raw)), words(en_raw)
    for i, row in enumerate(lines):
        cols = _columns(row, frame)
        keys = {k for k, _, _ in cols}
        if "symbol" in keys and keys & {"quantity", "actual"} and keys & {"unit_cost", "last_price", "buy_today", "sell_today"}:
            return _holdings(_account(lines[:i]), lines, i, cols, en, frame)
        if keys & {"time", "date"} and keys & {"qty", "price"}:
            return _trades(_account(lines[:i]), lines, i, cols, en, frame)
    if any("历史成交" in _text(row) or "成交价格" in _text(row) for row in lines):
        return _unknown("已看到成交信息，但缺少可核实的完整逐笔表格。"+_GUIDE)
    return _unknown("未能确认截图类型。"+_GUIDE)

