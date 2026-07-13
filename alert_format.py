"""
alert_format.py
===============
Single source of truth for how a TradeSignal is rendered into human-readable
text. Both the email and Telegram channels use these helpers so the two always
say exactly the same thing.
"""

from __future__ import annotations

from datetime import datetime


def format_console(signal, symbol: str) -> str:
    """
    The daily console block described in the OUTPUT section of the spec.
    Also reused verbatim inside email/Telegram bodies.
    """
    lines = ["------------------------------------", symbol, ""]
    lines.append("Bias:")
    lines.append(signal.bias.value)
    lines.append("")
    lines.append("Confidence:")
    lines.append("%.0f%%" % signal.confidence)
    lines.append("")
    if signal.entry is not None:
        lines.append("Entry:")
        lines.append("%.5f" % signal.entry)
        lines.append("")
        lines.append("Stop:")
        lines.append("%.5f" % signal.stop_loss)
        lines.append("")
        lines.append("Take Profit:")
        lines.append("%.5f" % signal.take_profit)
        lines.append("")
    lines.append("Reasons")
    lines.append("")
    for reason in signal.reasons:
        lines.append(reason)
    if signal.blockers:
        lines.append("")
        lines.append("Blocked By")
        lines.append("")
        for blocker in signal.blockers:
            lines.append(blocker)
    lines.append("")
    lines.append("Trade Valid" if signal.valid else "No Trade")
    lines.append("------------------------------------")
    return "\n".join(lines)


def format_subject(signal, symbol: str) -> str:
    return "[%s] %s setup %.0f%% – %s" % (
        symbol,
        signal.bias.value,
        signal.confidence,
        "VALID" if signal.valid else "INFO",
    )


def format_alert(signal, symbol: str, now: datetime = None) -> str:
    """
    The rich alert body (email + Telegram) with every field the spec lists:
    Date, Time, Bias, Confidence, Entry, SL, TP, RR, and Reason.
    """
    now = now or datetime.utcnow()
    rows = [
        ("Symbol", symbol),
        ("Date", str(signal.session_date)),
        ("Time", signal.signal_time.strftime("%H:%M %Z")
            if signal.signal_time else now.strftime("%H:%M UTC")),
        ("Bias", signal.bias.value),
        ("Confidence", "%.0f%%" % signal.confidence),
        ("Entry", "%.5f" % signal.entry if signal.entry else "-"),
        ("Stop Loss", "%.5f" % signal.stop_loss if signal.stop_loss else "-"),
        ("Take Profit", "%.5f" % signal.take_profit if signal.take_profit else "-"),
        ("Risk/Reward", "1:%.2f" % signal.risk_reward),
    ]
    body = ["%-13s: %s" % (k, v) for k, v in rows]
    body.append("")
    body.append("Reasons for trade:")
    for reason in signal.reasons:
        body.append("  - %s" % reason)
    if signal.blockers:
        body.append("")
        body.append("Filters blocking:")
        for blocker in signal.blockers:
            body.append("  - %s" % blocker)
    body.append("")
    body.append("Status: %s" % ("TRADE VALID" if signal.valid else "NO TRADE"))
    return "\n".join(body)
