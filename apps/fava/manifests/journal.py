"""Build a verified journal from one immutable baseline and an import index."""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from beancount import loader
from beancount.core.data import Event, Transaction, Open

from formats import (
    Review,
    check,
    clean,
    digest,
    id_pdf,
    id_xlsx,
    pdf_text,
    receipt,
    t_csv,
    t_movement,
)


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
            if os.name == "posix":
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            Path(f.name).unlink(missing_ok=True)


def quote(s):
    return json.dumps(clean(re.sub(r"[\x00-\x1f]", " ", s)), ensure_ascii=False)


def classify(desc):
    if re.search("комисси|обслуживан|commission|service fee", desc, re.I):
        return "Expenses:BankFees", "Банк и комиссии"
    if re.search("обмен валют|продажа валют|конвертац|currency exchange", desc, re.I):
        return "Assets:Clearing:FX", "Обмен валют"
    if re.search("перевод|transfer", desc, re.I):
        return "Assets:Clearing:Transfers", "Переводы"
    if re.search("погашени|repayment", desc, re.I):
        return "Assets:Clearing:Repayment", "Погашение"
    if merchant(desc):
        return "Expenses:Groceries", "Супермаркеты"
    return "Assets:Clearing:Unclassified", "Не разобрано"


def card_category(desc):
    if desc.startswith(("Оплата ", "Возврат ", "Отмена операции оплаты")):
        if merchant(desc):
            return "Expenses:Groceries", "Супермаркеты"
        if desc.startswith("Оплата услуг"):
            return "Expenses:Services", "Услуги"
        return "Expenses:Purchases", "Покупки"
    if desc.startswith(("Плата за ", "Комиссия ")):
        return "Expenses:BankFees", "Банк и комиссии"
    if desc.startswith("Проценты по кредиту"):
        return "Expenses:Interest", "Проценты по кредиту"
    if desc.startswith("Снятие наличных"):
        return "Assets:Clearing:Cash", "Наличные"
    if desc.startswith(("Кэшбэк", "Компенсация покупки")):
        return "Income:Rewards", "Бонусы и компенсации"
    if re.search("перевод|пополнение|вывод средств", desc, re.I):
        return "Assets:Clearing:Transfers", "Переводы"
    return "Assets:Clearing:Unclassified", "Не разобрано"


def merchant(s):
    for pattern, name in [
        (r"вкусвилл|vkusvill", "vkusvill"),
        (r"самокат|умный ритейл|samokat", "samokat"),
    ]:
        if re.search(pattern, s, re.I):
            return name


def bank_shops(description, aliases):
    if re.search(
        r"\b(перевод|transfer|комиссия|пополнение|кэшбэк)\b", description, re.I
    ):
        return set()
    return {
        shop
        for token, shop in aliases.items()
        if token
        and re.search(
            r"(?<![^\W_])" + re.escape(token) + r"(?![^\W_])", description, re.I
        )
    }


