"""Day and night palettes shared by the main window and its review dialogs."""
from tkinter import ttk


def apply_theme(root, night):
    if night:
        background, field, text = "#263138", "#192329", "#edf2f3"
        edge, hover, selected = "#52636b", "#394951", "#246378"
        link, warning = "#88d5ee", "#ffc583"
    else:
        background, field, text = "#f2f5f5", "#ffffff", "#172c34"
        edge, hover, selected = "#acb9bd", "#dce7ea", "#16647c"
        link, warning = "#155f80", "#87460e"

    root.tk_setPalette(background=background, foreground=text, activeBackground=hover,
                       activeForeground=text, selectBackground=selected, selectForeground="white",
                       insertBackground=text, highlightColor=selected)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=background, foreground=text, fieldbackground=field,
                    bordercolor=edge, darkcolor=edge, lightcolor=background, troughcolor=field,
                    arrowcolor=text, insertcolor=text, selectbackground=selected, selectforeground="white")
    style.map(".", background=[("active", hover)], foreground=[("disabled", edge)])
    style.configure("Treeview", background=field, fieldbackground=field, foreground=text)
    style.map("Treeview", background=[("selected", selected)], foreground=[("selected", "white")])
    style.configure("TButton", width=0, padding=(7, 4))
    style.map("TButton", background=[("pressed", edge), ("active", hover)])
    style.map("TNotebook.Tab", background=[("selected", background), ("!selected", hover)],
              lightcolor=[("selected", background), ("!selected", edge)])
    style.map("TCombobox", background=[("active", hover), ("!active", background)],
              fieldbackground=[("readonly", field)], foreground=[("readonly", text)])
    for control in ("TCheckbutton", "TRadiobutton"):
        style.configure(control, indicatorbackground=field, indicatorforeground=text)
        style.map(control, indicatorbackground=[("pressed", hover), ("!pressed", field)])
    style.configure("Link.TLabel", foreground=link)
    style.configure("Warning.TLabel", foreground=warning)
