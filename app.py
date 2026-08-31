"""
app.py — Zimbabwe VAT Return Assistant (ZIMRA VAT 12) — STREAMLIT WEB VERSION
=============================================================================
Same calculation engine / audit trail as the desktop version, but the UI is
Streamlit so it can be deployed on https://share.streamlit.io.

Run locally in VS Code:
    pip install streamlit
    streamlit run app.py
"""
import csv
import io
import json
from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import List, Optional

import pandas as pd
import streamlit as st

D = Decimal
TWO = D("0.01")

# =====================================================================
# 1. CONFIGURATION — statutory parameters (edit when ZIMRA changes them)
# =====================================================================


@dataclass(frozen=True)
class VATConfig:
    reporting_currency: str = "ZiG"
    standard_rate: Decimal = D("0.15")
    filing_day: int = 25
    late_payment_penalty: Decimal = D("0.30")
    interest_per_annum: Decimal = D("0.10")
    days_in_year: int = 365
    registration_threshold: Decimal = D("1000000")
    bad_debt_min_days: int = 1095
    minor_error_threshold: Decimal = D("1000")
    zero_rated_supply_types: tuple = (
        "export", "basic_foodstuff", "medicine", "medical_equipment",
        "educational_material", "agricultural_equipment",
        "relief_supplies", "donated_goods",
    )
    exempt_supply_types: tuple = (
        "financial_service", "residential_rent", "health_service",
        "education_service", "passenger_transport", "insurance",
        "burial_service", "land",
    )
    blocked_input_categories: dict = field(default_factory=lambda: {
        "motor_vehicle_passenger": "Input tax on passenger motor vehicles denied "
                                   "(exception: car-hire / vehicle-dealer operators).",
        "entertainment": "Input tax on entertainment denied.",
        "staff_refreshments": "Input tax on staff refreshments / provisions denied.",
        "club_subscriptions": "Input tax on club subscriptions denied.",
        "gambling": "Input tax on betting, gaming and lottery tickets denied.",
        "residential_building": "Input tax on construction of residential buildings denied.",
    })


CONFIG = VATConfig()

# =====================================================================
# 2. DATA MODEL
# =====================================================================


class ValidationError(ValueError):
    pass


