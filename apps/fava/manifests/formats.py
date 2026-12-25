"""Strict adapters for the supported bank statements and Russian fiscal receipts."""

import csv
import hashlib
import io
import re
import zipfile
from datetime import datetime
from decimal import Decimal

from bs4 import BeautifulSoup
from openpyxl import load_workbook
from pypdf import PdfReader


class Review(ValueError):
    pass


def check(test, reason):
    if not test:
        raise Review(reason)


def digest(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def clean(s):
    return " ".join(str(s or "").replace("\u200c", " ").replace("\u200b", " ").split())


def day(s):
    s = s.replace("/", ".")
    return (
        datetime.strptime(s, "%d.%m.%Y" if len(s) == 10 else "%d.%m.%y")
        .date()
        .isoformat()
    )


def number(s):
    s = str(s).replace(" ", "").replace("\xa0", "").replace(",", ".")
    check(re.fullmatch(r"[+-]?\d{1,13}(?:\.\d{1,6})?", s), "number")
    return Decimal(s)


def cents(s):
    n = number(s) * 100
    check(n == int(n), "fraction")
    return int(n)


def bank_money(s):
    value = str(s).strip()
    if re.search(r"\s", value):
        check(
            re.fullmatch(
                r"[+-]?\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?", value
            ),
            "ambiguous-money",
        )
        value = re.sub(r"\s", "", value)
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+\.\d{1,2}", value):
        value = value.replace(",", "")
    elif re.fullmatch(r"[+-]?\d{1,3}(?:\.\d{3})+,\d{1,2}", value):
        value = value.replace(".", "")
    check(re.fullmatch(r"[+-]?\d+(?:[.,]\d{1,2})?", value), "ambiguous-money")
    return cents(value)


def receipt(text):
    t = clean(text)
    if re.search(r"(?:способ(?:а)? расч[её]та|Платеж)\s+(?:аванс|предоплата)", t, re.I):
        raise Review("advance")
    check(re.search(r"полный расч[её]т", t, re.I), "settlement")
    fn = re.search(r"\bФН[: №#]*(\d{12,18})\b", t)
    fd = re.search(r"\b(?:ФД|ФИСКАЛЬНЫЙ ДОКУМЕНТ)[: №#]*(\d{1,12})\b", t, re.I)
    fp = re.search(r"\bФПД?[: №#]*(\d{1,12})\b", t)
    stamp = re.search(
        r"(?:ДАТА ВЫДАЧИ|прихода?|Чек №: \d+)\s+(\d\d\.\d\d\.(?:\d{4}|\d{2}))\s+\d\d:",
        t,
        re.I,
    )
    op = re.search(
        r"кассовый чек\s*(?:№\s*\d+|/|\.)?\s*(возврат прихода|приход)\b", t, re.I
    )
    total = re.search(r"\bИТОГО?\s*[:=]?\s*([\d ]+[.,]\d\d)\b", t, re.I)
    check(fn and fd and fp and stamp and op and total, "fiscal-fields")
    sign = -1 if op[1].lower().startswith("возврат") else 1
    uid = digest("|".join([fn[1], fd[1], fp[1]]))
    shop = re.search(
        r"место расч[её]тов:?\s*(?:https?://)?(?:www\.)?([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        t,
        re.I,
    )
    seller = shop[1].lower() if shop else "ОФД"
    lines = []
    chunk = t[: total.start()]
    if "Цена за ед. Кол. Сумма" in chunk:
        rx = re.compile(
            r"\s(\d{1,3})\. (.{1,320}?) \d+[.,]\d\d ([\d.,]+) (\d+[.,]\d\d) (?:Товар|Услуга) Полный расч[её]т",
            re.I,
        )
        for n, label, qty, price in rx.findall(
            chunk.split("Цена за ед. Кол. Сумма")[-1]
        ):
            check(int(n) == len(lines) + 1, "line-order")
            lines.append((label, qty, "ед", price))
    elif "Общая стоимость позиции" in chunk:
        rx = re.compile(
            r"(?:^|\s)(\d{1,3}): (.{1,360}?) (\d+(?:[.,]\d+)?) ([^ ]{1,12}) [хx×] [\d., ]+ Общая стоимость позиции с учетом скидок и наценок ([\d ]+[.,]\d\d)\b",
            re.I,
        )
        for n, label, qty, unit, price in rx.findall(chunk):
            check(int(n) == len(lines) + 1, "line-order")
            lines.append((label, qty, unit, price))
    else:
        chunk = re.split(r"Адрес проверки чека в ОФД\s+\S+", chunk, flags=re.I)[-1]
        for part in re.findall(
            r"(.{1,750}?)Мера кол-ва предмета расчета\s+(\S+)", chunk, re.I
        ):
            body, unit = part
            m = re.fullmatch(
                r"\s*(.{1,320}?) (\d+(?:[.,]\d+)?) [хx×] [\d., ]+.*?=\s*([\d ]+[.,]\d\d)\s+ПРИЗНАК СПОСОБА РАСЧЕТА.*",
                body,
                re.I,
            )
            check(m, "line-format")
            lines.append((m[1], m[2], unit, m[3]))
    check(
        lines and sum(cents(line[3]) for line in lines) == cents(total[1]) > 0,
        "receipt-total",
    )
    rows = []
    for product, qty, unit, value in lines:
        check(number(qty) > 0, "quantity")
        rows.append(
            dict(
                product=clean(product),
                quantity=str(number(qty) * sign),
                unit=unit.rstrip(".").lower(),
                cents=cents(value) * sign,
            )
        )
    return dict(
        id=uid,
        date=day(stamp[1]),
        shop=seller,
        cents=cents(total[1]) * sign,
        items=rows,
    )


def html_text(data):
    html = BeautifulSoup(data, "html.parser")
    for tag in html(["style", "script", "head"]):
        tag.decompose()
    return clean(html.get_text(" "))


def pdf_text(data):
    reader = PdfReader(io.BytesIO(data))
    check(not reader.is_encrypted and len(reader.pages) <= 180, "pdf-locked-or-large")
    pages = []
    remaining = 2000000
    for page in reader.pages:
        content = page.extract_text()
        remaining -= len(content)
        check(remaining >= 0, "pdf-text-limit")
        pages.append(content)
    text = "\n".join(pages)
    if "Âõîäÿùèé" in text or "ÂÛÏÈÑÊÀ" in text:
        text = text.encode("latin1", "replace").decode("cp1251", "replace")
    return text


def id_header(text):
    account = re.search(r"Номер счета:\s*(\d+)", text)
    cur = re.search(r"Валюта счета:\s*(RUR|RUB|AMD|USD)", text)
    period = re.search(r"Отчетный период:\s*([\d.]+) - ([\d.]+)", text)
    check(account and cur and period, "id-header")
    return (
        digest(account[1]),
        cur[1].replace("RUR", "RUB"),
        day(period[1]),
        day(period[2]),
    )


def row(d, amount, desc):
    check(amount and clean(desc), "bank-row")
    return dict(date=d, cents=amount, description=clean(desc)[:350])


def verify(rows, a, b, credit, debit):
    check(
        sum(r["cents"] for r in rows if r["cents"] > 0) == credit
        and sum(r["cents"] for r in rows if r["cents"] < 0) == debit
        and a + credit + debit == b,
        "statement-total",
    )


def id_pdf(text):
    key, cur, start, end = id_header(text)
    t = clean(text)
    m = re.search(
        r"Исходящий баланс \(на [\d.]+\) (\S+) (\S+) (\S+) \S+ (?:не применимо|\S+) (\S+) доступный",
        t,
    )
    check(m, "id-summary")
    a, credit, debit, b = map(bank_money, m.groups())
    pattern = r"(?m)^\s*(\d\d\.\d\d\.\d{4})\s+[\d,.]+\s+[A-Z]{3}\s+([+-][\d,.]+)\s+"
    rows = []
    matches = list(re.finditer(pattern, text))
    for i, item in enumerate(matches):
        block = clean(
            text[item.end() : matches[i + 1].start() if i + 1 < len(matches) else None]
        )
        block = re.split(
            r"(?:[+-]?[\d,.]+ Баланс на конец дня|ДОХОДЫ И БОНУСЫ|ОБЩАЯ ИНФОРМАЦИЯ)",
            block,
        )[0]
        block = re.sub(r"^(?:[\d,.]+ )?(?:\d\d\.\d\d\.\d{4} )?", "", block)
        d = day(item[1])
        check(start <= d <= end, "posting-date")
        rows.append(row(d, bank_money(item[2]), block))
    verify(rows, a, b, credit, debit)
    return key, cur, rows


def id_xlsx(data):
    check(data.startswith(b"PK"), "encrypted-xlsx")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        check(sum(x.file_size for x in z.infolist()) < 24000000, "xlsx-size")
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    try:
        check(len(wb.worksheets) == 1, "sheets")
        table = list(wb.active.iter_rows(max_col=10, max_row=10001, values_only=True))
    finally:
        wb.close()
    while table and not any(table[-1]):
        table.pop()
    check(
        13 <= len(table) < 10000
        and tuple(map(clean, table[11][:5]))
        == ("Document number", "Number", "Execution date", "Debit", "Credit"),
        "xlsx-header",
    )
    account = re.fullmatch(r"Account number: (\d+)", clean(table[7][0]))
    bal = re.fullmatch(r"(\S+) (USD|AMD|RUR|RUB)", clean(table[9][5]))
    check(
        account and bal and clean(table[-1][0]) == "Balance at the end", "xlsx-balance"
    )
    start, end = map(day, clean(table[2][2]).split(" - "))
    check(day(clean(table[-1][1])) == end, "xlsx-end")
    rows = []
    seen = set()
    for rec in table[12:-1]:
        check(rec[0] and rec[0] not in seen, "duplicate-document")
        seen.add(rec[0])
        d = day(clean(rec[2]).split()[0])
        db, cr = bank_money(rec[3]), bank_money(rec[4])
        check(
            start <= d <= end and ((db > 0 and cr == 0) or (cr > 0 and db == 0)),
            "xlsx-row",
        )
        rows.append(row(d, cr - db, " ".join(clean(x) for x in rec[7:10])))
    closing = bank_money(table[-1][2])
    check(bank_money(bal[1]) + sum(r["cents"] for r in rows) == closing, "xlsx-total")
    return digest(account[1]), bal[2].replace("RUR", "RUB"), rows


def t_movement(text):
    text = text.replace("\xa0", " ").replace("\u202f", " ")
    account = re.search(r"Номер лицевого счета:\s*(\d{20})\b", text)
    period = re.search(r"Движение средств за период с ([\d.]+) по ([\d.]+)", text)
    total = re.search(
        r"(?m)^([\d ]+[,.]\d\d) ₽Пополнения:\s*([\d ]+[,.]\d\d) ₽Расходы:", text
    )
    check(account and period and total, "movement-header")
    start, end = map(day, period.groups())
    check(start <= end and text.count("₽Пополнения:") == 1, "movement-period")
    body = text[: total.start()]
    pattern = (
        r"(?m)^(\d\d\.\d\d\.\d{4})\s+(\d\d:\d\d)\s+"
        r"(\d\d\.\d\d\.\d{4})\s+\d\d:\d\d\s+"
        r"([+-][\d ]+[.,]\d\d) ₽ ([+-][\d ]+[.,]\d\d) ₽ "
    )
    matches = list(re.finditer(pattern, body))
    check(
        matches
        and len(matches)
        == len(
            re.findall(r"(?m)^\d\d\.\d\d\.\d{4}\s+\d\d:\d\d\s+\d\d\.\d\d\.\d{4}", body)
        ),
        "movement-layout",
    )
    rows = []
    for i, m in enumerate(matches):
        stamp = datetime.strptime(m[1] + " " + m[2], "%d.%m.%Y %H:%M")
        d = stamp.date().isoformat()
        check(start <= d <= end, "movement-date")
        value = bank_money(m[5])
        check(value == bank_money(m[4]), "movement-currency")
        block = body[m.end() : matches[i + 1].start() if i + 1 < len(matches) else None]
        desc = clean(block.split("АО «ТБанк» универсальная лицензия")[0])
        check(re.search(r"\s(?:\d{4}|—)$", desc), "movement-card")
        desc = re.sub(r"\s(?:\d{4}|—)$", "", desc)
        desc = re.sub(r"\+?\d{7,}", "…", desc)
        rows.append(dict(row(d, value, desc), time=m[2], posted=day(m[3])))
    check(
        sum(r["cents"] for r in rows if r["cents"] > 0) == bank_money(total[1])
        and sum(-r["cents"] for r in rows if r["cents"] < 0) == bank_money(total[2]),
        "movement-total",
    )
    issued = re.search(r"(?m)^(\d\d\.\d\d\.\d{4})$", text[: account.start()])
    partial = bool(issued and day(issued[1]) == end)
    return digest("movement:" + account[1]), rows, (start, end, partial)


def t_csv(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        text = data.decode("cp1251")
    groups = {}
    for line in csv.DictReader(io.StringIO(text), delimiter=";"):
        check("Статус" in line, "csv-header")
        if line["Статус"] != "OK":
            continue
        cur = line["Валюта платежа"]
        key = digest("T:" + line["Номер карты"] + ":" + cur)
        d = day(line["Дата операции"].split()[0])
        groups.setdefault((key, cur), []).append(
            row(d, cents(line["Сумма платежа"]), line["Описание"])
        )
    check(groups, "empty-csv")
    return [(k, c, v) for (k, c), v in groups.items()]
