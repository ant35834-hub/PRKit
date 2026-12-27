"""Optional local read-through monitor. The CLI worker owns execution."""
import json

from prkit.errors import PolicyError
from prkit.redact import redact_text


def view(status):
    held = sum(c["held"] for c in status["calls"] if c["cost"] is None)
    paid = sum(c["cost"] or 0 for c in status["calls"])
    lines = [f'{status["state"].upper()}    {status["spec"]["route"]}    {status["id"]}',
             f'Available ${status["available"]/1e9:.9f}    Held or unknown ${held/1e9:.9f}    Settled ${paid/1e9:.9f}',
             "", "Goal", status["spec"]["goal"], "", "Timeline"]
    for event in status["events"]:
        detail = json.loads(event["payload"])
        line = f'{event["seq"]}  {event["kind"]}'
        if event["kind"] in ("dispatch","settled","candidate"):
            line += "  "+str(detail)
        if event["kind"]=="rejected":
            line += "  "+str(detail["judgments"])+"  "+str(detail["failures"])
        lines.append(line)
    report = status["report"]
    if report:
        lines += ["", "Verification", report["source"], str(report["judgments"])]
        for check in report["checks"]:
            lines.append(("PASS " if check["passed"] else "FAIL ")+check["input"][:12]+
                         "  "+check["output"]+" "+check["error"])
    return redact_text("\n".join(lines))


def monitor(store, action):
    import tkinter as tk
    from tkinter import ttk, messagebox
    from tkinter.scrolledtext import ScrolledText

    window = tk.Tk()
    window.title("PRKit • Develop")
    bar = ttk.Frame(window,padding=10)
    bar.pack(fill="x")
    text = ScrolledText(window,wrap="word",padx=18,pady=16,font=("Consolas",11))
    text.pack(fill="both",expand=True)
    def change(target):
        try:
            store.transition(action,target)
        except PolicyError as exc:
            messagebox.showerror("Action changed",str(exc))
    pause = ttk.Button(bar,text="Pause",command=lambda:change("paused"))
    stop = ttk.Button(bar,text="Cancel Action",command=lambda:change("cancelled"))
    def emergency():
        if messagebox.askyesno("Stop Develop","Pause all Develop workers in this data directory?"):
            store.suspend()
    ttk.Button(bar,text="Stop all",command=emergency).pack(side="right")
    pause.pack(side="left")
    stop.pack(side="left",padx=8)
    ttk.Label(bar,text="In-flight charges remain recorded. Closing leaves the worker running.").pack(side="left")
    def refresh():
        status = store.status(action)
        pause.configure(state="normal" if status["state"] in ("ready","running") else "disabled")
        stop.configure(state="normal" if status["state"] in ("ready","running","paused","accepted") else "disabled")
        data = view(status)
        if text.get("1.0","end-1c") != data:
            position = text.yview()[0]
            text.configure(state="normal")
            text.delete("1.0","end")
            text.insert("1.0",data)
            text.yview_moveto(position)
            text.configure(state="disabled")
        window.after(1200,refresh)
    refresh()
    window.mainloop()