def parse_date(s) -> Optional[date]:
    s = (str(s) if s is not None else "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValidationError(f"Unrecognised date: '{s}' (use YYYY-MM-DD)")


def parse_money(s) -> Decimal:
    if s is None or str(s).strip() == "":
        return D("0")
    try:
        return D(str(s).replace(",", "").strip())
    except InvalidOperation:
        raise ValidationError(f"Unrecognised amount: '{s}'")


def parse_bool(s) -> bool:
    return str(s or "").strip().upper() in ("Y", "YES", "TRUE", "1")


def money(x) -> Decimal:
    return D(str(x)).quantize(TWO, rounding=ROUND_HALF_UP)


@dataclass
class Transaction:
    txn_type: str = "sale"
    txn_id: str = ""
    date: Optional[date] = None
    description: str = ""
    category: str = "general"
    supply_type: str = "standard"
    amount: Decimal = D("0")
    vat_charged: Optional[Decimal] = None
    currency: str = "ZiG"
    fx_rate: Decimal = D("1")
    invoice_no: str = ""
    tax_invoice: bool = False
    fiscalised: bool = False
    business_use: str = "taxable"
    payment_date: Optional[date] = None
    counterparty: str = ""
    direction: str = "increase"
    days_outstanding: int = 0
    notes: str = ""

    @property
    def local_amount(self) -> Decimal:
        return self.amount * self.fx_rate

    def tax_point(self) -> Optional[date]:
        dates = [d for d in (self.date, self.payment_date) if d]
        return min(dates) if dates else None


@dataclass
class AuditStep:
    step: int
    section: str
    description: str
    basis: str
    amount: Decimal = D("0")


CSV_COLUMNS = [
    "type", "txn_id", "date", "description", "category", "supply_type",
    "amount", "vat_charged", "currency", "fx_rate", "invoice_no",
    "tax_invoice", "fiscalised", "business_use", "payment_date",
    "counterparty", "direction", "days_outstanding", "notes",
]


def transaction_from_row(row: dict) -> Transaction:
    def get(k):
        return (row.get(k) or "").strip()

    fx = parse_money(row.get("fx_rate"))
    return Transaction(
        txn_type=get("type").lower() or "sale",
        txn_id=get("txn_id"),
        date=parse_date(row.get("date")),
        description=get("description"),
        category=get("category").lower() or "general",
        supply_type=get("supply_type").lower() or "standard",
        amount=parse_money(row.get("amount")),
        vat_charged=parse_money(row.get("vat_charged")) if get("vat_charged") else None,
        currency=get("currency").upper() or CONFIG.reporting_currency,
        fx_rate=fx if fx > 0 else D("1"),
        invoice_no=get("invoice_no"),
        tax_invoice=parse_bool(get("tax_invoice")),
        fiscalised=parse_bool(get("fiscalised")),
        business_use=get("business_use").lower() or "taxable",
        payment_date=parse_date(row.get("payment_date")),
        counterparty=get("counterparty"),
        direction=get("direction").lower() or "increase",
        days_outstanding=int(parse_money(get("days_outstanding"))),
        notes=get("notes"),
    )

# =====================================================================
# 3. CALCULATION ENGINE (identical logic to the desktop version)
# =====================================================================


@dataclass
class VATResult:
    taxpayer: str
    bp_number: str
    vat_number: str
    period_label: str
    currency: str
    taxable_sales_value: Decimal = D("0")
    zero_rated_sales_value: Decimal = D("0")
    exempt_sales_value: Decimal = D("0")
    output_tax_standard: Decimal = D("0")
    output_adjustments: Decimal = D("0")
    reverse_charge_output: Decimal = D("0")
    reverse_charge_input: Decimal = D("0")
    input_local: Decimal = D("0")
    input_imports: Decimal = D("0")
    input_mixed: Decimal = D("0")
    input_disallowed: Decimal = D("0")
    recovery_ratio: Decimal = D("1")
    total_output: Decimal = D("0")
    total_input: Decimal = D("0")
    net_vat: Decimal = D("0")
    payable: Decimal = D("0")
    refundable: Decimal = D("0")
    due_date: Optional[date] = None
    payment_date: Optional[date] = None
    days_late: int = 0
    penalty: Decimal = D("0")
    interest: Decimal = D("0")
    warnings: List[str] = field(default_factory=list)
    audit_trail: List[AuditStep] = field(default_factory=list)


class VATEngine:
    ADJ_BASIS = {
        "credit_note": "Credit note reduces output tax previously declared.",
        "debit_note": "Debit note increases output tax previously declared.",
        "error_correction": "Correction of a prior-period error via the current return (minor-error facility).",
        "change_of_use": "Change of use / own use — deemed supply at open market value.",
        "gift_own_use": "Gift or free disposal — deemed supply at open market value.",
        "deemed_supply": "Deemed supply — VAT payable on open market value.",
    }

    def __init__(self, taxpayer, bp_number, vat_number, year, month, transactions,
                 payment_date=None, config=CONFIG):
        self.cfg = config
        self.taxpayer, self.bp_number, self.vat_number = taxpayer, bp_number, vat_number
        self.year, self.month = year, month
        self.payment_date = payment_date
        self.all_txns = list(transactions)
        self.period_txns = [t for t in self.all_txns if self._in_period(t)]
        self.excluded = [t for t in self.all_txns if not self._in_period(t)]
        self._steps: List[AuditStep] = []
        self._n = 0
        self.warnings: List[str] = []

    def _classify_supply(self, t: Transaction) -> str:
        st_ = (t.supply_type or "standard").lower()
        if st_ in ("standard", "taxable"):
            return "standard"
        if st_ in ("zero_rated", "zero-rated", "zero"):
            return "zero_rated"
        if st_ == "exempt":
            return "exempt"
        if st_ in self.cfg.zero_rated_supply_types:
            return "zero_rated"
        if st_ in self.cfg.exempt_supply_types:
            return "exempt"
        return "standard"

    def _in_period(self, t: Transaction) -> bool:
        tp = t.tax_point() or t.date
        return bool(tp) and tp.year == self.year and tp.month == self.month

    def _step(self, section, description, basis, amount=D("0")) -> AuditStep:
        self._n += 1
        s = AuditStep(self._n, section, description, basis, money(amount))
        self._steps.append(s)
        return s

    def calculate(self) -> VATResult:
        r = VATResult(
            taxpayer=self.taxpayer, bp_number=self.bp_number, vat_number=self.vat_number,
            period_label=f"{date(self.year, self.month, 1):%B %Y}",
            currency=self.cfg.reporting_currency)
        self._output(r)
        self._ratio(r)
        self._input(r)
        self._adjustments(r)
        self._net(r)
        r.warnings = self.warnings
        r.audit_trail = self._steps
        return r

    def _output(self, r: VATResult) -> None:
        self._step("A. OUTPUT TAX",
                   f"Open output-tax computation — {len(self.period_txns)} transaction(s) fall in the "
                   f"period (time of supply: earlier of invoice/payment date).",
                   "VAT Act [Chapter 23:12] — time-of-supply rules.", 0)
        for t in self.period_txns:
            if t.txn_type != "sale":
                continue
            kind = self._classify_supply(t)
            amt = money(t.local_amount)
            if kind == "exempt":
                r.exempt_sales_value += amt
                self._step("A. OUTPUT TAX", f"{t.txn_id} '{t.description}': exempt supply of {amt:,.2f}.",
                           "Exempt supply — no VAT chargeable; no related input-tax recovery.", 0)
                continue
            if kind == "zero_rated":
                r.zero_rated_sales_value += amt
                self._step("A. OUTPUT TAX",
                           f"{t.txn_id} '{t.description}': zero-rated supply of {amt:,.2f} — VAT @ 0%.",
                           "Zero-rated (Second Schedule) — no output tax; input tax still claimable.", 0)
                continue
            vat_txn = t.vat_charged if t.vat_charged is not None else money(t.amount * self.cfg.standard_rate)
            vat = money(vat_txn * t.fx_rate)
            expected = money(t.local_amount * self.cfg.standard_rate)
            if abs(vat - expected) > D("0.02"):
                self.warnings.append(f"{t.txn_id}: VAT charged ({vat:,.2f}) differs from 15% of the "
                                     f"tax-exclusive value ({expected:,.2f}) — verify the invoice.")
            if not t.fiscalised:
                self.warnings.append(f"{t.txn_id}: sale not flagged fiscalised — fiscal tax invoice / "
                                     f"FDMS requirement applies to taxable sales.")
            r.taxable_sales_value += amt
            r.output_tax_standard += vat
            self._step("A. OUTPUT TAX",
                       f"{t.txn_id} '{t.description}': standard-rated value {amt:,.2f} @ 15% "
                       f"→ output tax {vat:,.2f}.",
                       "Output tax = tax-exclusive value × 15% (standard rate).", vat)

    def _ratio(self, r: VATResult) -> None:
        taxable = r.taxable_sales_value + r.zero_rated_sales_value
        total = taxable + r.exempt_sales_value
        if r.exempt_sales_value == 0:
            r.recovery_ratio = D("1")
            self._step("B. INPUT TAX", "No exempt supplies — 100% of attributable input tax recoverable.",
                       "Full deduction where inputs are used wholly for taxable supplies.", 0)
        else:
            r.recovery_ratio = taxable / total
            self._step("B. INPUT TAX",
                       f"Mixed supplies detected (exempt value {r.exempt_sales_value:,.2f}). "
                       f"Recovery ratio = taxable {taxable:,.2f} ÷ total {total:,.2f} = "
                       f"{r.recovery_ratio:.4%}.",
                       "Apportionment of input tax where inputs serve both taxable and exempt supplies.", 0)

    def _input(self, r: VATResult) -> None:
        for t in self.period_txns:
            if t.txn_type == "import":
                self._import(r, t)
                continue
            if t.txn_type != "purchase":
                continue
            vat_txn = t.vat_charged if t.vat_charged is not None else money(t.amount * self.cfg.standard_rate)
            vat = money(vat_txn * t.fx_rate)
            if t.category in self.cfg.blocked_input_categories:
                r.input_disallowed += vat
                self._step("B. INPUT TAX",
                           f"{t.txn_id} '{t.description}': input tax {vat:,.2f} DISALLOWED ({t.category}).",
                           self.cfg.blocked_input_categories[t.category], 0)
                continue
            if self._classify_supply(t) == "exempt" or t.business_use == "exempt":
                r.input_disallowed += vat
                self._step("B. INPUT TAX",
                           f"{t.txn_id} '{t.description}': input tax {vat:,.2f} DISALLOWED — exempt "
                           f"supply / attributable to exempt supplies.",
                           "No input tax on exempt supplies or costs attributable to them.", 0)
                continue
            if not t.tax_invoice:
                r.input_disallowed += vat
                self._step("B. INPUT TAX",
                           f"{t.txn_id} '{t.description}': input tax {vat:,.2f} DISALLOWED — no valid "
                           f"tax invoice held.",
                           "A deduction requires a valid (fiscal) tax invoice showing supplier BP/VAT "
                           "number and the VAT amount.", 0)
                continue
            if t.category == "mixed_overhead" or t.business_use == "mixed":
                allowed = money(vat * r.recovery_ratio)
                denied = vat - allowed
                r.input_mixed += allowed
                r.input_disallowed += denied
                self._step("B. INPUT TAX",
                           f"{t.txn_id} '{t.description}': overhead input tax {vat:,.2f} × ratio "
                           f"{r.recovery_ratio:.4%} = {allowed:,.2f} allowed ({denied:,.2f} denied).",
                           "Apportioned deduction for mixed-use overheads.", allowed)
                continue
            r.input_local += vat
            self._step("B. INPUT TAX",
                       f"{t.txn_id} '{t.description}': input tax {vat:,.2f} allowed in full.",
                       "Input tax deductible where acquired for making taxable supplies.", vat)

    def _import(self, r: VATResult, t: Transaction) -> None:
        vat_txn = t.vat_charged if t.vat_charged is not None else money(t.amount * self.cfg.standard_rate)
        vat = money(vat_txn * t.fx_rate)
        if t.business_use == "exempt":
            r.input_disallowed += vat
            self._step("B. INPUT TAX",
                       f"{t.txn_id} '{t.description}': import VAT {vat:,.2f} DISALLOWED — exempt use.",
                       "No deduction where the import is for exempt supplies.", 0)
            return
        if not t.invoice_no:
            self.warnings.append(f"{t.txn_id}: bill of entry (B/E) number missing — retain customs "
                                 f"documents supporting import VAT claimed.")
        r.input_imports += vat
        self._step("B. INPUT TAX",
                   f"{t.txn_id} '{t.description}': import VAT {vat:,.2f} allowed "
                   f"(doc: {t.invoice_no or 'B/E pending'}).",
                   "Import VAT paid at customs is deductible where goods are imported for taxable "
                   "supplies (retain bill of entry).", vat)

    def _adjustments(self, r: VATResult) -> None:
        for t in self.period_txns:
            if t.txn_type != "adjustment":
                continue
            vat_txn = t.vat_charged if t.vat_charged is not None else money(t.amount * self.cfg.standard_rate)
            vat = money(vat_txn * t.fx_rate)
            cat = (t.category or "").lower()
            sign = 1 if t.direction == "increase" else -1
            if cat == "bad_debt_relief":
                if t.days_outstanding >= self.cfg.bad_debt_min_days and t.tax_invoice:
                    r.output_adjustments -= vat
                    self._step("A. OUTPUT ADJUSTMENTS",
                               f"{t.txn_id} '{t.description}': bad-debt relief {vat:,.2f} "
                               f"(outstanding {t.days_outstanding} days) reduces output tax.",
                               f"Relief requires the debt written off, VAT previously accounted for, "
                               f"debtor notified, and >{self.cfg.bad_debt_min_days} days (3 years) "
                               f"since supply.", -vat)
                else:
                    self.warnings.append(f"{t.txn_id}: bad-debt relief conditions not met "
                                         f"(needs ≥{self.cfg.bad_debt_min_days} days + valid tax invoice) — excluded.")
                    self._step("A. OUTPUT ADJUSTMENTS",
                               f"{t.txn_id} '{t.description}': bad-debt relief DENIED (days={t.days_outstanding}).",
                               "Conditions for bad-debt relief not met.", 0)
                continue
            if cat == "reverse_charge":
                r.reverse_charge_output += vat
                self._step("A. OUTPUT ADJUSTMENTS",
                           f"{t.txn_id} '{t.description}': reverse charge on imported services — "
                           f"output tax {vat:,.2f} self-accounted by recipient.",
                           "Reverse charge: recipient accounts for VAT on taxable services imported "
                           "from a non-resident supplier.", vat)
                if t.business_use != "exempt":
                    r.reverse_charge_input += vat
                    self._step("B. INPUT TAX",
                               f"{t.txn_id}: mirror input tax {vat:,.2f} deductible (taxable use).",
                               "Mirror deduction where the imported service is acquired for taxable "
                               "supplies.", vat)
                else:
                    r.input_disallowed += vat
                continue
            basis = self.ADJ_BASIS.get(cat, "Output-tax adjustment declared on the return.")
            effect = vat if sign > 0 else -vat
            r.output_adjustments += effect
            if cat == "error_correction" and abs(t.local_amount) > self.cfg.minor_error_threshold:
                self.warnings.append(f"{t.txn_id}: correction exceeds the minor-error threshold — "
                                     f"disclose as a separate prior-period adjustment.")
            self._step("A. OUTPUT ADJUSTMENTS",
                       f"{t.txn_id} '{t.description}': {t.direction} output tax by "
                       f"{abs(effect):,.2f} ({cat}).", basis, effect)

    def _net(self, r: VATResult) -> None:
        r.total_output = money(r.output_tax_standard + r.output_adjustments + r.reverse_charge_output)
        r.total_input = money(r.input_local + r.input_imports + r.input_mixed + r.reverse_charge_input)
        r.net_vat = money(r.total_output - r.total_input)
        if r.net_vat >= 0:
            r.payable, r.refundable = r.net_vat, D("0")
            verdict = f"NET VAT PAYABLE: {r.net_vat:,.2f}"
        else:
            r.payable, r.refundable = D("0"), money(-r.net_vat)
            verdict = f"NET VAT REFUNDABLE: {r.refundable:,.2f}"
        self._step("C. NET VAT",
                   f"Total output tax {r.total_output:,.2f} − total allowable input tax "
                   f"{r.total_input:,.2f}. {verdict} {r.currency}.",
                   "Net VAT = output tax + adjustments − allowable input tax; refunds may be "
                   "subjected to verification before payment.", r.net_vat)
        r.due_date = date(self.year + (1 if self.month == 12 else 0),
                          1 if self.month == 12 else self.month + 1, self.cfg.filing_day)
        self._step("D. TIMELINESS", f"Return and payment due by {r.due_date:%d %B %Y}.",
                   f"VAT return and payment due by day {self.cfg.filing_day} of the month following "
                   f"the tax period.", 0)
        if r.payable > 0 and self.payment_date and self.payment_date > r.due_date:
            r.days_late = (self.payment_date - r.due_date).days
            r.penalty = money(r.payable * self.cfg.late_payment_penalty)
            r.interest = money(r.payable * self.cfg.interest_per_annum / self.cfg.days_in_year * r.days_late)
            self._step("D. TIMELINESS",
                       f"Payment {r.days_late} day(s) late: surcharge {r.penalty:,.2f} + "
                       f"interest {r.interest:,.2f}.",
                       "Late-payment surcharge and interest as configured (Finance Act provisions).",
                       r.penalty + r.interest)
        annualised = (r.taxable_sales_value + r.zero_rated_sales_value + r.exempt_sales_value) * 12
        if not self.vat_number and annualised >= self.cfg.registration_threshold:
            self.warnings.append("Annualised turnover exceeds the compulsory VAT registration "
                                 "threshold — registration required.")
        if not (self.taxpayer and self.bp_number and self.vat_number):
            self.warnings.append("Taxpayer name, BP number and VAT registration number should be "
                                 "completed before submission.")
        if self.excluded:
            self.warnings.append(f"{len(self.excluded)} transaction(s) fall outside {r.period_label} "
                                 f"(tax point outside the period) and were excluded.")

# =====================================================================
# 4. REPORTING
# =====================================================================

W = 90


def _line(label: str, value: str = "", tax: str = "") -> str:
    return f"  {label:<56}{value:>16}{tax:>16}"


def format_summary(r: VATResult) -> str:
    out = ["=" * W, "ZIMBABWE REVENUE AUTHORITY (ZIMRA) — VAT RETURN SUMMARY (VAT 12)".center(W),
           "=" * W, f"Taxpayer   : {r.taxpayer}",
           f"BP Number  : {r.bp_number}    VAT Number: {r.vat_number}",
           f"Tax period : {r.period_label}          Currency: {r.currency}",
           f"Due date   : {r.due_date:%d %B %Y}" if r.due_date else "Due date   : n/a",
           "-" * W, "A. OUTPUT TAX",
           _line("   Standard-rated supplies @ 15% (net value)",
                 f"{r.taxable_sales_value:,.2f}", f"{r.output_tax_standard:,.2f}"),
           _line("   Zero-rated supplies @ 0% (Second Schedule)",
                 f"{r.zero_rated_sales_value:,.2f}", "0.00"),
           _line("   Exempt supplies (no VAT)", f"{r.exempt_sales_value:,.2f}", "n/a"),
           _line("   Adjustments: credit/debit notes, bad-debt relief, deemed supplies",
                 "", f"{r.output_adjustments:,.2f}"),
           _line("   Reverse charge on imported services", "", f"{r.reverse_charge_output:,.2f}"),
           _line("TOTAL OUTPUT TAX (A)", "", f"{r.total_output:,.2f}"),
           "-" * W, "B. INPUT TAX / DEDUCTIONS",
           _line("   Local purchases attributable to taxable supplies", "", f"{r.input_local:,.2f}"),
           _line("   Import VAT (customs / bill of entry)", "", f"{r.input_imports:,.2f}"),
           _line(f"   Mixed-use overheads apportioned @ {r.recovery_ratio:.2%}", "", f"{r.input_mixed:,.2f}"),
           _line("   Reverse-charge mirror deduction", "", f"{r.reverse_charge_input:,.2f}"),
           _line("TOTAL ALLOWABLE INPUT TAX (B)", "", f"{r.total_input:,.2f}"),
           _line(f"   Memo: input tax disallowed (blocked/exempt/no invoice): {r.input_disallowed:,.2f}"),
           "-" * W,
           f"  C. NET VAT (A − B) ..................................... {r.net_vat:,.2f} {r.currency}"]
    if r.net_vat >= 0:
        out.append(f"     AMOUNT PAYABLE ...................................... {r.payable:,.2f} {r.currency}")
    else:
        out.append(f"     AMOUNT REFUNDABLE (subject to ZIMRA verification) ... {r.refundable:,.2f} {r.currency}")
    out += ["-" * W, "D. TIMELINESS & PENALTIES",
            _line(f"   Return & payment due by: {r.due_date:%d %B %Y}" if r.due_date else "   Due date: n/a")]
    if r.days_late:
        out += [_line(f"   Paid {r.days_late} day(s) late — 30% surcharge:", "", f"{r.penalty:,.2f}"),
                _line("   Interest (pro-rata daily):", "", f"{r.interest:,.2f}"),
                _line("   TOTAL DUE WITH PENALTIES:", "", f"{r.payable + r.penalty + r.interest:,.2f}")]
    else:
        out.append(_line("   Payment status: within time (no penalties computed)"))
    out.append("-" * W)
    out.append("E. COMPLIANCE WARNINGS")
    out.extend(f"   ! {w}" for w in r.warnings) if r.warnings else out.append("   (none)")
    out += ["=" * W,
            "Parameters (15% rate, day-25 deadline, blocked items) are set in the CONFIG section —",
            "verify against the current Finance Act / ZIMRA notices."]
    return "\n".join(out)


def format_audit_trail(r: VATResult) -> str:
    lines = ["AUDIT TRAIL — CALCULATION LOG", "=" * W, ""]
    for s in r.audit_trail:
        lines.append(f"[{s.step:>03}] {s.section}")
        lines.append(f"       {s.description}")
        lines.append(f"       Basis : {s.basis}")
        if s.amount != 0:
            lines.append(f"       Effect on net VAT: {s.amount:+,.2f} {r.currency}")
        lines.append("")
    lines.append(f"Total steps recorded: {len(r.audit_trail)}")
    return "\n".join(lines)

# =====================================================================
# 5. EMBEDDED DEMO DATA
# =====================================================================

DEMO_CSV = """type,txn_id,date,description,category,supply_type,amount,vat_charged,currency,fx_rate,invoice_no,tax_invoice,fiscalised,business_use,payment_date,counterparty,direction,days_outstanding,notes
sale,S-001,2025-03-03,Sale of cement and building materials,domestic_sales,standard,400000,60000,ZiG,1,FDS-1001,Y,Y,taxable,,Sunshine Wholesalers,increase,0,Fiscal invoice
sale,S-002,2025-03-07,Export of cured tobacco,export,export,9000,0,USD,26.5,INV-1002,Y,Y,taxable,,Global Leaf Ltd (SA),increase,0,Zero-rated export
sale,S-003,2025-03-10,Residential property rentals,domestic_sales,residential_rent,120000,0,ZiG,1,INV-1003,Y,N,na,,Various tenants,increase,0,Exempt supply
sale,S-004,2025-03-14,Sale of maize meal,basic_food_sales,basic_foodstuff,85000,0,ZiG,1,INV-1004,Y,Y,taxable,,Retail chains,increase,0,Zero-rated basic foodstuff
sale,S-005,2025-03-21,Hardware sold for cash,domestic_sales,standard,57500,8625,ZiG,1,INV-1005,Y,Y,taxable,2025-03-21,Walk-in customers,increase,0,Tax point = payment date
adjustment,ADJ-001,2025-03-24,Credit note - returned goods,credit_note,standard,60000,9000,ZiG,1,CN-1001,Y,Y,taxable,,Sunshine Wholesalers,decrease,0,
adjustment,ADJ-002,2025-03-25,Debit note - price escalation,debit_note,standard,5750,862.5,ZiG,1,DN-1001,Y,Y,taxable,,Walk-in customers,increase,0,
adjustment,ADJ-003,2025-03-28,Bad debt relief - debtor written off,bad_debt_relief,standard,138000,20700,ZiG,1,BD-1001,Y,Y,taxable,,Mutare Traders,decrease,1200,Debt > 1095 days
adjustment,ADJ-004,2025-03-31,Reverse charge - imported consultancy,reverse_charge,standard,20000,3000,USD,26.5,SB-2201,Y,N,taxable,,Cape Advisory (Pty) Ltd,increase,0,Recipient self-accounts
purchase,P-001,2025-03-04,Fuel for delivery fleet,delivery_fleet,standard,57500,8625,ZiG,1,TXN-8801,Y,Y,taxable,,Puma Energy,increase,0,Directly attributable
purchase,P-002,2025-03-06,Packaging materials,packaging,standard,103500,15525,ZiG,1,INV-5541,Y,Y,taxable,,Pack-Rite,increase,0,
purchase,P-003,2025-03-11,Audit and accounting fees,professional_fees,standard,34500,5175,ZiG,1,INV-5542,Y,Y,mixed,,BDO Huns,increase,0,Mixed overhead
purchase,P-004,2025-03-12,Client entertainment dinner,entertainment,standard,17250,2587.5,ZiG,1,INV-5543,Y,Y,na,,Amanzi Restaurant,increase,0,Blocked input
purchase,P-005,2025-03-15,Passenger motor vehicle,motor_vehicle_passenger,standard,460000,69000,ZiG,1,INV-5544,Y,Y,na,,Nissan CBZ,increase,0,Blocked input
purchase,P-006,2025-03-18,Staff canteen provisions,staff_refreshments,standard,11500,1725,ZiG,1,INV-5545,Y,Y,na,,TM Pick n Pay,increase,0,Blocked input
purchase,P-007,2025-03-20,Security services - warehouse,security,standard,23000,3450,ZiG,1,INV-5546,Y,Y,taxable,,Secure-Net,increase,0,
purchase,P-008,2025-03-22,Stationery and consumables,mixed_overhead,standard,6900,1035,ZiG,1,INV-5547,Y,Y,mixed,,Stationery World,increase,0,Apportion
purchase,P-009,2025-03-24,Consulting fee - no tax invoice,no_invoice,standard,17250,,ZiG,1,INV-5548,N,N,taxable,,Grey Consulting,increase,0,Input denied
purchase,P-010,2025-03-26,Bank charges,bank_charges,financial_service,9775,0,ZiG,1,STMT-03,Y,N,mixed,,FBC Bank,increase,0,Exempt financial service
import,IMP-001,2025-03-19,Import VAT - bottling machine,import_vat,standard,80000,12000,USD,26.5,BE-4421199,Y,N,taxable,,ZIMRA Customs,increase,0,Bill of entry retained
"""


def load_demo_transactions() -> List[Transaction]:
    return [transaction_from_row(row) for row in csv.DictReader(io.StringIO(DEMO_CSV))]

# =====================================================================
# 6. STREAMLIT UI (mint blue)
# =====================================================================

MONTHS = ["January", "February", "March", "April", "May", "June",
          "July", "August", "September", "October", "November", "December"]
CATEGORIES = [
    "domestic_sales", "export", "exempt_sales", "direct_input", "mixed_overhead",
    "import_vat", "credit_note", "debit_note", "bad_debt_relief", "reverse_charge",
    "error_correction", "change_of_use", "gift_own_use", "deemed_supply",
    "motor_vehicle_passenger", "entertainment", "staff_refreshments",
    "club_subscriptions", "gambling", "residential_building", "general",
]
SUPPLY_TYPES = [
    "standard", "zero_rated", "exempt", "export", "basic_foodstuff", "medicine",
    "medical_equipment", "educational_material", "agricultural_equipment",
    "financial_service", "residential_rent", "health_service", "education_service",
    "passenger_transport", "insurance",
]

st.set_page_config(page_title="Zimbabwe VAT Return Assistant", page_icon="🇿🇼", layout="wide")
st.markdown("""<style>.block-container{padding-top:1.4rem;}</style>""", unsafe_allow_html=True)
st.markdown("""
<div style="background:#155244;border-radius:12px;padding:18px 24px;margin-bottom:16px;">
  <div style="color:#ffffff;font-size:26px;font-weight:700;">🇿🇼 ZIMRA VAT Return Assistant</div>
  <div style="color:#D8F3E9;font-size:13px;">VAT Act [Chapter 23:12] &nbsp;•&nbsp; Standard rate 15%
  &nbsp;•&nbsp; Return &amp; payment due the 25th of the following month &nbsp;•&nbsp; Fiscal tax invoices required</div>
</div>""", unsafe_allow_html=True)

# ---- session state -----------------------------------------------------
ss = st.session_state
ss.setdefault("txns", [])
ss.setdefault("result", None)
ss.setdefault("upload_sig", None)
ss.setdefault("month", "March")   # demo dataset period; change as needed
ss.setdefault("year", 2025)

# ---- sidebar -----------------------------------------------------------
with st.sidebar:
    st.markdown(
        '<div style="background:#3EB489;color:#fff;font-weight:700;padding:10px 14px;'
        'border-radius:8px;font-size:15px;">1 · Setup &amp; Data</div>',
        unsafe_allow_html=True)
    st.write("")

    c1, c2 = st.columns(2)
    if c1.button("📋 Load demo dataset", use_container_width=True, type="primary"):
        ss.txns = load_demo_transactions()
        ss.result = None
        ss.upload_sig = None
        ss["month"], ss["year"] = "March", 2025
    if c2.button("🗑️ Clear all", use_container_width=True):
        ss.txns, ss.result, ss.upload_sig = [], None, None

    up = st.file_uploader("…or upload your transactions CSV", type=["csv"])
    if up is not None and (up.name, up.size) != ss.upload_sig:
        errors, parsed = [], []
        for i, row in enumerate(csv.DictReader(io.StringIO(up.getvalue().decode("utf-8-sig"))), start=2):
            if not any((v or "").strip() for v in row.values()):
                continue
            try:
                parsed.append(transaction_from_row(row))
            except (ValidationError, ValueError) as exc:
                errors.append(f"line {i}: {exc}")
        ss.txns, ss.upload_sig, ss.result = parsed, (up.name, up.size), None
        if errors:
            st.warning("Skipped rows:\n" + "\n".join(errors[:10]))

    st.divider()
    mcol, ycol = st.columns(2)
    mcol.selectbox("Month", MONTHS, key="month")
    ycol.number_input("Year", min_value=2000, max_value=2100, step=1, key="year")
    st.caption("Demo dataset covers **March 2025** — only transactions whose tax point "
               "(earlier of invoice/payment date) falls in the selected month are included.")
    pay_str = st.text_input("Payment date (optional, YYYY-MM-DD)")
    st.divider()
    name_in = st.text_input("Taxpayer / company name")
    bp_in = st.text_input("BP number")
    vat_in = st.text_input("VAT registration number")
    st.divider()
    calc = st.button("🧮 CALCULATE RETURN", use_container_width=True, type="primary")

if calc:
    if not ss.txns:
        st.sidebar.error("No transactions loaded — use the demo dataset or upload a CSV.")
    else:
        try:
            pay = parse_date(pay_str) if pay_str.strip() else None
            ss.result = VATEngine(name_in.strip() or "(not provided)", bp_in.strip(), vat_in.strip(),
                                  int(ss.year), MONTHS.index(ss.month) + 1,
                                  ss.txns, payment_date=pay).calculate()
        except ValidationError as exc:
            st.error(f"Input error: {exc}")

# ---- tabs --------------------------------------------------------------
tab_txn, tab_sum, tab_aud = st.tabs(
    [f"2 · Transactions ({len(ss.txns)})", "3 · Return Summary", "4 · Audit Trail"])

# ---- Tab 2: transactions ------------------------------------------------
with tab_txn:
    with st.expander("➕ Add a transaction manually"):
        with st.form("add_txn", clear_on_submit=True):
            a, b, c, d = st.columns(4)
            f_type = a.selectbox("Type", ["sale", "purchase", "import", "adjustment"])
            f_id = b.text_input("Ref #")
            f_date = c.text_input("Date (YYYY-MM-DD)", value=date.today().isoformat())
            f_desc = d.text_input("Description")
            f_cat = a.selectbox("Category", CATEGORIES)
            f_sup = b.selectbox("Supply type", SUPPLY_TYPES)
            f_amt = c.text_input("Amount (excl. VAT)")
            f_vat = d.text_input("VAT charged (blank = auto 15%)")
            f_cur = a.selectbox("Currency", ["ZiG", "USD", "ZAR"])
            f_fx = b.text_input("FX rate to ZiG", value="1")
            f_inv = c.text_input("Invoice / B/E no.")
            f_pay = d.text_input("Payment date (opt.)")
            f_ti = a.checkbox("Valid tax invoice held")
            f_fi = b.checkbox("Fiscalised (FDMS)")
            f_use = c.selectbox("Business use", ["taxable", "exempt", "mixed", "na"])
            f_dir = d.selectbox("Adj. direction", ["increase", "decrease"])
            f_days = a.text_input("Days outstanding", value="0")
            f_pty = b.text_input("Counterparty")
            f_note = c.text_input("Notes")
            if st.form_submit_button("Add transaction", type="primary"):
                try:
                    ss.txns.append(Transaction(
                        txn_type=f_type, txn_id=f_id or f"T{len(ss.txns)+1:03d}",
                        date=parse_date(f_date) or date.today(), description=f_desc,
                        category=f_cat, supply_type=f_sup, amount=parse_money(f_amt),
                        vat_charged=parse_money(f_vat) if f_vat.strip() else None,
                        currency=f_cur, fx_rate=parse_money(f_fx) or D("1"),
                        invoice_no=f_inv, tax_invoice=f_ti, fiscalised=f_fi,
                        business_use=f_use, payment_date=parse_date(f_pay),
                        counterparty=f_pty, direction=f_dir,
                        days_outstanding=int(parse_money(f_days)), notes=f_note))
                except (ValidationError, ValueError) as exc:
                    st.error(f"Invalid input: {exc}")

    if ss.txns:
        df = pd.DataFrame([{
            "Type": t.txn_type, "Ref": t.txn_id,
            "Date": t.date.isoformat() if t.date else "", "Description": t.description,
            "Category": t.category, "Supply": t.supply_type, "Amount": f"{t.amount:,.2f}",
            "VAT": "auto" if t.vat_charged is None else f"{t.vat_charged:,.2f}",
            "Cur": t.currency, "FX": str(t.fx_rate), "Invoice": t.invoice_no,
            "Tax inv": "Y" if t.tax_invoice else "N", "Fisc": "Y" if t.fiscalised else "N",
            "Use": t.business_use, "Adj": t.direction if t.txn_type == "adjustment" else "",
        } for t in ss.txns])
        st.dataframe(df, use_container_width=True)
        d1, d2 = st.columns([3, 1])
        del_ref = d1.selectbox("Delete a row by Ref #",
                               [t.txn_id for t in ss.txns], key="del_ref")
        if d2.button("Delete selected"):
            ss.txns = [t for t in ss.txns if t.txn_id != del_ref]
            st.rerun()
    else:
        st.info("No transactions loaded yet. Click **Load demo dataset** in the sidebar, "
                "or upload a CSV (columns match the desktop version's template).")

# ---- Tab 3: summary -----------------------------------------------------
with tab_sum:
    res = ss.result
    if res is None:
        st.info("Load data in the sidebar, then press **CALCULATE RETURN**.")
    else:
        if res.warnings:
            st.warning("Compliance warnings:\n\n" + "\n\n".join(f"- {w}" for w in res.warnings))
        else:
            st.success("No compliance warnings.")
        k1, k2, k3 = st.columns(3)
        k1.metric("Total output tax (A)", f"{res.total_output:,.2f} {res.currency}")
        k2.metric("Allowable input tax (B)", f"{res.total_input:,.2f} {res.currency}")
        k3.metric("NET VAT", f"{res.net_vat:,.2f} {res.currency}",
                  "refundable" if res.net_vat < 0 else "payable")
        st.code(format_summary(res), language="text")
        f1, f2, f3 = st.columns(3)
        period = res.period_label.replace(" ", "_")
        f1.download_button("⬇️ Summary (.txt)", format_summary(res),
                           file_name=f"vat_return_{period}.txt")
        f2.download_button("⬇️ Audit trail (.txt)", format_audit_trail(res),
                           file_name=f"audit_trail_{period}.txt")
        f3.download_button("⬇️ Computation (.json)",
                           json.dumps(asdict(res), indent=2, default=str),
                           file_name=f"vat_computation_{period}.json")

# ---- Tab 4: audit trail -------------------------------------------------
with tab_aud:
    res = ss.result
    if res is None:
        st.info("The step-by-step calculation log appears here after you press **CALCULATE RETURN**.")
    else:
        st.code(format_audit_trail(res), language="text")
        st.dataframe(pd.DataFrame([{
            "Step": s.step, "Section": s.section, "Description": s.description,
            "Basis": s.basis, "Effect on net VAT": f"{s.amount:+,.2f}",
        } for s in res.audit_trail]), use_container_width=True)

st.caption("Disclaimer: parameters follow ZIMRA guidance under the VAT Act [Chapter 23:12] "
           "(15% standard rate). Verify current Finance Act figures before statutory filing.")