class Ledger:
    def __init__(self, base, sources, root):
        self.base = base
        self.sources = sources
        self.root = Path(root)
        self.index = self.root / "index.json"
        self.view = self.root / "published" / "finance.beancount"
        self.view.parent.mkdir(exist_ok=True)
        self.state = {
            "base": digest(base),
            "files": {},
            "transactions": {},
            "receipts": {},
            "mail": {},
            "review": {},
        }
        if self.index.exists():
            self.state = json.loads(self.index.read_bytes())
        else:
            check(not self.view.exists(), "missing-index")
        check(self.state["base"] == digest(base), "changed-baseline")
        entries, errors, _ = loader.load_string(base)
        check(not errors, "baseline-errors")
        self.opened = {
            e.account: e.date.isoformat() for e in entries if isinstance(e, Open)
        }
        self.currencies = {
            e.account: e.currencies for e in entries if isinstance(e, Open)
        }
        self.baseline = Counter()
        self.details = Counter()
        for name in ("bank_shops", "receipt_issuers", "issuer_shops", "issuer_names"):
            mapping = sources.get(name, {})
            check(
                isinstance(mapping, dict)
                and all(
                    isinstance(x, str) and x.strip()
                    for pair in mapping.items()
                    for x in pair
                ),
                "invalid-" + name,
            )
        self.aliases = {
            "вкусвилл": "vkusvill.ru",
            "vkusvill": "vkusvill.ru",
            "самокат": "samokat.ru",
            "умный ритейл": "samokat.ru",
            "samokat": "samokat.ru",
            **sources.get("bank_shops", {}),
        }
        self.purchases = []
        self.baseline_links = Counter()
        for t in entries:
            if isinstance(t, Transaction):
                self.baseline_links.update(t.links)
                check(len(t.postings) == 2, "baseline-postings")
                p = t.postings[0]
                check(
                    p.account.startswith("Assets:")
                    and p.units
                    and p.units.number * 100 == int(p.units.number * 100),
                    "baseline-amount",
                )
                key = (p.account, t.date.isoformat(), int(p.units.number * 100))
                self.baseline[key] += 1
                self.details[key, clean(t.narration).casefold()] += 1
                if p.units.currency == "RUB":
                    self.purchases.append(
                        (
                            key[1],
                            -key[2],
                            bank_shops(t.narration, self.aliases),
                            next(iter(t.links)) if len(t.links) == 1 else "",
                        )
                    )
        check(self.baseline, "empty-baseline")

    def document(self, raw):
        key = digest(raw)
        if key in self.state["files"] or key in self.sources["originals"]:
            return "known"
        if raw.startswith(b"%PDF"):
            text = pdf_text(raw)
            if "Справка о движении средств" in text and "Номер лицевого счета:" in text:
                token, rows, period = t_movement(text)
                result = self.movement(token, rows, key, period)
                self.state["files"][key] = result
                return result
            groups = [id_pdf(text)]
        elif raw.startswith((b"PK", b"\xd0\xcf")):
            groups = [id_xlsx(raw)]
        else:
            groups = t_csv(raw)
        result = self.statement(groups, key)
        self.state["files"][key] = result
        return result

    def movement(self, token, rows, doc, period):
        account = self.sources.get("movement_accounts", {}).get(token)
        check(
            account
            and re.fullmatch(
                r"(?:Assets|Liabilities):TBank:[A-Z][A-Za-z0-9-]*:RUB", account
            )
            and account not in self.opened,
            "unknown-movement-account",
        )
        check(
            list(self.sources["movement_accounts"].values()).count(account) == 1,
            "duplicate-account-map",
        )

        def identity(r):
            return r["date"], r["time"], r["cents"]

        previous = {}
        for old in self.state["transactions"].values():
            if old["account"] == account:
                check(old.get("movement"), "mixed-account-sources")
                previous.setdefault(identity(old), Counter())[
                    old["description"], old["posted"]
                ] += 1
        batch = {}
        start, end, partial = period
        today = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
        check(start <= end <= today, "future-movement")
        coverage = self.state.get("movement_coverage", {}).get(account, [])
        for r in rows:
            check(r["date"] <= today, "future-movement")
            self.category_account(r["description"], "RUB", r["date"], True)
            batch.setdefault(identity(r), []).append(r)
        check(
            all(key in batch for key in previous if start <= key[0] <= end),
            "incomplete-movement",
        )
        additions = {}
        for key, group in batch.items():
            if key in previous:
                check(
                    Counter((r["description"], r["posted"]) for r in group)
                    == previous[key],
                    "ambiguous-movement",
                )
                continue
            check(
                not any(lo <= key[0] <= hi for lo, hi in coverage), "conflicting-period"
            )
            for n, r in enumerate(group):
                ref = digest(json.dumps([account, key, n]))[:24]
                check(
                    ref not in self.state["transactions"] and ref not in additions,
                    "duplicate-ref",
                )
                additions[ref] = dict(
                    r, account=account, currency="RUB", movement=True, document=doc
                )
        through = (
            (date.fromisoformat(end) - timedelta(days=1)).isoformat()
            if partial
            else end
        )
        if start <= through and [start, through] not in coverage:
            self.state.setdefault("movement_coverage", {}).setdefault(
                account, []
            ).append([start, through])
        self.state["transactions"].update(additions)
        return "added" if additions else "overlap"

    def category_account(self, description, currency, day, movement=False):
        other, category = (
            card_category(description) if movement else classify(description)
        )
        allowed = self.currencies.get(other)
        if allowed and currency not in allowed:
            other += ":" + currency
        check(self.opened.get(other, day) <= day, "category-date")
        check(
            not self.currencies.get(other) or currency in self.currencies[other],
            "category-currency",
        )
        return other, category

    def statement(self, groups, doc):
        additions = {}
        seen = Counter()
        descriptions = self.details.copy()
        for old in self.state["transactions"].values():
            descriptions[
                (old["account"], old["date"], old["cents"]),
                clean(old["description"]).casefold(),
            ] += 1
        existing = Counter(
            (r["account"], r["date"], r["cents"])
            for r in self.state["transactions"].values()
        )
        for token, cur, rows in groups:
            account = self.sources["accounts"].get(token)
            check(
                account in self.opened and account.endswith(":" + cur),
                "unknown-account",
            )
            for r in rows:
                check(
                    self.opened[account] <= r["date"] <= date.today().isoformat(),
                    "date-outside-account",
                )
                key = (account, r["date"], r["cents"])
                seen[key] += 1
                if seen[key] <= self.baseline[key] + existing[key]:
                    detail = (key, clean(r["description"]).casefold())
                    check(descriptions[detail] > 0, "ambiguous-overlap")
                    descriptions[detail] -= 1
                    continue
                if self.baseline[key] or existing[key]:
                    raise Review("ambiguous-overlap")
                self.category_account(r["description"], cur, r["date"])
                for shift in (-3, -2, -1, 1, 2, 3):
                    nearby = (
                        date.fromisoformat(r["date"]) + timedelta(days=shift)
                    ).isoformat()
                    alt = (account, nearby, r["cents"])
                    check(
                        not self.baseline[alt] and not existing[alt] and not seen[alt],
                        "posting-date-overlap",
                    )
                ref = digest(json.dumps([key, seen[key]]))[:24]
                additions[ref] = dict(r, account=account, currency=cur, document=doc)
        self.state["transactions"].update(additions)
        return "added" if additions else "overlap"

    def ticket(self, text, subject=""):
        r = receipt(text)
        old = self.state["receipts"].get(r["id"])
        if old:
            check(old == r, "conflicting-receipt")
        else:
            check(r["date"] <= date.today().isoformat(), "future-receipt")
        if r["shop"] == "ОФД":
            issuer = self.verified_issuer(clean(text), clean(subject))
            if issuer:
                check(self.issuer(r["id"]) in (None, issuer), "conflicting-issuer")
                self.state.setdefault("issuers", {})[r["id"]] = issuer
        if old:
            return "known"
        self.state["receipts"][r["id"]] = r
        return "receipt"

    def verified_issuer(self, text, subject):
        matches = list(re.finditer(r"\bИНН[: №]*(\d{10}|\d{12})\b", text, re.I))
        if len(matches) != 1:
            return None
        field = matches[0]
        issuer = digest("inn:" + field[1])
        name = self.sources.get("issuer_names", {}).get(issuer)
        if not name:
            return None
        seller = re.escape(clean(name))
        if re.fullmatch(
            rf"\W*{seller} \d{{1,2}}\.\d{{1,2}}\.\d{{2,4}} \d{{1,2}}:\d{{2}}",
            subject,
            re.I,
        ) and re.search(rf"(?<!\w){seller} $", text[: field.start()], re.I):
            return issuer
        return None

    def issuer(self, ref):
        observed = self.state.get("issuers", {}).get(ref)
        historical = self.sources.get("receipt_issuers", {}).get(ref)
        if observed and historical and observed != historical:
            return ""
        return observed or historical

    def receipt_shop(self, ref, r):
        if r["shop"] != "ОФД":
            return r["shop"]
        issuer = self.issuer(ref)
        if issuer:
            return self.sources.get("issuer_shops", {}).get(issuer, "ОФД")
        return "ОФД"

    def reconcile(self, purchases):
        bank = defaultdict(list)
        refs = self.baseline_links.copy()
        refs.update("mail-" + ref for ref in self.state["transactions"])
        for day, cents, shops, link in purchases:
            for shop in shops:
                bank[day, cents, shop].append(link if len(shops) == 1 else "")
        keys = {
            ref: (r["date"], r["cents"], self.receipt_shop(ref, r))
            for ref, r in self.state["receipts"].items()
        }
        counts = Counter(keys.values())
        for ref, key in keys.items():
            links = bank.get(key, [])
            shop = key[2]
            if shop == "ОФД" or shop not in self.aliases.values():
                yield ref, shop, "", "unknown-shop"
            elif not links:
                yield ref, shop, "", "no-operation"
            elif counts[key] == len(links) == 1 and links[0] and refs[links[0]] == 1:
                yield ref, shop, links[0], "matched"
            else:
                yield ref, shop, "", "ambiguous"

    def render(self):
        tx = self.state["transactions"]
        receipts = self.state["receipts"]
        parts = [self.base.rstrip()]
        purchases = list(self.purchases)
        extra = {}
        for ref, r in sorted(tx.items()):
            d, desc, cur = r["date"], r["description"], r["currency"]
            movement = r.get("movement", False)
            other, category = self.category_account(desc, cur, d, movement)
            header = f"{d} ! {quote(desc)} ^mail-{ref}"
            if movement:
                name = r["account"]
                extra[name] = min(d, extra.get(name, d))
                flag = "!" if other.endswith(":Unclassified") else "*"
                header = (
                    f"{d} {flag} {quote(desc)} ^mail-{ref}\n"
                    f'  source: "T-Bank PDF"\n  time: {quote(r["time"])}\n'
                    f"  posted: {quote(r['posted'])}"
                )
            if other not in self.opened:
                extra[other] = min(d, extra.get(other, d))
            amt = Decimal(r["cents"]) / 100
            parts.append(
                f"{header}\n  category: {quote(category)}\n"
                f'  status: "Импорт из почты"\n  document: "{r["document"][:24]}"\n'
                f"  {r['account']}  {amt:.2f} {cur}\n  {other}  {-amt:.2f} {cur}"
            )
            if cur == "RUB" and (
                not movement
                or desc.startswith(("Оплата ", "Возврат ", "Отмена операции оплаты"))
            ):
                shops = bank_shops(desc, self.aliases)
                purchases.append((d, -r["cents"], shops, "mail-" + ref))
        parts.extend(f"{d} open {name}" for name, d in sorted(extra.items()))
        dates = [r["date"] for r in tx.values() if r.get("movement")]
        if dates:
            parts.append(
                min(dates)
                + ' query "Т-Банк — пополнения и списания по картам" '
                + quote(
                    "SELECT account, number > 0 AS incoming, count(*) AS operations, sum(abs(number)) AS rub WHERE account ~ '^(Assets|Liabilities):TBank:' AND entry_meta('source') = 'T-Bank PDF' GROUP BY account, incoming ORDER BY account, incoming"
                )
            )
        n = 0
        for ref, shop, match, status in sorted(self.reconcile(purchases)):
            r = receipts[ref]
            for line in r["items"]:
                n += 1
                rub = Decimal(line["cents"]) / 100
                desc = f"{shop} · {line['product']} · {line['quantity']} {line['unit']} · {rub:.2f} RUB"
                parts.append(
                    f'{r["date"]} event "receipt-item" {quote(desc)}\n'
                    f'  receipt: "{ref[:24]}"\n  shop: {quote(shop)}\n'
                    f'  reconciliation: "{status}"\n'
                    f"  product: {quote(line['product'])}\n  unit: {quote(line['unit'])}\n"
                    f"  quantity: {line['quantity']}\n  rub: {rub:.2f}\n  bank_ref: {quote(match)}"
                )
        if self.state.get("sync"):
            counts = Counter(self.state["review"].values())
            info = f"{self.state['sync']} · review {dict(counts)}"
            parts.append(f'{self.state["sync"][:10]} event "mail-sync" {quote(info)}')
        data = "\n\n".join(parts) + "\n"
        parsed, errors, _ = loader.load_string(data)
        check(not errors, "journal-validation")
        check(
            sum(isinstance(t, Transaction) for t in parsed)
            == sum(self.baseline.values()) + len(tx),
            "transaction-count",
        )
        check(
            sum(isinstance(t, Event) and t.type == "receipt-item" for t in parsed) == n,
            "line-count",
        )
        return data.encode()

    def publish(self):
        data = self.render()
        atomic_write(
            self.index,
            json.dumps(self.state, ensure_ascii=False, sort_keys=True).encode(),
        )
        if not self.view.exists() or self.view.read_bytes() != data:
            atomic_write(self.view, data)
        return dict(
            transactions=sum(self.baseline.values()) + len(self.state["transactions"]),
            receipts=len(self.state["receipts"]),
            review=len(self.state["review"]),
        )
