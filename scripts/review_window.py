"""Optional local console companion. The caller owns authentication and the decision."""

from datetime import UTC, datetime
from math import ceil

from cloudshift.experiments import Protocol
from cloudshift.safety import Blocked, Ticket


def prompt(ticket: Ticket, protocol: Protocol) -> tuple[str, str]:
    # Keep headless runs and the ordinary terminal path independent of Tk.
    import tkinter as tk
    from tkinter import ttk

    basis = ticket.basis
    if (
        not basis
        or protocol.mode != "controlled"
        or ticket.experiment_digest != protocol.fingerprint
    ):
        raise Blocked("incomplete_review")
    if ticket.expires_at <= datetime.now(UTC):
        raise Blocked("review_expired")
    answer: tuple[str, str] | None = None
    required = f"approve-experiment {ticket.review_id}"
    root = tk.Tk()
    root.title("CloudShift  |  Review the isolated experiment")
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=18)
    panel.grid()
    panel.columnconfigure(0, weight=1)
    counter = tk.StringVar()
    ttk.Label(
        panel,
        text=f"Review {len(protocol.order)} local invoice trials",
        font=("TkDefaultFont", 15, "bold"),
    ).grid(row=0, column=0, sticky="w")
    ttk.Label(panel, textvariable=counter, foreground="#a23610").grid(row=0, column=1, sticky="e")
    ttk.Label(panel, text=f"{ticket.cluster.name}   /   {ticket.sandbox.namespace}").grid(
        row=1, columnspan=2, sticky="w", pady=(4, 6)
    )
    ttk.Label(panel, text=ticket.diff, font="TkFixedFont").grid(row=2, columnspan=2, sticky="w")
    estimate = basis.estimate
    summary = (
        f"Baseline {basis.throughput_per_second:.2f}/s, handler p95 "
        f"{basis.latency_p95_seconds * 1000:.2f} ms, errors {basis.error_fraction:.2%}.\n"
        f"Modeled hourly request cost  ${estimate.baseline_hourly_usd.total} to "
        f"${estimate.candidate_hourly_usd.total}. No billing claim.\n"
        f"Load path  {protocol.client_path} ({protocol.version}).\n"
        f"{protocol.pairs} pairs at {protocol.rate}/s on average. "
        f"Each trial has {protocol.warmup}s warm-up, "
        f"{protocol.seconds}s measured and {protocol.cooldown}s cooldown.\n"
        "32,768 lines per request. Each minute runs at 4/s, 16/s in pairs and 4/s for 20s each.\n"
        f"Trial start deadline {protocol.lease_minutes} minutes after approval is consumed.\n"
        "One isolated schedule only. No export or production changes. Full ticket in the console."
    )
    ttk.Label(panel, text=summary).grid(row=3, columnspan=2, sticky="w", pady=10)
    ttk.Separator(panel).grid(row=4, columnspan=2, sticky="ew")
    ttk.Label(panel, text="1. Paste your private reviewer token here.").grid(
        row=5, columnspan=2, sticky="w", pady=(10, 3)
    )
    password = ttk.Entry(panel, show="*", exportselection=False)
    password.grid(row=6, columnspan=2, sticky="ew", ipady=4)
    ttk.Label(
        panel, text="2. To approve, copy the line below and paste it into the empty box."
    ).grid(row=7, columnspan=2, sticky="w", pady=(10, 3))
    ttk.Label(panel, text=required, font="TkFixedFont").grid(row=8, columnspan=2, sticky="w")
    # Reject unrelated pasted text before it can be displayed in the confirmation field.
    line = ttk.Entry(
        panel,
        validate="key",
        validatecommand=(root.register(required.startswith), "%P"),
        exportselection=False,
    )
    line.grid(row=9, column=0, sticky="ew", ipady=4, pady=6)

    def copy_line() -> None:
        root.clipboard_clear()
        root.clipboard_append(required)
        line.focus_set()
        line.selection_range(0, "end")

    ttk.Button(panel, text="Copy review line", command=copy_line).grid(
        row=9, column=1, sticky="e", padx=(8, 0)
    )
    message = tk.StringVar()
    ttk.Label(panel, textvariable=message, foreground="#165c50").grid(
        row=10, columnspan=2, sticky="w", pady=4
    )

    def submit(action: str) -> None:
        nonlocal answer
        if (
            ticket.expires_at > datetime.now(UTC)
            and password.get()
            and (action in ("reject", "cancel") or line.get() == required)
        ):
            answer = (password.get(), line.get() if action == "approve" else action)
            root.quit()

    bar = ttk.Frame(panel)
    bar.grid(row=11, columnspan=2, sticky="e", pady=(8, 0))
    cancel = ttk.Button(
        bar, text="Cancel review", command=lambda: submit("cancel"), state="disabled"
    )
    cancel.grid(row=0, column=0)
    reject = ttk.Button(bar, text="Reject", command=lambda: submit("reject"), state="disabled")
    reject.grid(row=0, column=1, padx=8)
    approve = ttk.Button(
        bar,
        text=f"Approve {len(protocol.order)} trials",
        command=lambda: submit("approve"),
        state="disabled",
    )
    approve.grid(row=0, column=2)

    def tick() -> None:
        seconds = ceil((ticket.expires_at - datetime.now(UTC)).total_seconds())
        if seconds <= 0:
            root.quit()
            return
        counter.set(f"{seconds // 60}:{seconds % 60:02d} left including checks")
        present = 32 <= len(password.get()) <= 256
        complete = present and line.get() == required
        approve.configure(state="normal" if complete else "disabled")
        reject.configure(state="normal" if present else "disabled")
        cancel.configure(state="normal" if present else "disabled")
        if not present:
            message.set("Waiting for a token of 32 to 256 characters. Leave time for live checks.")
        elif not complete:
            message.set("Token entered. Paste the matching review line to enable approval.")
        else:
            message.set(f"Line matches. Approve {len(protocol.order)} trials only if you agree.")
        root.after(200, tick)

    root.protocol("WM_DELETE_WINDOW", root.quit)
    try:
        tick()
        root.attributes("-topmost", True)
        root.after(2500, lambda: root.attributes("-topmost", False))
        password.focus_set()
        root.bell()
        root.mainloop()
    finally:
        root.destroy()
    if not answer:
        if ticket.expires_at <= datetime.now(UTC):
            raise Blocked("review_expired")
        raise Blocked("no_consent")
    return answer
